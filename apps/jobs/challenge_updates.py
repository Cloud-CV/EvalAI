"""Retry worker changes without serializing challenge data into the broker."""

import logging
from datetime import timedelta
from functools import partial

from challenges import aws_utils as aws
from challenges.models import Challenge
from django.db import transaction
from django.utils import timezone

from .models import PendingChallengeUpdate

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
    due = PendingChallengeUpdate.objects.filter(
        requested_at__lte=timezone.now() - timedelta(minutes=5)
    ).values_list("pk", flat=True)
    for pk in due.iterator():
        enqueue_update(pk)


def apply_change(challenge, operation):
    if operation == "sqs_retention_period":
        return aws.update_sqs_retention_period(challenge)
    if operation == "restart":
        if challenge.workers not in (None, 0) and not (
            challenge.remote_evaluation or challenge.uses_ec2_worker
        ):
            return aws.restart_workers([challenge])
        return None
    if operation != "end_date":
        raise ValueError("Unknown challenge update.")
    if challenge.uses_ec2_worker or challenge.remote_evaluation:
        return None
    if challenge.is_docker_based:
        return aws.trigger_eks_node_autoscale(
            challenge.pk,
            trigger_source="challenge_end_date_changed",
        )
    if challenge.end_date and challenge.end_date > timezone.now():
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
    teardown = pending.operation == "end_date" and (
        not challenge.end_date or challenge.end_date <= timezone.now()
    )
    if not challenge.is_disabled or teardown:
        result = apply_change(challenge, pending.operation)
        if result is False or (
            isinstance(result, dict)
            and ("error" in result or result.get("failures"))
        ):
            logger.warning("Challenge update %s needs another attempt.", pk)
            return
    pending.delete()
