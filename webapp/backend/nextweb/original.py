"""Add browser role requirements to the original views without changing their handlers."""

from analytics import views as analytics
from challenges import views as challenges
from challenges.models import ChallengePhase
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.urls import path
from jobs import views as jobs
from participants.models import ParticipantTeam
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission

from .access import (
    challenge_for,
    is_verified,
    participant_memberships,
    require_host,
    require_team,
    visible_challenge,
)


class Manager(BasePermission):
    def has_permission(self, request, view):
        if not is_verified(request.user):
            return False
        challenge = challenge_for(view.kwargs["challenge_pk"])
        require_host(request.user, challenge)
        pid = view.kwargs.get("challenge_phase_pk")
        if pid is not None:
            get_object_or_404(ChallengePhase, pk=pid, challenge=challenge)
        return True


class Visible(BasePermission):
    def has_permission(self, request, view):
        visible_challenge(request.user, view.kwargs["challenge_pk"])
        return True


class Registered(BasePermission):
    def has_permission(self, request, view):
        if not is_verified(request.user):
            return False
        challenge, _ = visible_challenge(
            request.user, view.kwargs["challenge_pk"]
        )
        require_team(request.user, challenge)
        return True


def restrict(view, permission=Manager):
    """DRF keeps all original permission, authentication and throttle checks."""

    class Restricted(view.cls):
        permission_classes = (*view.cls.permission_classes, permission)

    return Restricted.as_view()


class Join(challenges.add_participant_team_to_challenge.cls):
    @transaction.atomic
    def post(self, request, challenge_pk, participant_team_pk):
        visible_challenge(request.user, challenge_pk, lock=True)
        get_object_or_404(
            ParticipantTeam.objects.select_for_update(), pk=participant_team_pk
        )
        if (
            not participant_memberships(request.user)
            .filter(team_id=participant_team_pk)
            .exists()
        ):
            raise PermissionDenied("Select one of your active teams.")
        return super().post(
            request,
            challenge_pk=challenge_pk,
            participant_team_pk=participant_team_pk,
        )


challenge = "api/challenges/challenge/<int:challenge_pk>/"
report = "api/analytics/challenge/<int:challenge_pk>/"
phase = report + "challenge_phase/<int:challenge_phase_pk>/"
urlpatterns = [
    path(
        challenge + "participant_team/<int:participant_team_pk>",
        Join.as_view(),
    ),
    path(
        challenge + "challenge_phase",
        restrict(challenges.challenge_phase_list),
    ),
    path(
        challenge + "get_participant_teams/",
        restrict(challenges.get_participant_teams_for_challenge),
    ),
    path(
        challenge + "prizes/",
        restrict(challenges.get_prizes_by_challenge, Visible),
    ),
    path(
        challenge + "sponsors/",
        restrict(challenges.get_sponsors_by_challenge, Visible),
    ),
    path(
        "api/challenges/<int:challenge_pk>/",
        restrict(challenges.star_challenge, Visible),
    ),
    path(
        "api/challenges/<int:challenge_pk>/get_worker_logs/",
        restrict(challenges.get_worker_logs),
    ),
    path(
        "api/jobs/<int:challenge_pk>/remaining_submissions/",
        restrict(jobs.get_remaining_submissions, Registered),
    ),
    path(
        report + "team/count", restrict(analytics.get_participant_team_count)
    ),
    path(
        report + "participant/count", restrict(analytics.get_participant_count)
    ),
    path(
        phase + "analytics",
        restrict(analytics.get_challenge_phase_submission_analysis),
    ),
    path(
        phase + "last_submission_datetime_analysis/",
        restrict(analytics.get_last_submission_datetime_analysis),
    ),
    path(
        "api/analytics/challenges/<int:challenge_pk>/download_all_participants/",
        restrict(analytics.download_all_participants),
    ),
]
