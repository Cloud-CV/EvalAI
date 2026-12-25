"""Authorize submission files before asking storage for a download URL."""

import re
from urllib.parse import urlencode

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.signing import Signer
from django.urls import reverse
from django.utils.functional import cached_property
from hosts.utils import get_challenge_host_teams_for_user
from participants.models import Participant

from evalai.worker_logs import MAX_LOG_BYTES, WorkerLogRedactor

from .models import Submission
from .s3_retention import (
    SUBMISSION_ARTIFACT_FIELDS,
    get_submission_artifact_s3_key,
)

LOG_FIELDS = ("stdout_file", "stderr_file", "environment_log_file")


def supports_private_files(request):
    """Protocol negotiation only. Callers must independently check membership."""
    return request.headers.get("X-EvalAI-Worker-Files") == "1"


def requests_code_upload_metadata(request, challenge):
    """A code-upload worker needs dispatch state without any file access."""
    return (
        challenge.is_docker_based
        and request.headers.get("X-EvalAI-Worker") == "code-upload"
    )


def multipart_signer(submission):
    """Only complete uploads started under the private submission policy."""
    return Signer(
        salt=f"jobs.multipart.private.v1:{submission.pk}:{submission.input_file.name}"
    )


class ArtifactDownloads:
    """Memberships are cached only for the lifetime of one request."""

    def __init__(self, user):
        self.user = user

    @cached_property
    def active(self):
        return bool(
            self.user and self.user.is_authenticated and self.user.is_active
        )

    @cached_property
    def host_teams(self):
        return set(get_challenge_host_teams_for_user(self.user))

    @cached_property
    def participant_teams(self):
        return set(
            Participant.objects.filter(
                user=self.user,
                status__in=(Participant.SELF, Participant.ACCEPTED),
            ).values_list("team_id", flat=True)
        )

    def is_host(self, submission):
        return (
            self.active
            and submission.challenge_phase.challenge.creator_id
            in self.host_teams
        )

    def allowed(self, submission, field):
        if not self.active or field not in SUBMISSION_ARTIFACT_FIELDS:
            return False
        if self.is_host(submission):
            return True
        if field in ("environment_log_file", "submission_metadata_file"):
            return False
        if (
            field in ("stdout_file", "stderr_file")
            and submission.challenge_phase.disable_logs
        ):
            return False
        return (
            submission.created_by_id == self.user.pk
            or submission.participant_team_id in self.participant_teams
        )

    def url(self, request, submission, field):
        if not self.allowed(submission, field) or not getattr(
            submission, field
        ):
            return None
        if field in LOG_FIELDS:
            # The API checks the caller's credentials on every log read. No
            # bearer token goes into a browser URL or a proxy request line.
            path = reverse("jobs:get_signed_url_for_submission_related_file")
            query = urlencode(
                {"submission": submission.pk, "field": field, "download": 1}
            )
            return request.build_absolute_uri(f"{path}?{query}")
        return request.build_absolute_uri(getattr(submission, field).url)

    def export_link(self, submission, field):
        """Keep exports usable after expiry without putting grants in CSVs."""
        if not self.allowed(submission, field) or not getattr(
            submission, field
        ):
            return ""
        # The container hostname is not a browser-facing address.
        origin = settings.FRONTEND_ORIGIN or (
            "http://localhost:8888"
            if settings.DEBUG or settings.TEST
            else f"https://{settings.ALLOWED_HOSTS[0]}"
        )
        origin = origin.rstrip("/")
        query = urlencode({"submission": submission.pk, "field": field})
        return f"{origin}/web/submission-files?{query}"


def resolve_artifact(params):
    """Look up a stored field. Caller-supplied keys are never signed."""
    pk = params.get("submission")
    field = params.get("field")
    legacy = pk is None and field is None
    if legacy:
        bucket = params.get("bucket")
        key = params.get("key", "")
        if not bucket or bucket != settings.AWS_STORAGE_BUCKET_NAME:
            return None, None
        match = re.search(r"(?:^|/)submission_([0-9]{1,10})/", key)
        if not match:
            return None, None
        pk = match.group(1)
    elif field not in SUBMISSION_ARTIFACT_FIELDS or not re.fullmatch(
        r"[0-9]{1,10}", pk or ""
    ):
        return None, None
    submission = (
        Submission.objects.select_related("challenge_phase__challenge")
        .filter(pk=pk)
        .first()
    )
    if submission and legacy:
        matches = [
            name
            for name in SUBMISSION_ARTIFACT_FIELDS
            if getattr(submission, name)
            and get_submission_artifact_s3_key(getattr(submission, name).name)
            == key
        ]
        if len(matches) != 1:
            return None, None
        field = matches[0]
    return submission, field


def stored_file_missing(file):
    """Return True only when storage confirms that the file is gone.

    exists() also returns False when S3 is busy, or when the file cannot be
    read. A file must not be reported as deleted for those reasons.
    """
    bucket = getattr(file.storage, "bucket_name", None)
    try:
        if bucket:
            file.storage.connection.meta.client.head_object(
                Bucket=bucket, Key=get_submission_artifact_s3_key(file.name)
            )
        else:
            file.storage.size(file.name)
    except FileNotFoundError:
        return True
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        return code in {"404", "NotFound", "NoSuchKey"}
    except (BotoCoreError, OSError):
        # The check itself failed, so nothing is known about the file.
        return False
    return False


def filtered_log(submission, field):
    """Read bounded diagnostic text only after download authorization."""
    file = getattr(submission, field)
    try:
        if file.size > MAX_LOG_BYTES:
            return None
        with file.open("rb") as stream:
            raw = stream.read(MAX_LOG_BYTES + 1)
        if len(raw) > MAX_LOG_BYTES or b"\x00" in raw:
            return None
        challenge = submission.challenge_phase.challenge
        redact = WorkerLogRedactor(
            (challenge.aws_access_key_id, challenge.aws_secret_access_key)
        )
        return redact.diagnostic(raw.decode("utf-8"))
    except Exception:
        # Storage errors can include signed requests. Never fall back to raw data.
        return None
