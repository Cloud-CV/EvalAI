"""Request scheduled worker cleanup through the EvalAI API.

The pending-count check can postpone a request. The application checks the
current deadline and remaining work again while holding the challenge lock.
Only the application can tear down the service.

Environment variables:
- AWS_REGION: The AWS region (e.g., "us-east-1")
- ENVIRONMENT: The deployment environment (e.g., "staging" or "production")
- EVALAI_API_SERVER: EvalAI API server URL (e.g. https://eval.ai), used to
  check pending submissions before deleting anything
- LAMBDA_AUTH_TOKEN: shared secret for internal Lambda-auth APIs
- EVENTBRIDGE_SCHEDULER_ROLE_ARN: role EventBridge Scheduler assumes to
  invoke this Lambda, needed to recreate the schedule on retry
- CHALLENGE_CLEANUP_LAMBDA_ARN: this Lambda's own ARN, needed to recreate
  the schedule on retry
- CLEANUP_RETRY_DELAY_MINUTES: minutes to wait before re-checking pending
  submissions (optional, defaults to 60)

Event payload (from EventBridge Scheduler):
{
    "challenge_pk": 123,
    "queue_name": "challenge-queue-name"
}
"""

import json
import logging
import os
from datetime import datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

AWS_REGION = os.environ.get("AWS_REGION")
ENVIRONMENT = os.environ.get("ENVIRONMENT")
EVALAI_API_SERVER = os.environ.get("EVALAI_API_SERVER")
LAMBDA_AUTH_TOKEN = os.environ.get("LAMBDA_AUTH_TOKEN")
EVENTBRIDGE_SCHEDULER_ROLE_ARN = os.environ.get(
    "EVENTBRIDGE_SCHEDULER_ROLE_ARN"
)
CHALLENGE_CLEANUP_LAMBDA_ARN = os.environ.get("CHALLENGE_CLEANUP_LAMBDA_ARN")
CLEANUP_RETRY_DELAY_MINUTES = int(
    os.environ.get("CLEANUP_RETRY_DELAY_MINUTES", "60")
)


def get_pending_submission_count(challenge_pk):
    """
    Return pending submission count for a challenge via the internal EvalAI
    API. Raises on failure so callers can fail safe (skip deletion).
    """
    if not EVALAI_API_SERVER or not LAMBDA_AUTH_TOKEN:
        raise RuntimeError(
            "EVALAI_API_SERVER or LAMBDA_AUTH_TOKEN not configured."
        )

    challenge_pk = int(challenge_pk)
    url = (
        f"{EVALAI_API_SERVER.rstrip('/')}/api/challenges/challenge/"
        f"{challenge_pk}/pending_submission_count/"
    )
    headers = {"Authorization": f"Bearer {LAMBDA_AUTH_TOKEN}"}
    request = Request(url=url, headers=headers, method="GET")
    with urlopen(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload["pending_submissions"]


def request_worker_cleanup(challenge_pk):
    """Use the versioned operation so an older API cannot mistake a request for deletion."""
    if not EVALAI_API_SERVER or not LAMBDA_AUTH_TOKEN:
        raise RuntimeError(
            "EVALAI_API_SERVER or LAMBDA_AUTH_TOKEN not configured."
        )

    challenge_pk = int(challenge_pk)
    url = (
        f"{EVALAI_API_SERVER.rstrip('/')}/api/challenges/v2/challenge/"
        f"{challenge_pk}/clear_worker_state/"
    )
    headers = {
        "Authorization": f"Bearer {LAMBDA_AUTH_TOKEN}",
        "Content-Type": "application/json",
    }
    request = Request(url=url, data=b"{}", headers=headers, method="POST")
    try:
        with urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(
            f"Cleanup request failed with HTTP {exc.code}"
        ) from None
    except URLError:
        raise RuntimeError("Cleanup request failed.") from None
    return payload


def reschedule_cleanup(challenge_pk, queue_name):
    """
    Create a new one-time EventBridge schedule to re-check this challenge
    for cleanup after CLEANUP_RETRY_DELAY_MINUTES. Mirrors
    schedule_challenge_cleanup in apps/challenges/aws_utils.py.

    Important: ActionAfterCompletion=DELETE only removes the *invoking*
    schedule after this Lambda invocation completes. During the run the
    original name still exists, so create_schedule with the same name
    raises ConflictException. Use a unique retry name so pending
    challenges keep getting re-checked instead of permanently losing
    their cleanup schedule after EventBridge exhausts retries.

    Returns True on success, False on failure (logged) so the caller can
    surface the failure instead of reporting a false success.
    """
    if not CHALLENGE_CLEANUP_LAMBDA_ARN or not EVENTBRIDGE_SCHEDULER_ROLE_ARN:
        logger.error(
            "CHALLENGE_CLEANUP_LAMBDA_ARN or EVENTBRIDGE_SCHEDULER_ROLE_ARN "
            "not set. Cannot reschedule cleanup for challenge %s.",
            challenge_pk,
        )
        return False

    retry_at = datetime.utcnow() + timedelta(
        minutes=CLEANUP_RETRY_DELAY_MINUTES
    )
    # Unique suffix avoids ConflictException with the still-active invoking
    # schedule. Keep within EventBridge Scheduler's 64-char name limit.
    schedule_name = (
        f"evalai-cleanup-challenge-{ENVIRONMENT}-{challenge_pk}"
        f"-r{int(retry_at.timestamp())}"
    )
    if len(schedule_name) > 64:
        # Fall back to a shorter unique name if env/pk are unusually long.
        schedule_name = (
            f"evalai-cln-{challenge_pk}-r{int(retry_at.timestamp())}"
        )
        schedule_name = schedule_name[:64]
    schedule_expression = "at({})".format(
        retry_at.strftime("%Y-%m-%dT%H:%M:%S")
    )

    try:
        scheduler_client = boto3.client("scheduler", region_name=AWS_REGION)
        scheduler_client.create_schedule(
            Name=schedule_name,
            ScheduleExpression=schedule_expression,
            ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": CHALLENGE_CLEANUP_LAMBDA_ARN,
                "RoleArn": EVENTBRIDGE_SCHEDULER_ROLE_ARN,
                "Input": json.dumps(
                    {"challenge_pk": challenge_pk, "queue_name": queue_name}
                ),
            },
            ActionAfterCompletion="DELETE",
        )
        logger.info(
            "Rescheduled cleanup for challenge %s at %s (schedule %s)",
            challenge_pk,
            retry_at,
            schedule_name,
        )
        return True
    except Exception:
        logger.warning(
            "Failed to reschedule cleanup for challenge %s.", challenge_pk
        )
        return False


def handler(event, context):
    """Acknowledge durable handoff or arrange another attempt."""
    challenge_pk = event.get("challenge_pk")
    queue_name = event.get("queue_name")
    if isinstance(challenge_pk, str) and challenge_pk.isdecimal():
        challenge_pk = int(challenge_pk)
    if type(challenge_pk) is not int or challenge_pk <= 0 or not queue_name:
        return {"statusCode": 400, "body": "Invalid cleanup request"}

    try:
        if get_pending_submission_count(challenge_pk) == 0:
            result = request_worker_cleanup(challenge_pk)
            if result.get("status") in {"queued", "skipped", "renewed"}:
                return {
                    "statusCode": 200,
                    "body": json.dumps({"status": result["status"]}),
                }
            raise ValueError("Unconfirmed cleanup request")
    except Exception:
        logger.warning(
            "Cleanup request deferred for challenge %s.", challenge_pk
        )

    if not reschedule_cleanup(challenge_pk, queue_name):
        raise RuntimeError(
            f"Could not reschedule cleanup for challenge {challenge_pk}."
        )
    return {
        "statusCode": 200,
        "body": json.dumps({"message": "Cleanup pending. Retry scheduled."}),
    }
