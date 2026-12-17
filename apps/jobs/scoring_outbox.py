"""Recover evaluation handoffs for static predictions and URL inputs.

Both producers save a file with scoring_publish_pending_since in a single
transaction. Static predictions populate submission_input_file. URL downloads
save input_file with retention tags at upload time. No source URL
is required for recovery.

A scheduled task claims stale marks and retries the handoff for the same
submission. Publication is at least once. If the process stops after publishing
and before clearing the mark, a retry can enqueue the same message twice.
"""

import logging
from datetime import timedelta

from challenges.aws_utils import trigger_eks_node_autoscale
from challenges.models import PendingWorkerRollout
from django.utils import timezone

from .models import Submission
from .publication import submission_publication
from .sender import publish_submission_message

logger = logging.getLogger(__name__)

# Allow time for the producer to publish. URL tasks mark the submission
# after storing the file, so the download duration is outside this grace.
SCORING_PUBLISH_GRACE = timedelta(minutes=5)

# A submission in any other status is no longer waiting to be scored.
SCORABLE_STATUSES = (
    Submission.SUBMITTED,
    Submission.QUEUED,
    Submission.RUNNING,
)


def queue_downloaded_submission(submission, pending_since):
    """Dispatch an existing URL input without a second download."""
    if not queue_for_scoring(submission, pending_since):
        return False
    trigger_eks_node_autoscale(
        submission.challenge_phase.challenge_id,
        trigger_source="submission_created",
        submission_pk=submission.pk,
        submission_status=Submission.SUBMITTED,
    )
    return True


@submission_publication()
def queue_for_scoring(submission, pending_since):
    """Queue a scoring message for the saved file.

    Clears the submission's pending mark afterwards, if the mark is still
    ``pending_since``: a resumed run sets a mark of its own. Raises whatever
    publishing raises, and the mark then stays for queue_pending_scoring.
    Returns False when a rollout defers publication to the next run.
    """
    if PendingWorkerRollout.blocks(
        submission.challenge_phase.challenge_id, accepted=True
    ):
        return False
    message = {
        "challenge_pk": submission.challenge_phase.challenge_id,
        "phase_pk": submission.challenge_phase_id,
        "submission_pk": submission.pk,
        "is_static_dataset_code_upload_submission": False,
    }
    if submission.rerun_resumed_at:
        message["evaluation_attempt"] = submission.evaluation_attempt
    publish_submission_message(message)
    Submission.objects.filter(
        pk=submission.pk, scoring_publish_pending_since=pending_since
    ).update(scoring_publish_pending_since=None)
    return True


def queue_pending_scoring(now=None):
    """Queue the scoring messages whose upload did not confirm queueing them.

    Returns:
        list of the pks of the submissions queued
    """
    now = now or timezone.now()
    pending = (
        Submission.objects.filter(
            status__in=SCORABLE_STATUSES,
            scoring_publish_pending_since__lte=now - SCORING_PUBLISH_GRACE,
        )
        .exclude(
            challenge_phase__challenge_id__in=PendingWorkerRollout.objects.values(
                "challenge_id"
            )
        )
        .select_related("challenge_phase")
    )
    queued = []
    for submission in pending:
        # A URL submission already queued or running has been dispatched.
        # Static predictions can arrive while the code upload is running.
        predictions = bool(submission.submission_input_file)
        if not predictions and submission.status != Submission.SUBMITTED:
            continue
        # Claim the mark first, so that another run of this task leaves the
        # submission alone until the claim is SCORING_PUBLISH_GRACE old. The
        # claim rechecks the status: a submission scored meanwhile is not
        # queued again.
        claimed = Submission.objects.filter(
            pk=submission.pk,
            status__in=SCORABLE_STATUSES
            if predictions
            else (Submission.SUBMITTED,),
            scoring_publish_pending_since=(
                submission.scoring_publish_pending_since
            ),
        ).update(scoring_publish_pending_since=now)
        if not claimed:
            continue
        try:
            dispatch = (
                queue_for_scoring
                if predictions
                else queue_downloaded_submission
            )
            if not dispatch(submission, now):
                continue
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(
                "Could not queue submission %s for scoring; trying again "
                "on a later run.",
                submission.pk,
            )
            continue
        logger.warning(
            "Queued submission %s for scoring: its file was saved "
            "at %s, and its scoring message was not confirmed queued.",
            submission.pk,
            submission.scoring_publish_pending_since,
        )
        queued.append(submission.pk)
    return queued
