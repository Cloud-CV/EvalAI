"""Create a private challenge using the same models and ZIP validator as EvalAI."""

import tempfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import yaml
from base.utils import get_queue_name, get_slug
from base.zip_utils import safe_extract_zip_file
from challenges.challenge_config_utils import validate_challenge_config_util
from challenges.models import (
    Challenge,
    ChallengeConfiguration,
    ChallengeEvaluationCluster,
)
from challenges.serializers import (
    ChallengePhaseCreateSerializer,
    DatasetSplitSerializer,
    LeaderboardSerializer,
    ZipChallengePhaseSplitSerializer,
    ZipChallengeSerializer,
)
from challenges.utils import (
    add_prizes_to_challenge,
    add_sponsors_to_challenge,
    add_tags_to_challenge,
)
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.shortcuts import get_object_or_404
from hosts.models import ChallengeHostTeam
from participants.models import Participant, ParticipantTeam
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from .access import host_memberships, member_api
from .assets import checked_image, checked_zip
from .content import normalize
from .control import local, record, strict_keys
from .models import LocalEvaluation
from .preferences import CHALLENGE_FIELDS, PHASE_FIELDS, SPLIT_FIELDS


class Draft(serializers.Serializer):
    title = serializers.CharField(max_length=100)
    local_evaluator = serializers.ChoiceField(
        choices=["binary", "lines"], default="binary"
    )
    domain = serializers.ChoiceField(choices=Challenge.DOMAIN_OPTIONS)
    short_description = serializers.CharField(
        max_length=500, allow_blank=True, required=False
    )
    start_date = serializers.DateTimeField()
    end_date = serializers.DateTimeField()

    def validate(self, attrs):
        if attrs["end_date"] <= attrs["start_date"]:
            raise ValidationError(
                "Choose a closing date after the opening date."
            )
        return attrs


def starter(data):
    strict_keys(data, Draft().fields)
    form = Draft(data=data)
    form.is_valid(raise_exception=True)
    challenge = dict(form.validated_data)
    selection = challenge.pop("local_evaluator")
    short = (
        challenge.get("short_description")
        or "Describe the task and data before opening registration."
    )
    challenge.update(
        description=short,
        evaluation_details="Higher scores rank first.",
        terms_and_conditions="Set your challenge rules before opening registration.",
        submission_guidelines="Upload predictions for the selected phase.",
        is_registration_open=False,
        leaderboard=[
            {
                "id": 1,
                "schema": {"labels": ["score"], "default_order_by": "score"},
            }
        ],
        dataset_splits=[
            {"id": 1, "name": "Validation", "codename": "validation"},
            {"id": 2, "name": "Test", "codename": "test"},
        ],
        challenge_phases=[],
        challenge_phase_splits=[],
    )
    for number, name in enumerate(("Development", "Final"), 1):
        challenge["challenge_phases"].append(
            {
                "id": number,
                "name": name,
                "description": name + " phase",
                "codename": name.lower(),
                "start_date": challenge["start_date"],
                "end_date": challenge["end_date"],
                "leaderboard_public": number == 1,
                "is_submission_public": False,
                "is_public": True,
                "max_submissions_per_day": 10,
                "max_submissions_per_month": 150,
                "max_submissions": 500,
                "max_concurrent_submissions_allowed": 2,
            }
        )
        challenge["challenge_phase_splits"].append(
            {
                "challenge_phase_id": number,
                "leaderboard_id": 1,
                "dataset_split_id": number,
                "visibility": 3 if number == 1 else 1,
            }
        )
    files = {}
    if selection == "lines":
        if not local():
            raise ValidationError(
                "This example is only available on the local worker."
            )
        labels = (
            Path(settings.BASE_DIR) / "examples/example1/test_annotation.txt"
        ).read_bytes()
        files["challenge_test_annotation_files"] = [
            SimpleUploadedFile("annotations.txt", labels)
            for _ in challenge["challenge_phases"]
        ]
        challenge.update(
            evaluation_details="EvalAI counts distinct lines that also appear in the phase annotations. Each line counts once. Line endings matter.",
            submission_guidelines="Upload UTF-8 text up to 64 KB, one item per line. End each line with a newline.",
        )
        for phase in challenge["challenge_phases"]:
            phase["allowed_submission_file_types"] = ".txt"
    return challenge, files, selection


def package(upload, request, team):
    names = checked_zip(upload)
    config = [
        name
        for name in names
        if PurePosixPath(name).name
        in ("challenge_config.yaml", "challenge_config.yml")
    ]
    legacy = [
        name
        for name in names
        if PurePosixPath(name).name
        in ("zip_challenge.yaml", "zip_challenge.yml")
    ]
    if not config and len(legacy) == 1:
        # The pre-GitHub examples use zip_challenge.yaml. Present the file under
        # the current validator's name in a temporary copy only.
        from io import BytesIO

        target = BytesIO()
        with ZipFile(upload) as source, ZipFile(target, "w") as out:
            for name in names:
                path = PurePosixPath(name)
                out.writestr(
                    str(path.with_name("challenge_config.yaml"))
                    if name == legacy[0]
                    else name,
                    source.read(name),
                )
        target.seek(0)
        return package_stream(target, request, team)
    return package_stream(upload, request, team)


def package_stream(upload, request, team):
    try:
        with ZipFile(upload) as archive, tempfile.TemporaryDirectory() as base:
            for name in archive.namelist():
                if PurePosixPath(name).name in (
                    "challenge_config.yaml",
                    "challenge_config.yml",
                ):
                    if archive.getinfo(name).file_size > 2_000_000:
                        raise ValidationError(
                            "Use a smaller challenge configuration."
                        )
                    if any(
                        isinstance(event, yaml.events.AliasEvent)
                        for event in yaml.parse(
                            archive.read(name), Loader=yaml.SafeLoader
                        )
                    ):
                        raise ValidationError(
                            "Use explicit fields in place of YAML aliases."
                        )
            safe_extract_zip_file(archive, base + "/config")
            context = SimpleNamespace(
                user=request.user,
                method="POST",
                data={"GITHUB_REPOSITORY": ""},
            )
            errors, spec, files = validate_challenge_config_util(
                context, team, base, "config", archive, None
            )
            if errors:
                raise ValidationError({"configuration": errors[:20]})
            if files.get("challenge_image_file"):
                checked_image(files["challenge_image_file"])
            if files.get("challenge_evaluation_script_file"):
                checked_zip(files["challenge_evaluation_script_file"])
            return spec, files
    except (
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        IndexError,
        RecursionError,
        yaml.YAMLError,
        OSError,
    ) as exc:
        raise ValidationError(
            "Check the YAML structure, phase IDs and file paths in the ZIP."
        ) from exc


def create_row(serializer, **extra):
    serializer.is_valid(raise_exception=True)
    return serializer.save(**extra)


def provision(request, team, spec, files):
    fields = {key: spec[key] for key in CHALLENGE_FIELDS if key in spec}
    normalize(fields)
    context = {
        "request": request,
        "challenge_host_team": team,
        "image": files.get("challenge_image_file"),
        "evaluation_script": files.get("challenge_evaluation_script_file"),
    }
    challenge = create_row(
        ZipChallengeSerializer(data=fields, context=context),
        published=False,
        approved_by_admin=False,
    )
    challenge.queue = get_queue_name(
        challenge.title, challenge.pk, use_fifo=challenge.use_fifo_sqs
    )
    challenge.domain = spec.get("domain")
    challenge.manual_participant_approval = spec.get(
        "manual_participant_approval", False
    )
    add_tags_to_challenge(spec, challenge)
    challenge.save()
    for apply in [add_prizes_to_challenge, add_sponsors_to_challenge]:
        error = apply(spec, challenge)
        if error:
            raise ValidationError(error)
    boards = {
        row["id"]: create_row(
            LeaderboardSerializer(data=row, context={"config_id": row["id"]})
        )
        for row in spec["leaderboard"]
    }
    splits = {
        row["id"]: create_row(
            DatasetSplitSerializer(data=row, context={"config_id": row["id"]})
        )
        for row in spec["dataset_splits"]
    }
    phases = {}
    annotations = files.get("challenge_test_annotation_files", [])
    for index, row in enumerate(spec["challenge_phases"]):
        data = {key: row[key] for key in PHASE_FIELDS if key in row}
        normalize(data)
        data["slug"] = (
            get_slug(row["codename"])[:150]
            + "-"
            + str(challenge.pk)
            + "-"
            + str(row["id"])
        )
        phases[row["id"]] = create_row(
            ChallengePhaseCreateSerializer(
                data=data,
                context={
                    "challenge": challenge,
                    "config_id": row["id"],
                    "test_annotation": annotations[index]
                    if index < len(annotations)
                    else None,
                },
            )
        )
    for row in spec["challenge_phase_splits"]:
        data = {key: row[key] for key in SPLIT_FIELDS if key in row}
        data.update(
            challenge_phase=phases[row["challenge_phase_id"]].pk,
            leaderboard=boards[row["leaderboard_id"]].pk,
            dataset_split=splits[row["dataset_split_id"]].pk,
        )
        create_row(
            ZipChallengePhaseSplitSerializer(data=data),
            is_multi_metric_leaderboard=row.get(
                "is_multi_metric_leaderboard", True
            ),
        )
    if not challenge.is_docker_based:
        participants = ParticipantTeam.objects.create(
            team_name=f"Host_{challenge.pk}_{uuid4().hex[:6]}",
            created_by=team.created_by,
        )
        Participant.objects.bulk_create(
            [
                Participant(
                    team=participants, user_id=uid, status=Participant.ACCEPTED
                )
                for uid in eligible(team)
                .values_list("user_id", flat=True)
                .distinct()
            ]
        )
        challenge.participant_teams.add(participants)
        if challenge.manual_participant_approval:
            challenge.approved_participant_teams.add(participants)
    else:
        ChallengeEvaluationCluster.objects.create(
            challenge=challenge, name=f"challenge-{challenge.pk}-cluster"
        )
    record(challenge, request.user, "Created private challenge")
    return challenge


def eligible(team):
    return host_memberships(team.pk)


@member_api("POST")
def create(request, tid):
    team = get_object_or_404(ChallengeHostTeam, pk=tid)
    if not eligible(team).filter(user=request.user).exists():
        raise PermissionDenied("Choose one of your host teams.")
    upload = request.FILES.get("zip_configuration")
    if upload:
        spec, files = package(upload, request, team)
        if request.data.get("mode") == "validate":
            return Response(
                {
                    "title": spec["title"],
                    "phases": len(spec["challenge_phases"]),
                    "splits": len(spec["challenge_phase_splits"]),
                }
            )
        if request.data.get("mode") != "create":
            raise ValidationError(
                "Choose whether to validate or import the challenge."
            )
    else:
        spec, files, selection = starter(request.data)
    with transaction.atomic():
        challenge = provision(request, team, spec, files)
        if not upload and selection == "lines":
            LocalEvaluation.objects.create(challenge=challenge, kind=selection)
        if upload:
            upload.seek(0)
            ChallengeConfiguration.objects.create(
                challenge=challenge,
                user=request.user,
                zip_configuration=upload,
                is_created=True,
            )
    return Response({"id": challenge.pk, "title": challenge.title}, status=201)
