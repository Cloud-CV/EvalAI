"""Four internal aliases for the bundled EvalAI CLI. No new public port."""

from accounts.views import get_auth_token
from challenges.models import ChallengePhase
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.urls import path
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from .access import member_api, require_team, visible_challenge
from .client_version import accepts_local_client
from .scorers import MAX_BYTES
from .session import SignIn
from .upload import Upload


def authorized_phase(user, cid, pid, *, lock=False):
    challenge, privileged = visible_challenge(user, cid, lock=lock)
    team = require_team(user, challenge)
    phases = ChallengePhase.objects.filter(challenge=challenge)
    if not privileged:
        phases = phases.filter(is_public=True)
    phase = get_object_or_404(phases, pk=pid)
    if not privileged and (
        (phase.allowed_email_ids and user.email not in phase.allowed_email_ids)
        or (
            challenge.manual_participant_approval
            and not challenge.approved_participant_teams.filter(
                pk=team
            ).exists()
        )
    ):
        raise PermissionDenied("This phase needs organizer approval.")
    if not accepts_local_client(challenge):
        raise ValidationError(
            "The local client does not meet the configured CLI version."
        )
    if challenge.is_docker_based or challenge.is_static_dataset_code_upload:
        raise ValidationError(
            "Use an environment configured for code submissions."
        )
    if not phase.leaderboard_public and phase.is_submission_public:
        raise ValidationError("This phase does not support private entries.")
    return phase


def printable(value):
    if not isinstance(value, str) or not value.isprintable():
        raise ValidationError("Complete this form in the browser.")
    return value


@extend_schema(exclude=True)
@member_api("GET")
def prompts(request, cid, pid):
    phase = authorized_phase(request.user, cid, pid)
    # Only return the fields used by Click. Never send annotations, the email
    # allowlist or raw terminal control characters to a command prompt.
    fields = [
        {
            "type": printable(field.get("type")),
            "name": printable(field.get("name")),
            "required": bool(field.get("required")),
            "description": printable(
                " ".join((field.get("description") or "").splitlines())
            ),
            "options": [
                printable(choice) for choice in field.get("options") or []
            ],
        }
        for field in phase.submission_meta_attributes or []
    ]
    return Response({"submission_meta_attributes": fields})


class PrivateSubmission(Upload):
    schema = None

    @transaction.atomic
    def post(self, request, cid, pid):
        authorized_phase(request.user, cid, pid, lock=True)
        if request.data.get("is_public") != "false":
            raise ValidationError(
                "Submit privately, then review visibility in My submissions."
            )
        file = request.FILES.get("input_file")
        if not file or file.size > MAX_BYTES:
            raise ValidationError("Choose a sample file up to 64 KiB.")
        return super().post(request, cid, pid)

    def finalize_response(self, request, response, *args, **kwargs):
        # The published CLI expects exactly an id on success or the 'error'
        # key for validation errors. Keep user-controlled strings out of output.
        if response.status_code == 201:
            response.data = {"id": response.data["id"]}
        else:
            response.data = {
                "error": {
                    400: "Check your file, the required submission details and phase settings.",
                    403: "Check your registration and team approval.",
                    406: "Check the phase dates, limits and paused status.",
                }.get(
                    response.status_code,
                    "Submission failed. Check the submission page.",
                )
            }
        return super().finalize_response(request, response, *args, **kwargs)


urlpatterns = [
    path("auth/login", SignIn.as_view(schema=None)),
    path(
        "accounts/user/get_auth_token", get_auth_token.cls.as_view(schema=None)
    ),
    path("challenges/challenge/<int:cid>/challenge_phase/<int:pid>", prompts),
    path(
        "jobs/challenge/<int:cid>/challenge_phase/<int:pid>/submission/",
        PrivateSubmission.as_view(),
    ),
]
