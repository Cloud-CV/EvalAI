"""Preserve the original team contract without accepting ownership from clients."""

from urllib.parse import urlsplit

from base.utils import team_paginated_queryset
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from hosts.models import ChallengeHostTeam
from hosts.serializers import (
    ChallengeHostTeamSerializer,
    HostTeamDetailSerializer,
    with_members,
)
from hosts.views import invite_host_to_team
from participants.models import Participant, ParticipantTeam
from participants.serializers import ParticipantTeamDetailSerializer
from participants.views import (
    invite_participant_to_team,
    participant_team_list,
)
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from .access import host_memberships, member_api, participant_memberships


def with_participants(rows):
    return rows.select_related("created_by").prefetch_related(
        Prefetch(
            "participants",
            queryset=Participant.objects.select_related(
                "user", "user__profile"
            ),
        )
    )


@member_api("GET")
def host_teams(request):
    ids = (
        host_memberships(write=False)
        .filter(user=request.user)
        .values("team_name_id")
    )
    teams = with_members(
        ChallengeHostTeam.objects.filter(pk__in=ids)
    ).order_by("-id")
    paginator, page = team_paginated_queryset(teams, request)
    return paginator.get_paginated_response(
        HostTeamDetailSerializer(page, many=True).data
    )


class ParticipantTeams(participant_team_list.cls):
    def get(self, request):
        ids = participant_memberships(request.user).values("team_id")
        teams = with_participants(
            ParticipantTeam.objects.filter(pk__in=ids)
        ).order_by("-id")
        paginator, page = team_paginated_queryset(teams, request)
        return paginator.get_paginated_response(
            ParticipantTeamDetailSerializer(page, many=True).data
        )


class ParticipantInvite(invite_participant_to_team.cls):
    @transaction.atomic
    def post(self, request, pk):
        get_object_or_404(ParticipantTeam.objects.select_for_update(), pk=pk)
        if (
            not participant_memberships(request.user)
            .filter(team_id=pk)
            .exists()
        ):
            raise PermissionDenied("Join this team before inviting a member.")
        return super().post(request, pk=pk)


class TeamDetails(ChallengeHostTeamSerializer):
    team_url = serializers.CharField(
        allow_blank=True, required=False, max_length=1000
    )

    def validate_team_url(self, value):
        if value:
            URLValidator(schemes=["http", "https"])(value)
            if urlsplit(value).username is not None:
                raise ValidationError("Use a link without credentials.")
        return value


def require_access(request, pk):
    if (
        not host_memberships(pk, write=request.method != "GET")
        .filter(user=request.user)
        .exists()
    ):
        raise PermissionDenied("Check your host team permissions.")


@member_api("GET", "PATCH", "PUT")
@transaction.atomic
def host_detail(request, pk):
    if request.method == "GET":
        require_access(request, pk)
        return Response(
            HostTeamDetailSerializer(
                get_object_or_404(
                    with_members(ChallengeHostTeam.objects), pk=pk
                )
            ).data
        )
    team = get_object_or_404(
        ChallengeHostTeam.objects.select_for_update(), pk=pk
    )
    require_access(request, pk)
    if not request.data or set(request.data) - {"team_name", "team_url"}:
        raise ValidationError("Only the team name and website may be updated.")
    if request.method == "PUT" and "team_name" not in request.data:
        raise ValidationError("A team name is required.")
    form = TeamDetails(team, data=request.data, partial=True)
    form.is_valid(raise_exception=True)
    form.save()
    return Response(form.data)


class HostInvite(invite_host_to_team.cls):
    @transaction.atomic
    def post(self, request, pk):
        get_object_or_404(ChallengeHostTeam.objects.select_for_update(), pk=pk)
        require_access(request, pk)
        return super().post(request, pk=pk)
