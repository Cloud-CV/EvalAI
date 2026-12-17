"""Retry worker changes without serializing challenge data into the broker."""

import hashlib
import logging
from datetime import timedelta
from functools import partial
from uuid import uuid4

from challenges import aws_utils as aws
from challenges.models import Challenge
from challenges.worker_changes import (
    clear_observed_worker_error,
    reserve_worker_changes,
    worker_change,
)
from django.conf import settings
from django.db import connection, transaction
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


def _error_digest(error, reported_at):
    if not error:
        return ""
    return hashlib.sha256(
        f"{reported_at.isoformat()}:{error}".encode()
    ).hexdigest()


@transaction.atomic
def request_update(challenge_id, operation, *, replace=True):
    # Coalesce by operation, not storage key. An identical reupload
    # under a different key still needs the original pending restart.
    write = (
        PendingChallengeUpdate.objects.update_or_create
        if replace
        else PendingChallengeUpdate.objects.get_or_create
    )
    update, created = write(
        challenge_id=challenge_id,
        operation=operation,
        defaults={"requested_at": timezone.now(), "request_id": uuid4()},
    )
    if not created and not replace:
        # A failed setup inside the consumer already has a durable retry.
        # Do not trigger a loop of immediate deliveries.
        return
    if created:
        if operation == "end_date":
            # A later deadline edit must not replace the first observation.
            # The provider may already have created the service on a retry.
            observed = (
                Challenge.objects.filter(pk=challenge_id)
                .values_list("evaluation_module_error", "modified_at")
                .get()
            )
            if observed[0]:
                update.previous_error_digest = _error_digest(*observed)
                update.save(update_fields=["previous_error_digest"])
    # Replacing the request also resets its sweep deadline. Dispatch again
    # even if the first edit committed while the broker was unavailable.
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


def apply_change(
    challenge, operation, *, expired, previous_error_digest="", pending=None
):
    if operation == "sqs_retention_period":
        return aws.update_sqs_retention_period(challenge)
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
    if pending and pending.retiring_task_definitions:
        if aws.retire_detached_definitions(challenge, pending):
            return False
    if not expired:
        if not challenge.approved_by_admin and challenge.workers is None:
            return None
        # ECS may have committed a create or delete just before the caller's
        # transaction rolled back. A renewal must check the actual service.
        missing = challenge.workers is None
        if not aws.reconcile_worker_service(challenge):
            return False
        if challenge.workers is None:
            if challenge.approved_by_admin:
                return aws.start_workers([challenge])
            return None
        if (
            missing
            and previous_error_digest
            and _error_digest(
                challenge.evaluation_module_error, challenge.modified_at
            )
            == previous_error_digest
        ):
            clear_observed_worker_error(challenge)
        return aws.update_challenge_cleanup_schedule(challenge)
    if (challenge.workers is not None and challenge.task_def_arn) or (
        challenge.workers is None
        and challenge.approved_by_admin
        and challenge.queue
    ):
        # Check ownership and the attached revision before teardown. A
        # create can also outlive its transaction and need adoption.
        if not aws.reconcile_worker_service(
            challenge, renewing=False, pending=pending
        ):
            return False
    if challenge.workers is not None:
        options = (
            {"pending": pending} if pending and challenge.task_def_arn else {}
        )
        return aws.delete_workers([challenge], **options)
    if challenge.task_def_arn:
        if aws.retire_worker_definition(challenge) is not None:
            return False
        aws.delete_log_group(aws.get_log_group_name(challenge.pk))
        return True


def _refresh_script(challenge):
    if (
        challenge.workers is None
        or challenge.remote_evaluation
        or challenge.uses_ec2_worker
    ):
        return True
    if challenge.workers == 0:
        # A Stop committed after upload. Update the revision at zero capacity
        # so a later Start cannot scale the old script back up.
        if settings.DEBUG:
            return False
        result = aws.refresh_task_definition_for_challenge(
            challenge, update_stopped=True
        )
        return (
            isinstance(result, dict)
            and not result.get("skipped")
            and result.get("ResponseMetadata", {}).get("HTTPStatusCode") == 200
        )
    result = aws.restart_workers([challenge])
    return (
        isinstance(result, dict)
        and result.get("count") == 1
        and not result.get("failures")
    )


def _process_restart(pk, challenge_id):
    # Hold only per-worker ownership during provider calls. Host edits can
    # still commit, and a second delivery can yield without waiting.
    with worker_change(challenge_id) as acquired:
        if not acquired:
            return
        pending = (
            PendingChallengeUpdate.objects.select_related("challenge")
            .filter(pk=pk, challenge_id=challenge_id, operation="restart")
            .first()
        )
        if not pending or pending.challenge.is_disabled:
            return
        if not _refresh_script(pending.challenge):
            logger.warning("Challenge update %s needs another attempt.", pk)
            return
        # The writer replaces the request ID on every edit. Never consume
        # a newer restart that arrived while ECS was responding.
        PendingChallengeUpdate.objects.filter(
            pk=pk, request_id=pending.request_id
        ).delete()


def process_update(pk):
    pending = PendingChallengeUpdate.objects.filter(pk=pk).first()
    if not pending:
        return
    if pending.operation == "restart":
        if connection.in_atomic_block:
            transaction.on_commit(partial(enqueue_update, pk))
            return
        return _process_restart(pk, pending.challenge_id)
    _process_locked_update(pk, pending.challenge_id)


@transaction.atomic
def _process_locked_update(pk, challenge_id):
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
    if pending.operation == "end_date" and not reserve_worker_changes(
        [challenge_id]
    ):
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
        # A bound manifest means completion reached the storage boundary.
        # An interrupted acknowledgement must remain retryable after renewal.
        # Only cancel reservations that never started completion.
        unfinished = Q(
            status=Submission.SUBMITTING,
            multipart_completed_at__isnull=True,
            multipart_manifest__isnull=True,
        )
        submissions.filter(
            unfinished,
            Q(multipart_expires_at__lte=now)
            | Q(
                multipart_expires_at__isnull=True,
                submitted_at__lte=now
                - timedelta(seconds=settings.PRESIGNED_URL_EXPIRY_TIME),
            ),
        ).update(status=Submission.CANCELLED, modified_at=now)
        # A completion attempt still needs confirmation before dispatch.
        # Neither a confirmed nor an ambiguous upload needs live workers.
        if submissions.filter(
            Q(status__in=PENDING_STATUSES) | unfinished
        ).exists():
            return
    result = apply_change(
        challenge,
        pending.operation,
        expired=expired,
        previous_error_digest=pending.previous_error_digest,
        pending=pending,
    )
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
