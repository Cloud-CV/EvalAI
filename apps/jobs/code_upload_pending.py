"""
Which pending submissions of a code-upload challenge still need a GPU node.

The EKS node autoscaler keeps a challenge's nodegroup up while it has pending
submissions. Counting every submission in a pending status kept nodes up with
nothing to run on them:

- Submissions waiting for a worker that no longer exists. When a challenge's
  worker service was deleted, its submitted submissions stayed "submitted"
  and kept a GPU node running, idle, for days.
- Submissions stuck in a pending status long after their Job could have
  ended, for example when a node died and nothing updated EvalAI.
- Static code-upload submissions whose GPU run is over. Their status stays
  "running" until the scoring worker finishes, which can lag well behind.

``get_code_upload_pending_breakdown`` leaves these out of the count, and
``get_stale_pending_submissions`` lists the stuck ones so they can be failed.
"""

from datetime import timedelta

from django.conf import settings
from django.db.models import Count, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Submission

PENDING_STATUSES = (
    Submission.RUNNING,
    Submission.SUBMITTED,
    Submission.QUEUED,
    Submission.RESUMING,
)

# Statuses before the worker has created a Job. Only a worker can move these
# forward. A queued or running submission already has a Job, which Kubernetes
# runs and whose sidecar reports back without the worker.
WAITING_FOR_WORKER_STATUSES = (Submission.SUBMITTED, Submission.RESUMING)

# Extra time on top of the deadlines below before a submission counts as
# stuck, so slow status updates are never mistaken for a dead submission.
STALE_GRACE = timedelta(hours=1)


def get_max_queue_wait():
    """How long a Job may wait for a GPU, mirroring the worker's setting."""
    return timedelta(seconds=settings.CODE_UPLOAD_MAX_QUEUE_WAIT_SECONDS)


def has_live_worker(challenge):
    """
    Return whether the challenge has a worker service that can create Jobs.

    ``Challenge.workers`` is None once the service is deleted and 0 once it is
    stopped. EC2 workers do not record their state there, so they are assumed
    to be running.
    """
    if challenge.uses_ec2_worker:
        return True
    return bool(challenge.workers)


def _stale_filter(challenge, now):
    """
    Match pending submissions whose Job has certainly ended or never started.

    - Submitted or resuming: waiting longer than the Job's own deadline, the
      time limit plus the maximum queue wait, plus ``STALE_GRACE``. Counted
      from submission, or from the re-run or resume.
    - Queued: the same deadline, counted from when the Job was created.
    - Running: started longer ago than the time limit plus ``STALE_GRACE``.
      The pod's own deadline, the time limit plus a few minutes, has passed.
    """
    time_limit = timedelta(seconds=challenge.submission_time_limit)
    waiting_cutoff = now - (time_limit + get_max_queue_wait() + STALE_GRACE)
    running_cutoff = now - (time_limit + STALE_GRACE)
    return (
        Q(
            status__in=WAITING_FOR_WORKER_STATUSES,
            waiting_since__lt=waiting_cutoff,
        )
        | Q(status=Submission.QUEUED, job_since__lt=waiting_cutoff)
        | Q(status=Submission.RUNNING, job_since__lt=running_cutoff)
    )


def _awaiting_scoring_filter(challenge):
    """
    Match static code-upload submissions whose GPU run has finished.

    The sidecar uploads the predictions as ``submission_input_file`` at the
    end of the run, and the status stays "running" until scoring finishes. A
    re-run creates a new submission with this file cleared, so the file always
    belongs to the current run.
    """
    if not challenge.is_static_dataset_code_upload:
        return Q(pk__in=[])
    return (
        Q(status=Submission.RUNNING)
        & Q(submission_input_file__isnull=False)
        & ~Q(submission_input_file="")
    )


def _pending_submissions(challenge):
    return Submission.objects.filter(
        challenge_phase__challenge=challenge, status__in=PENDING_STATUSES
    )


def _with_pending_times(submissions):
    """
    Annotate when each submission entered its current state.

    - ``waiting_since``: a re-run keeps the original ``submitted_at`` and sets
      ``rerun_resumed_at``, as does a resume. ``started_at`` is not used here,
      because a re-run copies it from the original submission.
    - ``job_since``: the PATCH that moves a submission to queued or running
      sets ``started_at``, so for those statuses it is current.
    """
    return submissions.annotate(
        waiting_since=Coalesce("rerun_resumed_at", "submitted_at"),
        job_since=Coalesce("started_at", "rerun_resumed_at", "submitted_at"),
    )


def get_stale_pending_submissions(challenge, now=None):
    """
    Return the challenge's pending submissions that are stuck.

    Static submissions waiting only for scoring are left out: they no longer
    hold a GPU, and scoring may still finish.
    """
    now = now or timezone.now()
    return (
        _with_pending_times(_pending_submissions(challenge))
        .filter(_stale_filter(challenge, now))
        .exclude(_awaiting_scoring_filter(challenge))
    )


def get_code_upload_pending_breakdown(challenge, now=None):
    """
    Count the challenge's pending submissions that still need a GPU node.

    Returns a dict with:
    - ``status_counts``: every pending submission by status.
    - ``pending_submissions``: those that still need a node.
    - ``excluded``: those left out, by reason. Each submission is counted
      under the first reason that applies, in this order:
      ``awaiting_scoring``, ``stale``, ``waiting_for_worker``.
    - ``has_worker``: whether the challenge has a live worker.
    """
    now = now or timezone.now()
    pending = _pending_submissions(challenge)

    status_counts = {status: 0 for status in PENDING_STATUSES}
    for row in pending.values("status").annotate(count=Count("id")):
        status_counts[row["status"]] = row["count"]

    timed = _with_pending_times(pending)
    awaiting_scoring_q = _awaiting_scoring_filter(challenge)
    stale_q = _stale_filter(challenge, now) & ~awaiting_scoring_q
    excluded = {
        "awaiting_scoring": timed.filter(awaiting_scoring_q).count(),
        "stale": timed.filter(stale_q).count(),
        "waiting_for_worker": 0,
    }
    worker = has_live_worker(challenge)
    if not worker:
        excluded["waiting_for_worker"] = (
            timed.filter(status__in=WAITING_FOR_WORKER_STATUSES)
            .exclude(awaiting_scoring_q | stale_q)
            .count()
        )

    return {
        "status_counts": status_counts,
        "pending_submissions": sum(status_counts.values())
        - sum(excluded.values()),
        "excluded": excluded,
        "has_worker": worker,
    }
