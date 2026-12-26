from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404
from jobs.models import Submission
from rest_framework.response import Response

from .access import (
    Conflict,
    challenge_for,
    member_api,
    require_host,
    require_team,
    strict_bool,
)
from .client_version import accepts_local_client
from .entries import public_entries
from .scorers import kind_for


def submissions(challenge):
    # Include ignored submissions and non-public phases, as in challenges.views.
    return Submission.objects.filter(
        challenge_phase__challenge_id=challenge.pk
    )


@member_api("GET", "DELETE")
@transaction.atomic
def participation(request, cid):
    challenge = challenge_for(cid, lock=request.method == "DELETE")
    team_id = require_team(request.user, challenge)
    rows = submissions(challenge).filter(participant_team_id=team_id)
    if request.method == "DELETE":
        if rows.exists():
            raise Conflict(
                "This team has submissions in the challenge and cannot deregister."
            )
        challenge.approved_participant_teams.remove(team_id)
        challenge.participant_teams.remove(team_id)
        return Response(status=204)
    local = getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False)
    return Response(
        {
            "count": rows.count(),
            "local_cli_available": local and accepts_local_client(challenge),
            "local_evaluator": kind_for(challenge) if local else None,
            "local_sample": local,
            "public": dict(
                public_entries(team_id)
                .filter(challenge_phase__challenge=challenge)
                .values_list("challenge_phase_id", "pk")
            ),
        }
    )


@member_api("GET")
def counts(request, cid):
    challenge = challenge_for(cid)
    require_host(request.user, challenge)
    rows = (
        submissions(challenge)
        .values("participant_team_id")
        .annotate(total=Count("pk"))
    )
    return Response({r["participant_team_id"]: r["total"] for r in rows})


@member_api("PUT")
@transaction.atomic
def approval(request, cid, tid):
    challenge = challenge_for(cid, lock=True)
    require_host(request.user, challenge)
    if not challenge.manual_participant_approval:
        raise Conflict("This challenge approves teams automatically.")
    team = get_object_or_404(challenge.participant_teams, pk=tid)
    desired = strict_bool(request.data, "approved")
    if desired:
        challenge.approved_participant_teams.add(team)
    else:
        if submissions(challenge).filter(participant_team=team).exists():
            raise Conflict(
                "This team already has submissions. Approval must stay in place."
            )
        challenge.approved_participant_teams.remove(team)
    return Response({"approved": desired})
