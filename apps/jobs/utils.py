import datetime
import ipaddress
import logging
import os
import socket
import tempfile
import urllib.request
from urllib.parse import urlparse

import requests
from base.utils import get_model_object, suppress_autotime
from challenges.models import ChallengePhaseSplit, LeaderboardData
from challenges.utils import get_challenge_phase_model
from django.conf import settings
from django.contrib.auth.models import User
from django.db.models import ExpressionWrapper, F, Q, TextField, fields
from django.db.models.expressions import RawSQL
from django.utils import timezone
from hosts.utils import is_user_a_staff_or_host
from participants.models import ParticipantTeam
from participants.utils import get_participant_team_id_of_user_for_a_challenge
from rest_framework import status
from rest_framework.response import Response

from .constants import submission_status_to_exclude
from .models import Submission
from .serializers import SubmissionSerializer

get_submission_model = get_model_object(Submission)
get_challenge_phase_split_model = get_model_object(ChallengePhaseSplit)

logger = logging.getLogger(__name__)


def response_if_submissions_paused(challenge, challenge_phase):
    """
    Return HTTP 406 if new submissions are paused at challenge or phase level.
    Error payloads match challenge_submission.
    """
    if challenge.is_submission_paused:
        response_data = {
            "error": "Submissions are currently paused for this challenge. Please try again later."
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)
    if challenge_phase.is_submission_paused:
        response_data = {
            "error": "Submissions are currently paused for this challenge phase. Please try again later."
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)
    return None


def get_remaining_submission_for_a_phase(
    user,
    challenge_phase_pk,
    challenge_pk,
    challenge_phase=None,
    participant_team_pk=None,
):
    """
    Returns the number of remaining submissions that a participant can
    do daily, monthly and in total to a particular challenge phase of a
    challenge.

    Args:
        user: The user making the request
        challenge_phase_pk: Primary key of the challenge phase
        challenge_pk: Primary key of the challenge
        challenge_phase: Optional pre-fetched ChallengePhase object to avoid N+1 queries
        participant_team_pk: Optional pre-fetched participant team PK to avoid
            repeated lookups when called in a loop
    """
    if challenge_phase is None:
        challenge_phase = get_challenge_phase_model(challenge_phase_pk)
    if participant_team_pk is None:
        participant_team_pk = get_participant_team_id_of_user_for_a_challenge(
            user, challenge_pk
        )

    # Conditional check for the existence of participant team of the user.
    if not participant_team_pk:
        response_data = {"error": "You haven't participated in the challenge"}
        return response_data, status.HTTP_403_FORBIDDEN

    max_submissions_count = challenge_phase.max_submissions
    max_submissions_per_month_count = challenge_phase.max_submissions_per_month
    max_submissions_per_day_count = challenge_phase.max_submissions_per_day

    submissions_done = Submission.objects.filter(
        challenge_phase__challenge=challenge_pk,
        challenge_phase=challenge_phase_pk,
        participant_team=participant_team_pk,
    ).exclude(status__in=submission_status_to_exclude)

    submissions_done_this_month = submissions_done.filter(
        submitted_at__gte=timezone.now().replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
    )

    # Get the submissions_done_today by midnight time of the day
    submissions_done_today = submissions_done.filter(
        submitted_at__gte=timezone.now().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    )

    submissions_done_count = submissions_done.count()
    submissions_done_this_month_count = submissions_done_this_month.count()
    submissions_done_today_count = submissions_done_today.count()

    # Check for maximum submission limit
    if submissions_done_count >= max_submissions_count:
        response_data = {
            "message": "You have exhausted maximum submission limit!",
            "submission_limit_exceeded": True,
        }
        return response_data, status.HTTP_200_OK

    # Check for monthy submission limit
    elif submissions_done_this_month_count >= max_submissions_per_month_count:
        date_time_now = timezone.now()
        next_month_start_date_time = date_time_now + datetime.timedelta(
            days=+30
        )
        next_month_start_date_time = next_month_start_date_time.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        remaining_time = next_month_start_date_time - date_time_now

        if submissions_done_today_count >= max_submissions_per_day_count:
            response_data = {
                "message": "Both daily and monthly submission limits are exhausted!",
                "remaining_time": remaining_time,
            }
        else:
            response_data = {
                "message": "You have exhausted this month's submission limit!",
                "remaining_time": remaining_time,
            }
        return response_data, status.HTTP_200_OK

    # Checks if #today's successful submission is greater than or equal to max
    # submission per day
    elif submissions_done_today_count >= max_submissions_per_day_count:
        date_time_now = timezone.now()
        date_time_tomorrow = date_time_now + datetime.timedelta(1)
        # Get the midnight time of the day i.e. 12:00 AM of next day.
        midnight = date_time_tomorrow.replace(hour=0, minute=0, second=0)
        remaining_time = midnight - date_time_now

        response_data = {
            "message": "You have exhausted today's submission limit!",
            "remaining_time": remaining_time,
        }
        return response_data, status.HTTP_200_OK

    else:
        # calculate the remaining submissions from total submissions.
        remaining_submission_count = (
            max_submissions_count - submissions_done_count
        )
        # Calculate the remaining submissions for current month.
        remaining_submissions_this_month_count = (
            max_submissions_per_month_count - submissions_done_this_month_count
        )
        # Calculate the remaining submissions for today.
        remaining_submissions_today_count = (
            max_submissions_per_day_count - submissions_done_today_count
        )

        remaining_submissions_this_month_count = min(
            remaining_submission_count, remaining_submissions_this_month_count
        )
        remaining_submissions_today_count = min(
            remaining_submissions_this_month_count,
            remaining_submissions_today_count,
        )

        response_data = {
            "remaining_submissions_this_month_count": remaining_submissions_this_month_count,
            "remaining_submissions_today_count": remaining_submissions_today_count,
            "remaining_submissions_count": remaining_submission_count,
        }
        return response_data, status.HTTP_200_OK


def is_safe_url(url):
    """
    Validate URL to prevent SSRF attacks by checking for:
    - Valid HTTP/HTTPS scheme only
    - No access to private/internal IP ranges
    - No access to loopback addresses
    - No access to link-local addresses
    
    :param url: URL string to validate
    :return: Tuple of (is_valid: bool, error_message: str or None)
    """
    try:
        # Parse the URL
        parsed_url = urlparse(url)
        
        # Only allow HTTP and HTTPS schemes
        if parsed_url.scheme not in ('http', 'https'):
            return False, f"Invalid URL scheme '{parsed_url.scheme}'. Only HTTP and HTTPS are allowed."
        
        # Get the hostname
        hostname = parsed_url.hostname
        if not hostname:
            return False, "URL must contain a valid hostname."
        
        # Resolve hostname to IP addresses
        try:
            # Get all IP addresses for the hostname
            addr_info = socket.getaddrinfo(hostname, None)
            ip_addresses = [info[4][0] for info in addr_info]
        except socket.gaierror as e:
            return False, f"Cannot resolve hostname '{hostname}': {str(e)}"
        
        # Check each resolved IP address
        for ip_str in ip_addresses:
            try:
                ip_obj = ipaddress.ip_address(ip_str)
                
                # Block loopback addresses FIRST (127.0.0.0/8, ::1)
                # Note: is_private also returns True for loopback, so check this first
                if ip_obj.is_loopback:
                    return False, f"Access to loopback addresses is not allowed: {ip_str}"
                
                # Block link-local addresses (169.254.0.0/16, fe80::/10)
                # Note: is_private also returns True for link-local, so check before is_private
                if ip_obj.is_link_local:
                    return False, f"Access to link-local addresses is not allowed: {ip_str}"
                
                # Block private IP ranges (RFC 1918: 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16)
                if ip_obj.is_private:
                    return False, f"Access to private IP addresses is not allowed: {ip_str}"
                
                # Block multicast addresses
                if ip_obj.is_multicast:
                    return False, f"Access to multicast addresses is not allowed: {ip_str}"
                
                # Block reserved addresses
                if ip_obj.is_reserved:
                    return False, f"Access to reserved IP addresses is not allowed: {ip_str}"
                
                # Block unspecified addresses (0.0.0.0, ::)
                if ip_obj.is_unspecified:
                    return False, f"Access to unspecified addresses is not allowed: {ip_str}"
                
            except ValueError as e:
                return False, f"Invalid IP address '{ip_str}': {str(e)}"
        
        # All checks passed
        return True, None
        
    except Exception as e:
        logger.error(f"Error validating URL safety: {str(e)}")
        return False, f"URL validation error: {str(e)}"


def is_url_valid(url):
    """
    Checks that a given URL is reachable and safe (prevents SSRF attacks).
    :param url: A URL
    :return type: bool
    """
    # First check if URL is safe (SSRF protection)
    is_safe, error_message = is_safe_url(url)
    if not is_safe:
        logger.warning(f"Unsafe URL rejected: {url}. Reason: {error_message}")
        return False
    
    # Then check if URL is reachable
    request = urllib.request.Request(url)
    request.get_method = lambda: "HEAD"
    try:
        urllib.request.urlopen(request, timeout=10)
        return True
    except urllib.request.HTTPError:
        return False
    except Exception as e:
        logger.error(f"Error checking URL reachability: {str(e)}")
        return False


def get_file_from_url(url):
    """
    Get file object from a URL with SSRF protection.
    
    :param url: URL string to download file from
    :return: Dictionary with file name and temp directory path
    :raises: ValueError if URL is unsafe or RuntimeError on download failure
    """
    # Validate URL safety before downloading
    is_safe, error_message = is_safe_url(url)
    if not is_safe:
        logger.error(f"Attempted to download from unsafe URL: {url}. Reason: {error_message}")
        raise ValueError(f"URL validation failed: {error_message}")
    
    BASE_TEMP_DIR = tempfile.mkdtemp()
    file_name = url.split("/")[-1]
    file_path = os.path.join(BASE_TEMP_DIR, file_name)
    file_obj = {}
    headers = {"user-agent": "Wget/1.16 (linux-gnu)"}
    
    try:
        response = requests.get(url, stream=True, headers=headers, timeout=30)
        response.raise_for_status()  # Raise exception for bad status codes
        
        with open(file_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=1024):
                if chunk:
                    f.write(chunk)
        
        file_obj["name"] = file_name
        file_obj["temp_dir_path"] = BASE_TEMP_DIR
        return file_obj
        
    except requests.RequestException as e:
        logger.error(f"Failed to download file from {url}: {str(e)}")
        # Clean up temp directory if download fails
        if os.path.exists(BASE_TEMP_DIR):
            import shutil
            shutil.rmtree(BASE_TEMP_DIR, ignore_errors=True)
        raise RuntimeError(f"File download failed: {str(e)}")


def handle_submission_rerun(submission, updated_status):
    """
    Function to handle the submission re-running. It is handled in the following way -
    1. Invalidate the old submission
    2. Create a new submission object for the re-running submission

    Arguments:
        submission {Submission Model class object} -- submission object
        updated_status {str} -- Updated status for current submission
    """

    data = {"status": updated_status}
    serializer = SubmissionSerializer(submission, data=data, partial=True)
    if serializer.is_valid():
        serializer.save()

    submission.pk = None
    submission.stdout_file = None
    submission.stderr_file = None
    submission.submission_input_file = None
    submission.scoring_publish_pending_since = None
    submission.environment_log_file = None
    submission.submission_result_file = None
    submission.submission_metadata_file = None
    submission.job_time_limit = None
    submission.job_deadline_at = None
    with suppress_autotime(submission, ["submitted_at"]):
        submission.submitted_at = submission.submitted_at
        submission.rerun_resumed_at = timezone.now()
        submission.save()

    message = {
        "challenge_pk": submission.challenge_phase.challenge.pk,
        "phase_pk": submission.challenge_phase.pk,
        "submission_pk": submission.pk,
        "is_static_dataset_code_upload_submission": False,
    }

    if submission.challenge_phase.challenge.is_docker_based:
        try:
            response = requests.get(submission.input_file.url)
        except Exception:
            logger.exception("Failed to get input_file")
            return

        if response and response.status_code == 200:
            message["submitted_image_uri"] = response.json()[
                "submitted_image_uri"
            ]
            if submission.challenge_phase.challenge.is_static_dataset_code_upload:
                message["is_static_dataset_code_upload_submission"] = True

    return message


def is_job_failure_superseded(submission):
    """Return True if a code-upload Job's failure no longer decides the outcome.

    The worker reads a submission, then its Job, then reports the failure,
    and the submission can move on in between. A finished, partially
    evaluated or cancelled submission keeps that status. A static
    code-upload submission whose predictions were accepted belongs to the
    scoring worker, which reports the outcome, failures included. A failed
    submission is failed again, which adds the Job's logs.
    """
    if submission.status in (
        Submission.FINISHED,
        Submission.PARTIALLY_EVALUATED,
        Submission.CANCELLED,
    ):
        return True
    return bool(
        submission.challenge_phase.challenge.is_static_dataset_code_upload
        and submission.submission_input_file
    )


def get_job_that_superseded(submission, job_name):
    """Return the submission's latest Job if it is not job_name, else None.

    The code-upload worker names the Job whose failure it reports. A
    worker that read the submission before another worker moved it to
    On-Demand can find the Spot Job gone and report it failed: that
    report is about a Job the submission no longer runs as.
    """
    jobs = submission.job_name or []
    if job_name and jobs and jobs[-1] != job_name:
        return jobs[-1]
    return None


def handle_submission_resume(submission, updated_status):
    """
    Function to handle the submission resuming. It is handled in the following way -
    1. Change the submissions status to resumed

    Arguments:
        submission {Submission Model class object} -- submission object
        updated_status {str} -- Updated status for current submission
    """

    data = {"status": updated_status}
    serializer = SubmissionSerializer(submission, data=data, partial=True)
    if serializer.is_valid():
        submission.rerun_resumed_at = timezone.now()
        # The resumed submission gets a new Job, reported queued afresh.
        reset = {"job_time_limit": None, "job_deadline_at": None}
        if submission.challenge_phase.challenge.is_static_dataset_code_upload:
            # The new run uploads its own predictions, and update_submission
            # scores only the first upload while the file is set.
            reset["submission_input_file"] = None
            reset["scoring_publish_pending_since"] = None
        serializer.save(**reset)

    message = {
        "challenge_pk": submission.challenge_phase.challenge.pk,
        "phase_pk": submission.challenge_phase.pk,
        "submission_pk": submission.pk,
        "is_static_dataset_code_upload_submission": False,
    }

    if submission.challenge_phase.challenge.is_docker_based:
        try:
            response = requests.get(submission.input_file.url)
        except Exception:
            logger.exception("Failed to get input_file")
            return

        if response and response.status_code == 200:
            message["submitted_image_uri"] = response.json()[
                "submitted_image_uri"
            ]
            if submission.challenge_phase.challenge.is_static_dataset_code_upload:
                message["is_static_dataset_code_upload_submission"] = True

    return message


def leaderboard_number(value):
    """
    Return a score read from a submission's results as a float, or None.

    The score is whatever JSON the host's evaluation script wrote, read as
    text: usually a number, sometimes a number written as a string, and
    sometimes an object, a list, true or other text, which are not scores.

    Arguments:
        value {[str]} -- The score as text, or None if there is none

    Returns:
        [float] -- The score, or None if it is missing or not a number
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def calculate_distinct_sorted_leaderboard_data(
    user, challenge_obj, challenge_phase_split, only_public_entries, order_by
):
    """
    Function to calculate and return the sorted leaderboard data

    Arguments:
        user {[Class object]} -- User model object
        challenge_obj {[Class object]} -- Challenge model object
        challenge_phase_split {[Class object]} -- Challenge phase split model object
        only_public_entries {[Boolean]} -- Boolean value to determine if the user wants to include private entries or not

    Returns:
        [list] -- Ranked list of participant teams to be shown on leaderboard
        [status] -- HTTP status code (200/400)
    """
    # Get the leaderboard associated with the Challenge Phase Split
    leaderboard = challenge_phase_split.leaderboard

    # Get the default order by key to rank the entries on the leaderboard
    default_order_by = None
    is_leaderboard_order_descending = (
        challenge_phase_split.is_leaderboard_order_descending
    )
    try:
        default_order_by = leaderboard.schema["default_order_by"]
    except KeyError:
        response_data = {
            "error": "Sorry, default_order_by key is missing in leaderboard schema!"
        }
        return response_data, status.HTTP_400_BAD_REQUEST
    # Use order by field from request only if it is valid
    try:
        if order_by in leaderboard.schema["labels"]:
            default_order_by = order_by
    except KeyError:
        response_data = {
            "error": "Sorry, labels key is missing in leaderboard schema!"
        }
        return response_data, status.HTTP_400_BAD_REQUEST

    leaderboard_schema = leaderboard.schema
    if (
        leaderboard_schema.get("metadata") is not None
        and leaderboard_schema.get("metadata").get(default_order_by)
        is not None
    ):
        is_leaderboard_order_descending = (
            leaderboard_schema["metadata"][default_order_by].get(
                "sort_ascending"
            )
            is False
        )

    # Exclude the submissions done by members of the host team
    # while populating leaderboard
    challenge_hosts_emails = (
        challenge_obj.creator.get_all_challenge_host_email()
    )
    is_challenge_phase_public = challenge_phase_split.challenge_phase.is_public
    # Exclude the submissions from challenge host team to be displayed on the
    # leaderboard of public phases
    challenge_hosts_emails = (
        [] if not is_challenge_phase_public else challenge_hosts_emails
    )

    challenge_host_or_staff = is_user_a_staff_or_host(user, challenge_obj.pk)

    all_banned_email_ids = challenge_obj.banned_email_ids

    # Check if challenge phase leaderboard is public for participant user or
    # not
    if (
        challenge_phase_split.visibility != ChallengePhaseSplit.PUBLIC
        and not challenge_host_or_staff
    ):
        response_data = {"error": "Sorry, the leaderboard is not public!"}
        return response_data, status.HTTP_400_BAD_REQUEST

    leaderboard_data = LeaderboardData.objects.filter(is_disabled=False)
    # Exclude host submissions using created_by_id (avoids auth_user JOIN in
    # main query; resolve emails to IDs with a single small query instead)
    if challenge_hosts_emails:
        host_user_ids = list(
            User.objects.filter(email__in=challenge_hosts_emails).values_list(
                "id", flat=True
            )
        )
        if host_user_ids:
            leaderboard_data = leaderboard_data.exclude(
                Q(submission__created_by_id__in=host_user_ids)
                & Q(submission__is_baseline=False)
            )

    # Get all the successful submissions related to the challenge phase split
    all_valid_submission_status = [Submission.FINISHED]

    # Handle the case for challenges with partial submission evaluation feature
    if challenge_phase_split.challenge_phase.is_partial_submission_evaluation_enabled:
        all_valid_submission_status.append(Submission.PARTIALLY_EVALUATED)

    leaderboard_data = leaderboard_data.filter(
        challenge_phase_split=challenge_phase_split,
        submission__is_flagged=False,
        submission__status__in=all_valid_submission_status,
    ).order_by("-created_at")

    if only_public_entries:
        if challenge_phase_split.visibility == ChallengePhaseSplit.PUBLIC:
            leaderboard_data = leaderboard_data.filter(
                submission__is_public=True
            )

    if challenge_phase_split.show_execution_time:
        time_diff_expression = ExpressionWrapper(
            F("submission__completed_at") - F("submission__started_at"),
            output_field=fields.DurationField(),
        )
        leaderboard_data = leaderboard_data.annotate(
            filtering_score=RawSQL(
                "result->>%s", (default_order_by,), output_field=TextField()
            ),
            filtering_error=RawSQL(
                "error->>%s",
                ("error_{0}".format(default_order_by),),
                output_field=TextField(),
            ),
            submission__execution_time=time_diff_expression,
        ).values(
            "id",
            "submission__participant_team",
            "submission__participant_team__team_name",
            "submission__participant_team__team_url",
            "submission__is_baseline",
            "submission__is_public",
            "challenge_phase_split",
            "result",
            "error",
            "filtering_score",
            "filtering_error",
            "leaderboard__schema",
            "submission__submitted_at",
            "submission__method_name",
            "submission__id",
            "submission__submission_metadata",
            "submission__execution_time",
            "submission__is_verified_by_host",
        )
    else:
        leaderboard_data = leaderboard_data.annotate(
            filtering_score=RawSQL(
                "result->>%s", (default_order_by,), output_field=TextField()
            ),
            filtering_error=RawSQL(
                "error->>%s",
                ("error_{0}".format(default_order_by),),
                output_field=TextField(),
            ),
        ).values(
            "id",
            "submission__participant_team",
            "submission__participant_team__team_name",
            "submission__participant_team__team_url",
            "submission__is_baseline",
            "submission__is_public",
            "challenge_phase_split",
            "result",
            "error",
            "filtering_score",
            "filtering_error",
            "leaderboard__schema",
            "submission__submitted_at",
            "submission__method_name",
            "submission__id",
            "submission__submission_metadata",
            "submission__is_verified_by_host",
        )

    all_banned_participant_team = set()
    all_banned_email_ids_set = (
        set(all_banned_email_ids) if all_banned_email_ids else set()
    )

    # Apply query limit to prevent slow queries on popular challenges
    max_limit = getattr(settings, "MAX_LEADERBOARD_QUERY_LIMIT", 10000)
    leaderboard_data = leaderboard_data[:max_limit]

    # Convert to list to allow multiple iterations
    leaderboard_data = list(leaderboard_data)

    # Prefetch all participant teams and their participants' emails in bulk
    # (fixes N+1 query)
    unique_team_ids = set(
        item["submission__participant_team"] for item in leaderboard_data
    )
    participant_teams = ParticipantTeam.objects.filter(
        id__in=unique_team_ids
    ).prefetch_related("participants__user")
    # Build lookup: team_id -> list of participant emails
    team_emails_lookup = {
        team.id: [p.user.email for p in team.participants.all()]
        for team in participant_teams
    }

    for leaderboard_item in leaderboard_data:
        participant_team_id = leaderboard_item["submission__participant_team"]
        all_participants_email_ids = team_emails_lookup.get(
            participant_team_id, []
        )
        for participant_email in all_participants_email_ids:
            if participant_email in all_banned_email_ids_set:
                all_banned_participant_team.add(participant_team_id)
                break
        # A missing score, or one that is not a number, counts as 0.
        for key in ("filtering_score", "filtering_error"):
            number = leaderboard_number(leaderboard_item.get(key))
            leaderboard_item[key] = 0 if number is None else number
    if challenge_phase_split.show_leaderboard_by_latest_submission:
        sorted_leaderboard_data = leaderboard_data
    else:
        sorted_leaderboard_data = sorted(
            leaderboard_data,
            key=lambda k: (
                float(k["filtering_score"]),
                float(-k["filtering_error"]),
            ),
            reverse=True if is_leaderboard_order_descending else False,
        )
    distinct_sorted_leaderboard_data = []
    team_list = set()
    for data in sorted_leaderboard_data:
        if (
            data["submission__participant_team__team_name"] in team_list
            or data["submission__participant_team"]
            in all_banned_participant_team
        ):
            continue
        elif data["submission__is_baseline"] is True:
            distinct_sorted_leaderboard_data.append(data)
        else:
            distinct_sorted_leaderboard_data.append(data)
            team_list.add(data["submission__participant_team__team_name"])

    leaderboard_labels = challenge_phase_split.leaderboard.schema["labels"]
    show_scores = challenge_phase_split.show_scores_on_leaderboard
    for item in distinct_sorted_leaderboard_data:
        # A host's script can write any JSON as an entry's scores and errors,
        # not only an object of a value per label.
        scores = item["result"] if isinstance(item["result"], dict) else {}
        # "#" marks a label without a score, as for a partially evaluated
        # submission.
        item["result"] = [
            scores.get(label, "#") for label in leaderboard_labels
        ]

        if isinstance(item["error"], dict):
            # A label without an error is shown without one.
            item["error"] = [
                item["error"].get("error_{0}".format(label))
                for label in leaderboard_labels
            ]
        else:
            item["error"] = None

        if not show_scores:
            item["result"] = []
            item["error"] = None
            item.pop("filtering_score", None)
            item.pop("filtering_error", None)
    return distinct_sorted_leaderboard_data, status.HTTP_200_OK


def get_leaderboard_data_model(submission_pk, challenge_phase_split_pk):
    """
    Function to calculate and return the sorted leaderboard data

    Arguments:
        submission_pk {[int]} -- Submission object primary key
        challenge_phase_split_pk {[int]} -- ChallengePhase object primary key

    Returns:
        [Class Object] -- LeaderboardData model object
    """
    leaderboard_data = LeaderboardData.objects.get(
        submission=submission_pk,
        challenge_phase_split__pk=challenge_phase_split_pk,
        is_disabled=False,
    )
    return leaderboard_data


def reorder_submissions_comparator(submission_1, submission_2):
    """
    Comparator for reordering my submissions page

    Arguments:
         submission_1 {[Class Object]} -- Submission object
         submission_2 {[Class Object]} -- Submission object

    Returns:
        [int] -- comparison result
    """
    submissions_in_progress_status = [
        Submission.SUBMITTED,
        Submission.SUBMITTING,
        Submission.RESUMING,
        Submission.QUEUED,
        Submission.RUNNING,
    ]
    if (
        submission_1.status in submissions_in_progress_status
        and submission_2.status in submissions_in_progress_status
    ):
        return submission_1.submitted_at > submission_2.submitted_at
    return submission_1.submitted_at < submission_2.submitted_at


def reorder_submissions_comparator_to_key(comparator):
    """
    Convert a cmp= function into a key= function for lambda

    Arguments:
         comparator {[function]} -- comparator function

    Returns:
        [class] -- key class object for lamdbda
    """

    class ComparatorToLambdaKey:
        def __init__(self, obj, *args):
            self.obj = obj

        # Compares if first object is less than second object
        def __lt__(self, other):
            return comparator(self.obj, other.obj) == 0

        # Compares if first object is greater than second object
        def __gt__(self, other):
            return comparator(self.obj, other.obj) > 0

        # Compares if first object is equal than second object
        def __eq__(self, other):
            return comparator(self.obj, other.obj) == 0

        # Compares if first object is less than equal to second object
        def __le__(self, other):
            return comparator(self.obj, other.obj) == 0

        # Compares if first object is greater than equal to second object
        def __ge__(self, other):
            return comparator(self.obj, other.obj) >= 0

        # Compares if first object is not equal to second object
        def __ne__(self, other):
            return comparator(self.obj, other.obj) != 0

    return ComparatorToLambdaKey
