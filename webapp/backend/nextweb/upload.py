"""Add browser validation around the original DRF job views.

The generated APIView subclasses retain EvalAI authentication, throttling,
quota checks, participant approval, uploads, storage and message dispatch.

Never run these views inside a transaction. They queue a submission for a
worker, which drops the message if it cannot see the saved submission yet.
"""

import json

from challenges.models import ChallengePhase
from django.shortcuts import get_object_or_404
from jobs.models import Submission
from jobs.views import (
    challenge_submission,
    re_run_submission,
    resume_submission,
)
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser

from .access import Conflict, challenge_for, require_team
from .control import local, strict_keys
from .entries import METADATA, PENDING, accessible_entry, confirm_replacement
from .metadata import phase_answers, validate_links

FIELDS = METADATA | {"input_file", "status", "is_public"}


class Upload(challenge_submission.cls):
    parser_classes = [MultiPartParser]
    http_method_names = ["post"]

    def post(self, request, cid, pid):
        challenge = challenge_for(cid)
        team_id = require_team(request.user, challenge)
        phase = get_object_or_404(ChallengePhase, pk=pid, challenge=challenge)
        if challenge.is_docker_based:
            raise ValidationError("Submit this container with the EvalAI CLI.")
        data = request.data
        if set(data) - FIELDS or data.get("status") != "submitting":
            raise ValidationError("Unexpected upload fields.")
        if any(
            len(data.getlist(key)) != 1 for key in data
        ) or not request.FILES.get("input_file"):
            raise ValidationError("Choose a single predictions file.")
        upload = request.FILES["input_file"]
        if upload.size > 400 * 1024 * 1024:
            raise ValidationError("Files above 400 MB require the CLI.")
        extensions = tuple(
            x.strip().lower()
            for x in phase.allowed_submission_file_types.split(",")
            if x.strip()
        )
        if not upload.size or (
            extensions and not upload.name.lower().endswith(extensions)
        ):
            raise ValidationError(
                "Choose a nonempty file in a supported format."
            )
        if data.get("is_public") not in [None, "true", "false"]:
            raise ValidationError("Invalid submission visibility.")
        public = (
            data.get("is_public", str(phase.is_submission_public).lower())
            == "true"
        )
        if not phase.leaderboard_public:
            public = phase.is_submission_public
        if public and phase.is_restricted_to_select_one_submission:
            confirm_replacement(
                team_id, phase, request.query_params.get("replace")
            )
        validate_links(data)
        answers = phase_answers(phase, data.get("submission_metadata"))
        if answers:
            data["submission_metadata"] = json.dumps(answers)
        elif "submission_metadata" in data:
            del data["submission_metadata"]
        data["is_public"] = json.dumps(public)
        return super().post(request, challenge_id=cid, challenge_phase_id=pid)


LINK_FIELDS = METADATA - {"submission_metadata"}


class UploadLink(challenge_submission.cls):
    """Have EvalAI download a direct HTTP or HTTPS link after the request.

    The original view checks the address again on every connection, so a link
    cannot reach EvalAI's own network.
    """

    parser_classes = [JSONParser]
    http_method_names = ["post"]

    def post(self, request, cid, pid):
        challenge = challenge_for(cid)
        require_team(request.user, challenge)
        phase = get_object_or_404(ChallengePhase, pk=pid, challenge=challenge)
        if challenge.is_docker_based:
            raise ValidationError("Submit this container with the EvalAI CLI.")
        data = request.data
        strict_keys(data, LINK_FIELDS | {"file_url"})
        if not all(isinstance(value, str) for value in data.values()):
            raise ValidationError("Use text in every field.")
        validate_links(data)
        # The download task has no place for these answers.
        if any(
            field.get("required")
            for field in phase.submission_meta_attributes or []
        ):
            raise ValidationError(
                "This phase asks for more details. Download the file and upload it here instead."
            )
        if local():
            raise Conflict(
                "This local copy cannot download from the internet. Use a GitHub raw or Google Cloud Storage link, or upload the file."
            )
        # The task reads every one of these fields.
        for name in LINK_FIELDS:
            data.setdefault(name, "")
        return super().post(request, challenge_id=cid, challenge_phase_id=pid)


class Restart:
    http_method_names = ["post"]

    def post(self, request, cid, sid):
        challenge = challenge_for(cid)
        entry, host, _ = accessible_entry(request.user, challenge, sid)
        if not host and not challenge.allow_participants_resubmissions:
            raise PermissionDenied()
        if entry.status in PENDING or entry.status == Submission.ARCHIVED:
            raise Conflict(
                "This job cannot be restarted in its current state."
            )
        if (
            challenge.is_submission_paused
            or entry.challenge_phase.is_submission_paused
        ):
            raise Conflict("Submissions are paused.")
        response = super().post(request, submission_pk=sid)
        if (
            response.status_code == 200
            and entry.is_public
            and entry.challenge_phase.is_restricted_to_select_one_submission
        ):
            # jobs.utils.handle_submission_rerun clones the public flag.
            # A resume retains its original row and remains visible.
            Submission.objects.filter(
                pk=sid, status=Submission.CANCELLED
            ).update(is_public=False)
        return response


class Rerun(Restart, re_run_submission.cls):
    pass


class Resume(Restart, resume_submission.cls):
    pass
