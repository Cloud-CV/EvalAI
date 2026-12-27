import logging
from datetime import timedelta

from base.utils import send_slack_notification
from celery.exceptions import SoftTimeLimitExceeded
from challenges.aws_utils import (
    SPOT_QUOTA_ERROR_CODE,
    get_fallback_nodegroup_state,
    get_spot_quota_exceeded,
    is_on_demand_fallback_enabled,
    read_spot_launch_failures,
    record_spot_launch_failures,
    trigger_eks_node_autoscale,
)
from challenges.models import Challenge, ChallengePhase
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from participants.models import ParticipantTeam
from participants.utils import get_participant_team_id_of_user_for_a_challenge
from rest_framework.exceptions import NotAcceptable

from evalai.celery import app

from .admission import lock_challenge_mode
from .code_upload_pending import (
    PENDING_STATUSES,
    WAITING_FOR_WORKER_STATUSES,
    awaiting_scoring_filter,
    get_stale_pending_submissions,
    has_live_worker,
)
from .downloads import DOWNLOAD_TIMEOUT, get_file_from_url
from .endpoint_credentials import purge_expired_endpoint_credentials
from .models import Submission
from .s3_retention import attach_artifact_retention_tags
from .scoring_outbox import queue_downloaded_submission, queue_pending_scoring
from .serializers import SubmissionSerializer

logger = logging.getLogger(__name__)


def _record_cancelled_url_submission(
    participant_team, challenge_phase, user, request_data
):
    Submission.objects.create(
        participant_team=participant_team,
        challenge_phase=challenge_phase,
        created_by=user,
        status=Submission.CANCELLED,
        completed_at=timezone.now(),
        method_name=request_data.get("method_name", ""),
        method_description=request_data.get("method_description", ""),
        project_url=request_data.get("project_url", ""),
        publication_url=request_data.get("publication_url", ""),
        stderr_file=ContentFile(
            b"URL submission cancelled: challenge uses API-endpoint evaluation mode.\n",
            name="stderr.txt",
        ),
    )


# The prefork worker can interrupt a blocked read even when bytes arrive
# frequently enough to keep the socket timeout from firing.
@app.task(soft_time_limit=DOWNLOAD_TIMEOUT, time_limit=DOWNLOAD_TIMEOUT + 60)
def download_file_and_publish_submission_message(
    request_data, user_pk, request_method, challenge_phase_id
):
    """
    Download submission file from url and send it for the evaluation
    """
    user = User.objects.get(pk=user_pk)
    challenge_phase = ChallengePhase.objects.get(pk=challenge_phase_id)
    if challenge_phase.challenge.is_endpoint_evaluation:
        logger.warning(
            "Skipping URL-based submission task: endpoint evaluation enabled "
            "for challenge_pk=%s phase_pk=%s",
            challenge_phase.challenge.pk,
            challenge_phase.pk,
        )
        participant_team_id = get_participant_team_id_of_user_for_a_challenge(
            user, challenge_phase.challenge.pk
        )
        if participant_team_id is not None:
            participant_team = ParticipantTeam.objects.filter(
                pk=participant_team_id
            ).first()
            if participant_team is not None:
                _record_cancelled_url_submission(
                    participant_team, challenge_phase, user, request_data
                )
        return
    if (
        challenge_phase.challenge.is_submission_paused
        or challenge_phase.is_submission_paused
    ):
        logger.warning(
            "Skipping URL-based submission task: submissions paused for "
            "challenge_pk=%s phase_pk=%s",
            challenge_phase.challenge.pk,
            challenge_phase.pk,
        )
        return
    participant_team_id = get_participant_team_id_of_user_for_a_challenge(
        user, challenge_phase.challenge.pk
    )
    participant_team = ParticipantTeam.objects.get(pk=participant_team_id)
    request = HttpRequest()
    request.method = request_method
    request.user = user
    try:
        with get_file_from_url(request_data["file_url"]) as input_file:
            data = {
                "input_file": input_file,
                "method_name": request_data["method_name"],
                "method_description": request_data["method_description"],
                "project_url": request_data["project_url"],
                "publication_url": request_data["publication_url"],
                "status": Submission.SUBMITTED,
            }
            serializer = SubmissionSerializer(
                data=data,
                context={
                    "participant_team": participant_team,
                    "challenge_phase": challenge_phase,
                    "request": request,
                },
            )
            if not serializer.is_valid():
                logger.warning("URL submission did not pass validation")
                return
            try:
                with transaction.atomic():
                    lock_challenge_mode(challenge_phase, expect_endpoint=False)
                    # The primary key is part of the storage path and tags.
                    # Allocate it before writing the file. An interrupted PUT
                    # must not leave an untagged object outside the transaction.
                    submission = serializer.save(input_file="")
                    submission.input_file = input_file
                    attach_artifact_retention_tags(
                        submission, submission.input_file
                    )
                    pending_since = timezone.now()
                    submission.scoring_publish_pending_since = pending_since
                    submission.save(
                        update_fields=[
                            "input_file",
                            "scoring_publish_pending_since",
                            "modified_at",
                        ]
                    )
            except NotAcceptable:
                logger.warning(
                    "Skipping URL-based submission task: evaluation mode "
                    "changed for challenge_pk=%s phase_pk=%s",
                    challenge_phase.challenge_id,
                    challenge_phase.pk,
                )
                _record_cancelled_url_submission(
                    participant_team, challenge_phase, user, request_data
                )
                return

        if queue_downloaded_submission(submission, pending_since):
            logger.info("Message published to submission worker successfully!")
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        # HTTP exceptions and tracebacks can include a signed URL.
        logger.error("URL submission failed (%s)", type(exc).__name__)


@app.task
def verify_new_worker_activations():
    """Verify workers first activated between releases, using this build."""
    import os

    revision = os.environ.get("EVALAI_GIT_REVISION")
    if not revision or revision == "unknown":
        return
    try:
        call_command("worker_rollout", "activate", commit_id=revision)
    except CommandError:
        logger.warning(
            "Worker activation deferred. Check worker_rollout status."
        )


@app.task
def tag_submission_artifact_retention_tags(submission_pk, artifact_paths):
    from .s3_retention import tag_submission_artifacts_for_retention

    try:
        submission = Submission.objects.select_related(
            "challenge_phase", "challenge_phase__challenge"
        ).get(pk=submission_pk)
    except Submission.DoesNotExist:
        return
    tag_submission_artifacts_for_retention(submission, artifact_paths)


STALE_SUBMISSION_STDERR = (
    "EvalAI marked this submission failed because it stayed '{status}' "
    "longer than this challenge's time limit and queue wait allow, so it "
    "could no longer be running. Please resubmit, or ask the challenge host "
    "to re-run it.\n"
)

# How often the "submissions waiting but no worker" alert may repeat for one
# challenge.
NO_WORKER_ALERT_INTERVAL_SECONDS = 6 * 60 * 60

# How far back a Spot challenge's node launches are read. The code-upload
# worker moves a submission to On-Demand once it has waited this long for a
# node (its SPOT_CAPACITY_WAIT_SECONDS), so a failure older than this has
# already cost each waiting submission that wait.
SPOT_LAUNCH_LOOKBACK = timedelta(minutes=30)

# How often the "Spot nodes cannot start" alert may repeat for one challenge.
SPOT_LAUNCH_ALERT_INTERVAL_SECONDS = 6 * 60 * 60

# How long a check of a challenge's Spot launches holds off another: just
# under the task's 5-minute interval, so the next scheduled run is not
# skipped. The lock is left to expire, never released, so a check cannot
# release one that another run took after its own expired.
SPOT_LAUNCH_CHECK_LOCK_SECONDS = 4 * 60

SPOT_QUOTA_ADVICE = (
    "MaxSpotInstanceCountExceeded means the AWS account's Spot vCPU quota "
    "for this instance family is too small for one node: raise it in "
    "Service Quotas, or set the challenge to On-Demand. "
)
SPOT_QUOTA_MOVES = (
    "Until then, the worker moves each submission to On-Demand as soon as it "
    "waits for a node."
)
SPOT_CAPACITY_WAITS = (
    "Until a Spot node starts, each submission waits for one and moves to "
    "On-Demand after the worker's SPOT_CAPACITY_WAIT_SECONDS (30 minutes by "
    "default)."
)
SPOT_NO_FALLBACK = (
    "This challenge has no ready On-Demand fallback nodegroup, so its "
    "submissions wait until a Spot node starts."
)


def _stage_stale_stderr(submission, previous_status):
    """
    Write the stderr file explaining why a stuck submission failed.

    It is written before the submission is failed, so a storage error cannot
    leave a failed submission without its node released and its alert sent.

    Returns:
        the stored file's name, or None if it could not be written
    """
    try:
        submission.stderr_file.save(
            "stderr.txt",
            ContentFile(
                STALE_SUBMISSION_STDERR.format(status=previous_status)
            ),
            save=False,
        )
    except Exception:
        logger.exception(
            "Could not write the stderr of stuck submission %s.", submission.pk
        )
        return None
    return submission.stderr_file.name


def _discard_staged_stderr(submission, name):
    try:
        submission.stderr_file.storage.delete(name)
    except Exception:
        logger.exception(
            "Could not delete unused stderr %s of submission %s.",
            name,
            submission.pk,
        )


def _fail_stale_submissions(challenge, now):
    """
    Mark the challenge's stuck submissions failed.

    The update only applies to a submission that has not changed since it
    was found stuck: same status, same modified_at, and for a static
    challenge still no predictions uploaded. A submission that the worker or
    sidecar updated meanwhile is left alone, including an upload that leaves
    its status "running".

    Returns:
        list of (submission pk, previous status) tuples
    """
    failed = []
    for submission in get_stale_pending_submissions(challenge, now):
        previous_status = submission.status
        stderr_name = _stage_stale_stderr(submission, previous_status)
        changes = {
            "status": Submission.FAILED,
            "completed_at": now,
            "modified_at": now,
        }
        if stderr_name:
            changes["stderr_file"] = stderr_name
        updated = (
            Submission.objects.filter(
                pk=submission.pk,
                status=previous_status,
                modified_at=submission.modified_at,
            )
            .exclude(awaiting_scoring_filter(challenge))
            .update(**changes)
        )
        if not updated:
            if stderr_name:
                _discard_staged_stderr(submission, stderr_name)
            continue
        logger.warning(
            "Failed stuck submission %s of challenge %s (was %s).",
            submission.pk,
            challenge.pk,
            previous_status,
        )
        failed.append((submission.pk, previous_status))
    return failed


def _send_code_upload_alert(challenge, text, value):
    """Post the alert to Slack and return whether Slack accepted it."""
    response = send_slack_notification(
        message={
            "text": text,
            "fields": [
                {
                    "title": "Challenge {} ({})".format(
                        challenge.pk, challenge.title
                    ),
                    "value": value,
                    "short": False,
                }
            ],
        }
    )
    # send_slack_notification returns None when the post itself fails.
    return bool(response is not None and response.ok)


def _alert_if_waiting_without_worker(challenge, now):
    """
    Alert when submissions are waiting and the challenge has no worker.

    Nothing can start those submissions, and the node autoscaler no longer
    keeps a node up for them, so they would otherwise sit unnoticed until
    they are failed as stuck. Ended and disabled challenges are skipped.
    """
    if has_live_worker(challenge) or challenge.is_disabled:
        return False
    if challenge.end_date and challenge.end_date <= now:
        return False
    waiting = Submission.objects.filter(
        challenge_phase__challenge=challenge,
        status__in=WAITING_FOR_WORKER_STATUSES,
    ).count()
    if not waiting:
        return False
    # cache.add only sets a missing key, so the alert repeats at most once
    # per interval while the problem lasts, and two runs at once cannot both
    # send it.
    alert_key = "code-upload-no-worker-alert-{}".format(challenge.pk)
    if not cache.add(alert_key, True, NO_WORKER_ALERT_INTERVAL_SECONDS):
        return False
    delivered = _send_code_upload_alert(
        challenge,
        "Submissions are waiting, but the challenge has no worker",
        "{} submission(s) are submitted or resuming, and the worker is {}. "
        "Start the worker, or they will be failed as stuck once they pass "
        "the queue wait limit.".format(
            waiting,
            "stopped"
            if challenge.workers == 0
            else "deleted or never started",
        ),
    )
    if not delivered:
        # Free the slot so the next run tries again, rather than staying
        # quiet for the rest of the interval.
        cache.delete(alert_key)
    return delivered


@app.task
def apply_pending_challenge_update(pk):
    from .challenge_updates import process_update

    try:
        process_update(pk)
    except Exception:
        # The pending row remains available on an interrupted delivery.
        logger.warning(
            "Could not apply challenge update %s. Retrying later.", pk
        )


@app.task
def retry_pending_challenge_updates():
    from .challenge_updates import retry_updates

    retry_updates()


@app.task
def queue_pending_scoring_messages():
    """
    Retry interrupted handoffs for URL inputs and static predictions.

    Runs on a schedule (see ``CELERY_BEAT_SCHEDULE``). See
    ``jobs.scoring_outbox`` for when a scoring message counts as lost.

    Returns:
        int: the number of submissions queued for scoring
    """
    from .selection import recover_upload_selections

    queued = queue_pending_scoring()
    recover_upload_selections()
    return len(queued)


@app.task
def fail_stale_code_upload_submissions():
    """
    Fail stuck code-upload submissions and alert on challenges with no worker.

    A submission stuck in a pending status kept its challenge's GPU node up
    and, in the case of a deleted worker, sat unnoticed for days. Runs on a
    schedule (see ``CELERY_BEAT_SCHEDULE``) over the docker-based, non-remote
    challenges that have pending submissions. See
    ``jobs.code_upload_pending`` for when a submission counts as stuck.

    Returns:
        int: the number of submissions failed
    """
    now = timezone.now()
    challenge_pks = (
        Submission.objects.filter(
            status__in=PENDING_STATUSES,
            challenge_phase__challenge__is_docker_based=True,
            challenge_phase__challenge__remote_evaluation=False,
        )
        .values_list("challenge_phase__challenge", flat=True)
        .distinct()
    )
    total_failed = 0
    for challenge in Challenge.objects.filter(pk__in=list(challenge_pks)):
        try:
            failed = _fail_stale_submissions(challenge, now)
            if failed:
                total_failed += len(failed)
                # Let the node autoscaler release nodes held for these.
                trigger_eks_node_autoscale(
                    challenge.pk, trigger_source="stale_submissions_failed"
                )
                _send_code_upload_alert(
                    challenge,
                    "Failed {} stuck code-upload submission(s)".format(
                        len(failed)
                    ),
                    ", ".join(
                        "{} (was {})".format(pk, status)
                        for pk, status in failed
                    ),
                )
            _alert_if_waiting_without_worker(challenge, now)
        except Exception:  # pylint: disable=broad-exception-caught
            # One challenge must not stop the others from being checked.
            logger.exception(
                "Failed to check challenge %s for stuck submissions.",
                challenge.pk,
            )
    return total_failed


def _has_on_demand_fallback(challenge):
    """
    Return whether the worker may move the challenge's submissions to
    On-Demand: what the challenge API tells it as on_demand_fallback.
    """
    name, ready = get_fallback_nodegroup_state(challenge.pk)
    return bool(name and ready and is_on_demand_fallback_enabled(challenge))


def _spot_launch_alert_text(challenge, failures):
    """Return the alert's text for failures from get_failed_spot_launches."""
    return (
        "{} Spot node launch(es) failed since {:%H:%M} UTC. The latest: {} "
        "{}{}".format(
            failures["count"],
            failures["first_failed_at"],
            failures["reason"],
            SPOT_QUOTA_ADVICE
            if SPOT_QUOTA_ERROR_CODE in failures["error_codes"]
            else "",
            # What the worker is told (the recorded refusal), not these
            # failures alone: ambiguous ones keep an earlier refusal, and a
            # resent alert's failures may predate a launch that succeeded.
            (
                SPOT_NO_FALLBACK
                if not _has_on_demand_fallback(challenge)
                else SPOT_QUOTA_MOVES
                if get_spot_quota_exceeded(challenge.pk)
                else SPOT_CAPACITY_WAITS
            ),
        )
    )


def _alert_if_spot_cannot_start(challenge):
    """
    Alert when a Spot challenge's Spot nodes fail to start.

    Its submissions then each wait for a node and move to On-Demand one by
    one, which nothing else reports: when an AWS account's Spot GPU quota
    was 0, submissions were delayed this way for hours before anyone
    noticed. Whether the quota refuses them is also recorded, for the
    worker (see record_spot_launch_failures).

    The failures of an alert Slack did not take are kept, and the alert is
    sent again on the next runs, even once they are older than
    SPOT_LAUNCH_LOOKBACK: Auto Scaling retries a failing launch less often
    as the failures go on (up to 32 minutes apart on that challenge), so the
    next run may see none. They are kept for SPOT_LAUNCH_ALERT_INTERVAL_SECONDS
    from when they were last seen, which a failed resend does not extend, so
    an alert Slack refuses for that long is dropped rather than sent hours
    late. Its text is written again for each attempt, so that what it says
    about the fallback is current.
    """
    # One check of a challenge at a time. A check that outlives the lock is
    # still kept from writing over a later one's reading: see
    # record_spot_launch_failures.
    lock_key = "spot-launch-check-{}".format(challenge.pk)
    if not cache.add(lock_key, True, SPOT_LAUNCH_CHECK_LOCK_SECONDS):
        return False
    return _check_spot_launches(challenge)


def _check_spot_launches(challenge):
    """The body of _alert_if_spot_cannot_start, run under its lock."""
    # The lookback is counted from this check, not from the start of the
    # run, which may have spent minutes on other challenges.
    observed_at = timezone.now()
    conclusive, failures = read_spot_launch_failures(
        challenge, observed_at - SPOT_LAUNCH_LOOKBACK
    )
    if conclusive:
        # Launches that settle nothing (unreadable, none attempted lately, or
        # one in progress) leave what was recorded until it expires.
        try:
            record_spot_launch_failures(challenge.pk, failures, observed_at)
        except Exception:  # pylint: disable=broad-exception-caught
            # The record only lets the worker skip the Spot wait: the alert
            # does not depend on it.
            logger.exception(
                "Could not record the Spot quota state of challenge %s.",
                challenge.pk,
            )
    undelivered_key = "spot-launch-failure-alert-undelivered-{}".format(
        challenge.pk
    )
    resending = not failures
    if resending:
        failures = cache.get(undelivered_key)
        if failures is None:
            return False
    # Written before the slot is taken: if writing it fails (it reads the
    # fallback state), the next run tries again rather than being held off
    # for the interval, with the failures kept, as it may no longer see them.
    try:
        text = _spot_launch_alert_text(challenge, failures)
    except Exception:
        _keep_undelivered_spot_alert(undelivered_key, failures, resending)
        raise
    # As for the no-worker alert: at most once per interval, and two runs at
    # once cannot both send it.
    alert_key = "spot-launch-failure-alert-{}".format(challenge.pk)
    if not cache.add(alert_key, True, SPOT_LAUNCH_ALERT_INTERVAL_SECONDS):
        return False
    delivered = _send_code_upload_alert(
        challenge, "Spot nodes cannot start", text
    )
    if delivered:
        cache.delete(undelivered_key)
    else:
        # Free the slot for the next run, and keep what it has to report.
        cache.delete(alert_key)
        _keep_undelivered_spot_alert(undelivered_key, failures, resending)
    return delivered


def _keep_undelivered_spot_alert(key, failures, resending):
    """
    Keep the failures of a Spot alert that was not sent, for the next runs.

    Failures this run saw are kept for SPOT_LAUNCH_ALERT_INTERVAL_SECONDS.
    Kept failures it failed to resend are left as they are, to expire when
    they were due to.
    """
    if not resending:
        cache.set(key, failures, SPOT_LAUNCH_ALERT_INTERVAL_SECONDS)


@app.task
def alert_on_failed_spot_launches():
    """
    Alert on Spot challenges whose Spot nodes fail to start.

    Runs on a schedule (see ``CELERY_BEAT_SCHEDULE``) over the docker-based,
    non-remote challenges on Spot that have pending submissions, the only
    ones a failed launch delays.

    Returns:
        int: the number of alerts sent
    """
    challenge_pks = (
        Submission.objects.filter(
            status__in=PENDING_STATUSES,
            challenge_phase__challenge__is_docker_based=True,
            challenge_phase__challenge__remote_evaluation=False,
            challenge_phase__challenge__worker_capacity_type="SPOT",
        )
        .values_list("challenge_phase__challenge", flat=True)
        .distinct()
    )
    sent = 0
    for challenge in Challenge.objects.filter(pk__in=list(challenge_pks)):
        try:
            if _alert_if_spot_cannot_start(challenge):
                sent += 1
        except Exception:  # pylint: disable=broad-exception-caught
            # One challenge must not stop the others from being checked.
            logger.exception(
                "Failed to check the Spot node launches of challenge %s.",
                challenge.pk,
            )
    return sent


@app.task
def purge_expired_endpoint_credentials_task():
    """Periodically purge expired or terminal-submission API credentials."""
    return purge_expired_endpoint_credentials()
