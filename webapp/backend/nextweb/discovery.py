"""Compact catalog counts, never the roster of another team."""

from challenges.models import Challenge, ChallengePhase, StarChallenge
from django.db.models import Count
from jobs.models import Submission
from participants.models import Participant
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response


@api_view(["GET"])
@permission_classes([AllowAny])
def index(request):
    visible = Challenge.objects.filter(
        published=True, approved_by_admin=True, is_disabled=False
    )
    teams = visible.values("pk").annotate(total=Count("participant_teams"))
    phases = ChallengePhase.objects.filter(
        challenge__in=visible, is_public=True
    )
    phase_counts = dict(
        phases.values("challenge_id")
        .annotate(n=Count("pk"))
        .values_list("challenge_id", "n")
    )
    entries = Submission.objects.filter(
        challenge_phase__in=phases, ignore_submission=False
    )
    counts = dict(
        entries.values("challenge_phase__challenge_id")
        .annotate(n=Count("pk"))
        .values_list("challenge_phase__challenge_id", "n")
    )
    joined = set()
    stars = set()
    if request.user.is_authenticated:
        members = Participant.objects.filter(
            user=request.user,
            status__in=[Participant.ACCEPTED, Participant.SELF],
        )
        joined = set(
            visible.filter(
                participant_teams__in=members.values("team_id")
            ).values_list("pk", flat=True)
        )
        stars = set(
            StarChallenge.objects.filter(
                user=request.user, is_starred=True
            ).values_list("challenge_id", flat=True)
        )
    return Response(
        {
            str(row["pk"]): {
                "team_count": row["total"],
                "phase_count": phase_counts.get(row["pk"], 0),
                "submission_count": counts.get(row["pk"], 0),
                "joined": row["pk"] in joined,
                "starred": row["pk"] in stars,
            }
            for row in teams
        }
    )
