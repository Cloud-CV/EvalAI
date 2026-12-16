"""Queue a static code-upload submission's predictions for scoring at least once.

The sidecar of a static code-upload submission uploads its predictions, and
update_submission saves them and then queues a message for the scoring
worker. Only a run's first upload is scored, so a server process that stopped
between the two would leave the predictions saved but never scored: the
sidecar's retry is ignored as a second upload, and the submission stays
running.

So the upload records, in the same write as the predictions, that their
scoring message is pending (Submission.scoring_publish_pending_since), and
clears the mark once the message is queued. queue_pending_scoring, run on a
schedule, queues the message again for every mark older than
SCORING_PUBLISH_GRACE. A process that stops after queueing the message but
before clearing the mark makes it queue the message twice, and the scoring
worker then scores the same predictions again.
"""

import logging
from datetime import timedelta

from django.utils import timezone

from .models import Submission
from .sender import publish_submission_message

logger = logging.getLogger(__name__)

# Longer than a request can run (uWSGI's harakiri is 60 seconds), so a mark
# this old belongs to an upload whose request has ended.
SCORING_PUBLISH_GRACE = timedelta(minutes=5)

# A submission in any other status is no longer waiting to be scored.
SCORABLE_STATUSES = (
    Submission.SUBMITTED,
    Submission.QUEUED,
    Submission.RUNNING,
)


def queue_for_scoring(submission, pending_since):
    """Queue the scoring message for a submission's uploaded predictions.

    Clears the submission's pending mark afterwards, if the mark is still
    ``pending_since``: a resumed run sets a mark of its own. Raises whatever
    publishing raises, and the mark then stays for queue_pending_scoring.
    """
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


def queue_pending_scoring(now=None):
    """Queue the scoring messages whose upload did not confirm queueing them.

    Returns:
        list of the pks of the submissions queued
    """
    now = now or timezone.now()
    pending = Submission.objects.filter(
        status__in=SCORABLE_STATUSES,
        scoring_publish_pending_since__lte=now - SCORING_PUBLISH_GRACE,
    ).select_related("challenge_phase")
    queued = []
    for submission in pending:
        # Claim the mark first, so that another run of this task leaves the
        # submission alone until the claim is SCORING_PUBLISH_GRACE old. The
        # claim rechecks the status: a submission scored meanwhile is not
        # queued again.
        claimed = Submission.objects.filter(
            pk=submission.pk,
            status__in=SCORABLE_STATUSES,
            scoring_publish_pending_since=(
                submission.scoring_publish_pending_since
            ),
        ).update(scoring_publish_pending_since=now)
        if not claimed:
            continue
        try:
            queue_for_scoring(submission, now)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(
                "Could not queue submission %s for scoring; trying again "
                "on a later run.",
                submission.pk,
            )
            continue
        logger.warning(
            "Queued submission %s for scoring: its predictions were saved "
            "at %s, and their scoring message was not confirmed queued.",
            submission.pk,
            submission.scoring_publish_pending_since,
        )
        queued.append(submission.pk)
    return queued
