"""Use EvalAI’s ranking function. Only return display fields the viewer can see."""

from challenges.models import ChallengePhase, ChallengePhaseSplit
from challenges.serializers import (
    ChallengePhaseSerializer,
    ChallengePhaseSplitSerializer,
)
from django.shortcuts import get_object_or_404
from django.utils import timezone
from jobs.utils import calculate_distinct_sorted_leaderboard_data
from participants.models import ParticipantTeam
from participants.serializers import ParticipantTeamDetailSerializer
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .access import is_host, is_verified, registered_team, visible_challenge
from .teams import with_participants


def visible(user, cid):
    challenge, privileged = visible_challenge(user, cid)
    phases = ChallengePhase.objects.filter(challenge=challenge).order_by("id")
    splits = (
        ChallengePhaseSplit.objects.filter(
            challenge_phase__challenge=challenge
        )
        .select_related("challenge_phase", "leaderboard", "dataset_split")
        .order_by("id")
    )
    if not privileged:
        phases = phases.filter(is_public=True)
        splits = splits.filter(
            challenge_phase__is_public=True,
            visibility=ChallengePhaseSplit.PUBLIC,
        )
    return challenge, privileged, phases, splits


@api_view(["GET"])
@permission_classes([AllowAny])
def schedule(request, cid):
    challenge, privileged, phases, splits = visible(request.user, cid)
    # Only this registration belongs in a challenge response. The original
    # participant endpoint returns all teams and their challenge records.
    team_id = (
        registered_team(request.user, challenge)
        if is_verified(request.user)
        else None
    )
    team = (
        with_participants(ParticipantTeam.objects).filter(pk=team_id).first()
        if team_id
        else None
    )
    phases = list(phases)
    data = ChallengePhaseSerializer(phases, many=True).data
    email = getattr(request.user, "email", "")
    for phase, row in zip(phases, data, strict=True):
        # The serializer leaves the list out unless it knows the reader is a
        # host. Read the phase itself, and never return the addresses here.
        row.pop("allowed_email_ids", None)
        allowed = phase.allowed_email_ids
        row["eligible"] = privileged or not allowed or email in allowed
    return Response(
        {
            "phases": data,
            "splits": ChallengePhaseSplitSerializer(splits, many=True).data,
            "can_review": privileged,
            "is_challenge_host": privileged
            and is_host(request.user, challenge),
            "datetime_now": timezone.now(),
            "participant_team": ParticipantTeamDetailSerializer(team).data
            if team
            else None,
            "approved": bool(
                team
                and (
                    not challenge.manual_participant_approval
                    or challenge.approved_participant_teams.filter(
                        pk=team_id
                    ).exists()
                )
            ),
        }
    )


def display(item, position, challenge, split, team, privileged):
    own = item["submission__participant_team"] == team
    masked = challenge.anonymous_leaderboard and not (own or privileged)
    metadata = item.get("submission__submission_metadata")
    if masked or not isinstance(metadata, list):
        metadata = []
    else:
        metadata = [
            {
                k: field[k]
                for k in ("name", "type", "value", "values")
                if k in field
            }
            for field in metadata
            if isinstance(field, dict) and isinstance(field.get("name"), str)
        ]
    duration = item.get("submission__execution_time")
    return {
        "rank": position,
        "masked": masked,
        "own": own,
        "submission": item["submission__id"] if not masked else None,
        "team": "Anonymous"
        if masked
        else item.get("submission__participant_team__team_name"),
        "team_url": None
        if masked
        else item.get("submission__participant_team__team_url"),
        "method": None if masked else item.get("submission__method_name"),
        "metadata": metadata,
        "public": item["submission__is_public"],
        "baseline": item.get("submission__is_baseline", False),
        "verified": item.get("submission__is_verified_by_host", False),
        "submitted": item["submission__submitted_at"],
        "seconds": duration.total_seconds() if duration is not None else None,
        "scores": item["result"] if split.show_scores_on_leaderboard else [],
        "errors": (item["error"] or [])
        if split.show_scores_on_leaderboard
        else [],
    }


@api_view(["GET"])
@permission_classes([AllowAny])
def rankings(request, cid, sid):
    user = request.user
    challenge, privileged, _, splits = visible(user, cid)
    split = get_object_or_404(splits, pk=sid)
    include_private = request.query_params.get("include_private") == "1"
    if include_private and not privileged:
        raise PermissionDenied()
    schema = split.leaderboard.schema
    if not isinstance(schema, dict) or not isinstance(
        schema.get("labels"), list
    ):
        raise ValidationError("The leaderboard schema is incomplete.")
    default = schema.get("default_order_by")
    metric = request.query_params.get("metric", default)
    if metric not in schema["labels"] or (
        metric != default
        and not (
            split.show_scores_on_leaderboard
            and split.is_multi_metric_leaderboard
        )
    ):
        raise ValidationError("Select an available ranking metric.")
    rows, code = calculate_distinct_sorted_leaderboard_data(
        user,
        challenge,
        split,
        only_public_entries=not include_private,
        order_by=metric,
    )
    if code != 200:
        return Response(rows, status=code)
    # Match jobs.utils.calculate_distinct_sorted_leaderboard_data exactly.
    definition = (schema.get("metadata") or {}).get(metric)
    descending = (
        split.is_leaderboard_order_descending
        if definition is None
        else definition.get("sort_ascending") is False
    )
    team = registered_team(user, challenge) if user.is_authenticated else None
    return Response(
        {
            "precision": split.leaderboard_decimal_precision,
            "descending": descending,
            "can_review": privileged,
            "rows": [
                display(item, i, challenge, split, team, privileged)
                for i, item in enumerate(rows, 1)
            ],
        }
    )
