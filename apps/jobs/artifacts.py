"""Authorize submission files before asking storage for a download URL."""

import re
from urllib.parse import urlencode

from base.utils import get_url_from_hostname
from django.conf import settings
from django.contrib.auth.models import User
from django.core import signing
from django.http import HttpResponse
from django.urls import reverse
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.functional import cached_property
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from hosts.utils import get_challenge_host_teams_for_user
from participants.models import Participant

from evalai.worker_logs import MAX_LOG_BYTES, WorkerLogRedactor

from .models import Submission
from .s3_retention import (
    SUBMISSION_ARTIFACT_FIELDS,
    get_submission_artifact_s3_key,
)

LOG_FIELDS = ("stdout_file", "stderr_file", "environment_log_file")
LOG_SALT = "jobs.submission-log"
LOG_TTL = 300


def _file_binding(user, file):
    # Invalidate a link when a rerun replaces the file or the password changes.
    return salted_hmac(
        LOG_SALT, file.name, secret=user.get_session_auth_hash()
    ).hexdigest()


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
        file = getattr(submission, field)
        if field in LOG_FIELDS:
            # Browsers and CLI clients open these links without an auth header.
            # Never issue a direct storage grant to the original diagnostic.
            ticket = signing.dumps(
                [
                    self.user.pk,
                    submission.pk,
                    field,
                    _file_binding(self.user, file),
                ],
                salt=LOG_SALT,
            )
            path = reverse("jobs:download_submission_log")
            return request.build_absolute_uri(
                path + "?" + urlencode({"ticket": ticket})
            )
        return request.build_absolute_uri(file.url)

    def export_link(self, submission, field):
        """Keep exports usable after expiry without putting grants in CSVs."""
        if not self.allowed(submission, field) or not getattr(
            submission, field
        ):
            return ""
        origin = get_url_from_hostname(settings.HOSTNAME)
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


@never_cache
@require_GET
def download_submission_log(request):
    """Recheck a short-lived grant and filter even pre-upgrade diagnostics."""
    try:
        user_id, submission_id, field, binding = signing.loads(
            request.GET.get("ticket", ""), salt=LOG_SALT, max_age=LOG_TTL
        )
        user = (
            User.objects.filter(
                pk=user_id, is_active=True, emailaddress__verified=True
            )
            .distinct()
            .get()
        )
        submission = Submission.objects.select_related(
            "challenge_phase__challenge"
        ).get(pk=submission_id)
    except (signing.BadSignature, User.DoesNotExist, Submission.DoesNotExist):
        return HttpResponse(status=404)

    if field not in LOG_FIELDS or not ArtifactDownloads(user).allowed(
        submission, field
    ):
        return HttpResponse(status=404)
    file = getattr(submission, field)
    if not file or not constant_time_compare(
        _file_binding(user, file), binding
    ):
        return HttpResponse(status=404)

    try:
        if file.size > MAX_LOG_BYTES:
            return HttpResponse(status=404)
        with file.open("rb") as stream:
            raw = stream.read(MAX_LOG_BYTES + 1)
        if len(raw) > MAX_LOG_BYTES or b"\x00" in raw:
            return HttpResponse(status=404)
        challenge = submission.challenge_phase.challenge
        redact = WorkerLogRedactor(
            (challenge.aws_access_key_id, challenge.aws_secret_access_key)
        )
        text = redact.diagnostic(raw.decode("utf-8"))
    except Exception:
        # Storage errors can include signed requests. Never fall back to raw data.
        return HttpResponse(status=404)

    response = HttpResponse(text, content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="submission-{submission.pk}-{field}.txt"'
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    return response
