"""Retry worker changes without serializing challenge data into the broker."""

import logging
from datetime import timedelta
from functools import partial

from challenges import aws_utils as aws
from challenges.models import Challenge
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .code_upload_pending import PENDING_STATUSES
from .models import PendingChallengeUpdate, Submission

logger = logging.getLogger(__name__)


def enqueue_update(pk):
    from .tasks import apply_pending_challenge_update

    try:
        apply_pending_challenge_update.delay(pk)
    except Exception:
        # This callback runs after commit. A broker error must not change
        # the HTTP result or prevent other callbacks from running.
        logger.warning("Challenge update %s queued for later delivery.", pk)


def request_update(challenge_id, operation):
    # Coalesce by operation, not storage key. An identical reupload
    # under a different key still needs the original pending restart.
    update, created = PendingChallengeUpdate.objects.update_or_create(
        challenge_id=challenge_id,
        operation=operation,
        defaults={"requested_at": timezone.now()},
    )
    if created:
        transaction.on_commit(partial(enqueue_update, update.pk))


def retry_updates():
    now = timezone.now()
    due = PendingChallengeUpdate.objects.filter(
        Q(challenge__is_disabled=False)
        | (
            Q(operation__in=("end_date", "eks"))
            & (
                Q(challenge__end_date__lte=now)
                | Q(challenge__end_date__isnull=True)
            )
        ),
        requested_at__lte=now - timedelta(minutes=5),
    ).values_list("pk", flat=True)
    for pk in due.iterator():
        enqueue_update(pk)


def apply_change(challenge, operation, *, expired):
    if operation == "sqs_retention_period":
        return aws.update_sqs_retention_period(challenge)
    if operation == "restart":
        if challenge.workers not in (None, 0) and not (
            challenge.remote_evaluation or challenge.uses_ec2_worker
        ):
            return aws.restart_workers([challenge])
        return None
    if challenge.uses_ec2_worker or challenge.remote_evaluation:
        return None
    if operation == "eks":
        if not challenge.is_docker_based:
            return None
        return aws.trigger_eks_node_autoscale(
            challenge.pk,
            trigger_source="challenge_end_date_changed",
        )
    if operation != "end_date":
        raise ValueError("Unknown challenge update.")
    if not expired:
        if not challenge.approved_by_admin and challenge.workers is None:
            return None
        # ECS may have committed a create or delete just before the caller's
        # transaction rolled back. A renewal must check the actual service.
        if not aws.reconcile_worker_service(challenge):
            return False
        if challenge.workers is None:
            if challenge.approved_by_admin:
                return aws.start_workers([challenge])
            return None
        return aws.update_challenge_cleanup_schedule(challenge)
    if (
        challenge.workers is None
        and challenge.approved_by_admin
        and challenge.queue
    ):
        # A create can also outlive its transaction. Only reclaim a service
        # with matching ownership tags, without starting or scaling it.
        if not aws.reconcile_worker_service(challenge, renewing=False):
            return False
    if challenge.workers is not None:
        return aws.delete_workers([challenge])
    if challenge.task_def_arn:
        return aws.retire_worker_definition(challenge) is None


@transaction.atomic
def process_update(pk):
    challenge_id = (
        PendingChallengeUpdate.objects.filter(pk=pk)
        .values_list("challenge_id", flat=True)
        .first()
    )
    if challenge_id is None:
        return
    # Use the same lock order as the writer. Renewals cannot race teardown
    # between the final end-date check and the service change.
    challenge = (
        Challenge.objects.select_for_update().filter(pk=challenge_id).first()
    )
    pending = (
        PendingChallengeUpdate.objects.select_for_update()
        .filter(pk=pk)
        .first()
    )
    if challenge is None or pending is None:
        return
    now = timezone.now()
    expired = not challenge.end_date or challenge.end_date <= now
    if challenge.is_disabled and not (
        expired and pending.operation in {"end_date", "eks"}
    ):
        # Retry the stored settings if staff re-enable this challenge.
        return
    if (
        expired
        and pending.operation == "end_date"
        and not (challenge.remote_evaluation or challenge.uses_ec2_worker)
    ):
        submissions = Submission.objects.filter(
            challenge_phase__challenge=challenge
        )
        # Only abandon unsubmitted reservations once their part URLs have
        # expired. The admission lock prevents a concurrent handoff.
        submissions.filter(
            status=Submission.SUBMITTING,
            submitted_at__lte=now
            - timedelta(seconds=settings.PRESIGNED_URL_EXPIRY_TIME),
        ).update(status=Submission.CANCELLED, modified_at=now)
        if submissions.filter(
            status__in=(*PENDING_STATUSES, Submission.SUBMITTING)
        ).exists():
            return
    result = apply_change(challenge, pending.operation, expired=expired)
    if (
        pending.operation == "end_date"
        and not expired
        and challenge.end_date <= timezone.now()
    ):
        # The deadline passed during renewal. A retry must check the drain
        # before switching operations, even if no new schedule was created.
        return
    if result is False or (
        isinstance(result, dict)
        and ("error" in result or result.get("failures"))
    ):
        logger.warning("Challenge update %s needs another attempt.", pk)
        return
    pending.delete()
