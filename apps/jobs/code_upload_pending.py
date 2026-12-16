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
from django.contrib.postgres.fields import ArrayField
from django.db.models import Count, Q, Transform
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

# Added to the challenge's time limit when a Job's own limit is unknown: for
# Jobs already in flight when deadlines were first recorded, and for Jobs of
# older workers, which do not report it. Their worker used the limit it read
# at startup, which may be higher than the challenge's limit now. Such a Job is
# only judged stuck early if its limit was lowered by more than this while it
# was in flight.
UNKNOWN_TIME_LIMIT_MARGIN = timedelta(hours=48)

# Matches no submission. Unlike pk__in=[], it can be negated and used in an
# aggregate's filter.
_NO_SUBMISSIONS = Q(pk__isnull=True)

# The code-upload worker names a Job it moved to a Spot challenge's On-Demand
# fallback nodegroup "submission-<pk>" plus this suffix (see
# ON_DEMAND_JOB_NAME_SUFFIX in scripts/workers/code_upload_submission_worker.py).
ON_DEMAND_JOB_NAME_SUFFIX = "-on-demand"


def is_move_to_on_demand(job_name, previous_job_name):
    """Return True if a reported Job is a submission's new On-Demand Job.

    The worker reports one when it moves a submission off Spot. The
    submission stays pending, but now needs a node in the fallback
    nodegroup instead of the main one.
    """
    return (
        bool(job_name)
        and job_name.endswith(ON_DEMAND_JOB_NAME_SUFFIX)
        and job_name != previous_job_name
    )


def can_move_to_on_demand(submission, job_name):
    """Return True if a submission can still move to a new On-Demand Job.

    The worker decides on a move from a submission it read earlier, and the
    submission can move on in between: a host's rerun or an admin cancels
    it, the stale-submission task fails it, or a static run hands its
    predictions over for scoring. It moves only while it is still queued or
    running on the Spot Job that the On-Demand Job replaces.
    """
    spot_job_name = job_name[: -len(ON_DEMAND_JOB_NAME_SUFFIX)]
    jobs = submission.job_name or []
    handed_over = bool(
        submission.challenge_phase.challenge.is_static_dataset_code_upload
        and submission.submission_input_file
    )
    return (
        submission.status in (Submission.QUEUED, Submission.RUNNING)
        and bool(jobs)
        and jobs[-1] == spot_job_name
        and not handed_over
    )


@ArrayField.register_lookup
class LastElement(Transform):
    """
    ``<array field>__last``: the array's last element, NULL if it is empty.

    For Submission.job_name that is the Job the worker made most recently.
    Being a lookup, it can filter an aggregate directly, which an annotation
    cannot in Django 2.2.
    """

    lookup_name = "last"

    def as_sql(self, compiler, connection):
        lhs, params = compiler.compile(self.lhs)
        return "(%s)[array_length(%s, 1)]" % (lhs, lhs), params * 2

    @property
    def output_field(self):
        return self.lhs.output_field.base_field


def get_max_queue_wait():
    """How long a Job may wait for a GPU, mirroring the worker's setting."""
    return timedelta(seconds=settings.CODE_UPLOAD_MAX_QUEUE_WAIT_SECONDS)


def _parse_time_limit(value):
    """Return ``value`` as a non-negative number of seconds, or None."""
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return None
    return limit if limit >= 0 else None


def _job_deadline(status, now, time_limit):
    """A queued Job may also wait for a GPU; a running one has its limit."""
    if status == Submission.QUEUED:
        return now + time_limit + get_max_queue_wait()
    return now + time_limit


def get_code_upload_job_timing(
    status,
    now,
    reported_limit,
    recorded_limit,
    recorded_deadline,
    challenge_limit,
):
    """
    Return the time limit and deadline to record for a Job's status report.

    A host can change the challenge's time limit at any time, but a Job keeps
    the deadlines it was created with, from the limit its worker read at
    startup.

    - The limit is known when the worker reports it. With "queued" it is the
      limit the worker just created the Job with. With "running" the worker
      reads it from the Job's pod, so it is right even for a Job that another
      worker created before a restart. A "running" report without one reuses
      the limit recorded when the same Job was queued, if one was.
    - Otherwise (an older worker) it is unknown: the host may have lowered the
      challenge's limit since the worker started. The challenge's limit is
      padded by ``UNKNOWN_TIME_LIMIT_MARGIN``, the limit is recorded as None,
      and a "running" deadline never comes before the one recorded at queued.

    Arguments:
        status {str} -- Submission.QUEUED or Submission.RUNNING
        now {datetime} -- when the worker reported the status
        reported_limit -- the limit, in seconds, the worker sent, or None
        recorded_limit {int or None} -- the submission's job_time_limit
        recorded_deadline {datetime or None} -- its job_deadline_at
        challenge_limit {int} -- the challenge's current time limit
    Returns:
        (int or None, datetime) -- the Job's time limit, None if unknown, and
        when the Job must have ended
    """
    limit = _parse_time_limit(reported_limit)
    if limit is None and status == Submission.RUNNING:
        limit = recorded_limit
    if limit is not None:
        return limit, _job_deadline(status, now, timedelta(seconds=limit))
    deadline = _job_deadline(
        status,
        now,
        timedelta(seconds=challenge_limit) + UNKNOWN_TIME_LIMIT_MARGIN,
    )
    if status == Submission.RUNNING and recorded_deadline is not None:
        deadline = max(deadline, recorded_deadline)
    return None, deadline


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


# When a submission entered its current state: the first of these fields that
# is set.
# - Waiting statuses: a re-run keeps the original submitted_at and sets
#   rerun_resumed_at, as does a resume. started_at is not used, because a
#   re-run copies it from the original submission.
# - Queued or running: the PATCH that reports either status sets started_at,
#   so for those statuses it is current.
WAITING_SINCE_FIELDS = ("rerun_resumed_at", "submitted_at")
JOB_SINCE_FIELDS = ("started_at", "rerun_resumed_at", "submitted_at")


def _first_set_before(fields, cutoff):
    """
    Match rows whose first non-null field of ``fields`` is before ``cutoff``.

    The same test as ``Coalesce(*fields) < cutoff``, written on the columns
    themselves so it also works inside an aggregate's filter and an update.
    """
    match = _NO_SUBMISSIONS
    earlier_unset = Q()
    for field in fields:
        match |= earlier_unset & Q(**{"{}__lt".format(field): cutoff})
        earlier_unset &= Q(**{"{}__isnull".format(field): True})
    return match


def _stale_filter(challenge, now):
    """
    Match pending submissions whose Job has certainly ended or never started.

    - Submitted or resuming: waiting longer than a Job would be allowed, the
      time limit plus the maximum queue wait, plus ``STALE_GRACE``. Counted
      from submission, or from the re-run or resume.
    - Queued or running: more than ``STALE_GRACE`` past the deadline recorded
      when the worker reported the status (see
      ``get_code_upload_job_deadline``). A later change to the challenge's
      time limit does not move it. When the Job's own limit is unknown, the
      deadline is padded by ``UNKNOWN_TIME_LIMIT_MARGIN``. Migration 0029
      recorded padded deadlines for the submissions already queued or running
      when it was added.
    - Queued or running without a recorded deadline, which only a status set
      outside the worker's reports leaves: the same deadlines, from the
      challenge's current limit, counted from when the status was set.
    """
    time_limit = timedelta(seconds=challenge.submission_time_limit)
    waiting_cutoff = now - (time_limit + get_max_queue_wait() + STALE_GRACE)
    running_cutoff = now - (time_limit + STALE_GRACE)
    with_job = (Submission.QUEUED, Submission.RUNNING)
    no_deadline = Q(job_deadline_at__isnull=True)
    return (
        (
            Q(status__in=WAITING_FOR_WORKER_STATUSES)
            & _first_set_before(WAITING_SINCE_FIELDS, waiting_cutoff)
        )
        | Q(status__in=with_job, job_deadline_at__lt=now - STALE_GRACE)
        | (
            no_deadline
            & Q(status=Submission.QUEUED)
            & _first_set_before(JOB_SINCE_FIELDS, waiting_cutoff)
        )
        | (
            no_deadline
            & Q(status=Submission.RUNNING)
            & _first_set_before(JOB_SINCE_FIELDS, running_cutoff)
        )
    )


def awaiting_scoring_filter(challenge):
    """
    Match static code-upload submissions whose GPU run has finished.

    The sidecar uploads the predictions as ``submission_input_file`` at the
    end of the run, and the status stays "running" until scoring finishes. A
    re-run creates a new submission with this file cleared, so the file always
    belongs to the current run.
    """
    if not challenge.is_static_dataset_code_upload:
        return _NO_SUBMISSIONS
    return (
        Q(status=Submission.RUNNING)
        & Q(submission_input_file__isnull=False)
        & ~Q(submission_input_file="")
    )


def _pending_submissions(challenge):
    return Submission.objects.filter(
        challenge_phase__challenge=challenge, status__in=PENDING_STATUSES
    )


def get_stale_pending_submissions(challenge, now=None):
    """
    Return the challenge's pending submissions that are stuck.

    Static submissions waiting only for scoring are left out: they no longer
    hold a GPU, and scoring may still finish.
    """
    now = now or timezone.now()
    return (
        _pending_submissions(challenge)
        .filter(_stale_filter(challenge, now))
        .exclude(awaiting_scoring_filter(challenge))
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
    - ``pending_on_demand_submissions``: those of ``pending_submissions``
      whose current Job the worker moved to the challenge's On-Demand
      fallback nodegroup. The autoscale Lambda scales that nodegroup for
      them, and the main nodegroup for the rest.

    Every count comes from one query, so all of them see the same
    submissions. Separate queries could disagree about a submission that
    changed between them, and a count that wrongly came out as zero would
    scale the nodegroup down under a running Job.
    """
    now = now or timezone.now()
    worker = has_live_worker(challenge)
    awaiting_scoring_q = awaiting_scoring_filter(challenge)
    stale_q = _stale_filter(challenge, now) & ~awaiting_scoring_q
    waiting_for_worker_q = (
        _NO_SUBMISSIONS
        if worker
        else Q(status__in=WAITING_FOR_WORKER_STATUSES)
        & ~awaiting_scoring_q
        & ~stale_q
    )
    # Only a queued or running submission has a Job. A resumed one still
    # lists its old Job until the worker makes a new one, on Spot.
    on_demand_q = (
        Q(status__in=(Submission.QUEUED, Submission.RUNNING))
        & Q(job_name__last__endswith=ON_DEMAND_JOB_NAME_SUFFIX)
        & ~awaiting_scoring_q
        & ~stale_q
    )
    counts = _pending_submissions(challenge).aggregate(
        total=Count("id"),
        awaiting_scoring=Count("id", filter=awaiting_scoring_q),
        stale=Count("id", filter=stale_q),
        waiting_for_worker=Count("id", filter=waiting_for_worker_q),
        on_demand=Count("id", filter=on_demand_q),
        **{
            "status_{}".format(status): Count("id", filter=Q(status=status))
            for status in PENDING_STATUSES
        },
    )
    excluded = {
        reason: counts[reason]
        for reason in ("awaiting_scoring", "stale", "waiting_for_worker")
    }
    return {
        "status_counts": {
            status: counts["status_{}".format(status)]
            for status in PENDING_STATUSES
        },
        "pending_submissions": counts["total"] - sum(excluded.values()),
        "excluded": excluded,
        "has_worker": worker,
        "pending_on_demand_submissions": counts["on_demand"],
    }
