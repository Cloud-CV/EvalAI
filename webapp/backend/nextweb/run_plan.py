"""Freeze the exact selection and evaluation settings behind a host preview."""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass

from challenges.models import ChallengePhase, ChallengePhaseSplit
from django.shortcuts import get_object_or_404
from jobs.models import Submission
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from .access import Conflict
from .control import local
from .finals import candidates
from .scorers import InvalidPredictions, for_phase, supports


class RunRequest(serializers.Serializer):
    mode = serializers.ChoiceField(choices=["preview", "queue"])
    kind = serializers.ChoiceField(
        choices=["finished", "failed", "final", "rehearsal"]
    )
    phase = serializers.IntegerField(min_value=1, max_value=2147483647)
    revision = serializers.CharField(max_length=64, required=False)
    target = serializers.IntegerField(
        required=False, min_value=1, max_value=2147483647
    )
    limit = serializers.IntegerField(
        required=False, min_value=1, max_value=100, default=1
    )

    predictions = serializers.CharField(
        required=False, max_length=65536, trim_whitespace=False
    )
    expected = serializers.DecimalField(
        required=False,
        max_digits=13,
        decimal_places=8,
        min_value=0,
        max_value=65536,
    )
    tolerance = serializers.DecimalField(
        required=False,
        max_digits=13,
        decimal_places=8,
        min_value=0,
        max_value=65536,
    )

    def validate(self, data):
        if data["kind"] == "rehearsal":
            if not {"predictions", "expected", "tolerance"} <= set(data):
                raise serializers.ValidationError(
                    "Add the reference predictions, expected score and tolerance."
                )
            data.update(
                expected=float(data["expected"]),
                tolerance=float(data["tolerance"]),
            )
        else:
            for field in ["predictions", "expected", "tolerance"]:
                data.pop(field, None)
        if data["kind"] == "final" and (
            not data.get("target") or data["target"] == data["phase"]
        ):
            raise serializers.ValidationError(
                "Select a different final phase."
            )
        if data["kind"] != "final":
            data.pop("target", None)
            data.pop("limit", None)
        return data


def checksum(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode()
    ).hexdigest()


def settings_for(challenge, phase):
    if not local() or challenge.is_docker_based or challenge.remote_evaluation:
        raise PermissionDenied(
            "The local tools require the built-in file evaluator."
        )
    splits = (
        ChallengePhaseSplit.objects.filter(challenge_phase=phase)
        .select_related("leaderboard")
        .order_by("pk")
    )
    metrics = [
        {
            "id": s.pk,
            "schema": s.leaderboard.schema,
            "visibility": s.visibility,
            "descending": s.is_leaderboard_order_descending,
        }
        for s in splits
    ]
    try:
        evaluator = for_phase(phase)
    except InvalidPredictions as exc:
        raise Conflict(str(exc)) from exc
    if not metrics or any(
        not supports(m["schema"], evaluator.kind) for m in metrics
    ):
        raise Conflict(
            "The matching lines evaluator requires a single score metric."
            if evaluator.kind == "lines"
            else "Use the score metric, optionally followed by error rate, on each split."
        )
    return {
        "challenge": challenge.title,
        "id": challenge.pk,
        "phase": phase.name,
        "phase_id": phase.pk,
        "start": phase.start_date.isoformat(),
        "end": phase.end_date.isoformat(),
        "splits": metrics,
        "public": phase.is_public,
        "public_submissions": phase.is_submission_public,
        "one_public": phase.is_restricted_to_select_one_submission,
        "public_leaderboard": phase.leaderboard_public,
        **evaluator.configuration(),
        "metric": "score",
        "sample_only": True,
        "allowed_extensions": phase.allowed_submission_file_types,
        "prediction_limit": phase.max_submissions,
        "daily_limit": phase.max_submissions_per_day,
        "monthly_limit": phase.max_submissions_per_month,
        "max_concurrent": phase.max_concurrent_submissions_allowed,
    }


@dataclass
class Plan:
    source: ChallengePhase
    target: ChallengePhase
    options: dict
    configuration: dict
    entries: list
    counts: dict
    skipped: dict
    revision: str

    def preview(self):
        return {
            "counts": self.counts,
            "skipped": self.skipped,
            "target_public": self.target.is_submission_public,
            "selected": 1
            if self.options["kind"] == "rehearsal"
            else len(self.entries),
            "teams": len({s.participant_team_id for s in self.entries}),
            "public": sum(s.is_public for s in self.entries),
            "revision": self.revision,
            "evaluator": self.configuration["evaluator"],
            "phase": self.source.name,
            "target": self.target.name,
            "entries": [
                {
                    "id": s.pk,
                    "team": s.participant_team.team_name,
                    "method": s.method_name,
                    "public": s.is_public,
                    "status": s.status,
                }
                for s in self.entries[:100]
            ],
        }


def plan(challenge, options, *, selection=None):
    source = get_object_or_404(
        ChallengePhase, challenge=challenge, pk=options["phase"]
    )
    kind = options["kind"]
    target = (
        get_object_or_404(
            ChallengePhase, challenge=challenge, pk=options["target"]
        )
        if kind == "final"
        else source
    )
    config = settings_for(challenge, target)
    if kind == "rehearsal":
        if (
            config["units"] == "percent"
            and max(options["expected"], options["tolerance"]) > 100
        ):
            raise serializers.ValidationError(
                "Use a score and tolerance from 0 to 100."
            )
        config["input_sha256"] = hashlib.sha256(
            options["predictions"].encode()
        ).hexdigest()
        return Plan(
            source,
            target,
            options,
            config,
            [],
            {},
            {},
            checksum([options, config]),
        )
    if challenge.is_submission_paused or (
        source.is_submission_paused and kind != "final"
    ):
        raise Conflict("Submissions are paused.")
    rows = Submission.objects.filter(
        challenge_phase=source, ignore_submission=False
    )
    if selection is not None:
        rows = rows.filter(pk__in=selection).select_for_update()
    entries = list(
        rows.select_related("participant_team", "created_by").order_by("pk")
    )
    counts = dict(Counter(s.status for s in entries))
    skipped = {}
    if kind == "final":
        selected, skipped = candidates(
            challenge, target, entries, options["limit"]
        )
    else:
        selected = [s for s in entries if s.status == kind]
    snapshot = [
        (
            s.pk,
            s.participant_team_id,
            s.modified_at,
            s.status,
            s.input_file.name,
            s.is_public,
            s.is_flagged,
        )
        for s in selected
    ]
    return Plan(
        source,
        target,
        options,
        config,
        selected,
        counts,
        skipped,
        checksum([snapshot, options, config]),
    )
