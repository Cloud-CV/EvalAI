from accounts.permissions import HasVerifiedEmail
from base.utils import get_user_by_email, team_paginated_queryset
from django.contrib.auth.models import User
from django.db import transaction
from rest_framework import permissions, status
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import (
    NotAcceptable,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.accounts.authentication import ExpiringTokenAuthentication

from .filters import HostTeamsFilter
from .models import ChallengeHost, ChallengeHostTeam
from .serializers import (
    ChallengeHostSerializer,
    ChallengeHostTeamSerializer,
    HostTeamDetailSerializer,
    InviteHostToTeamSerializer,
    with_members,
)
from .utils import (
    ACTIVE_HOST_STATUSES,
    get_challenge_host_teams_for_user,
    is_user_part_of_host_team,
)


def _membership_team(request, pk, missing="ChallengeHostTeam does not exist"):
    # Serialize changes on a team so concurrent requests cannot both remove
    # the last admin or invite a new member while the last admin leaves.
    teams = ChallengeHostTeam.objects
    if request.method not in permissions.SAFE_METHODS:
        teams = teams.select_for_update()
    try:
        return teams.get(pk=pk)
    except ChallengeHostTeam.DoesNotExist as exc:
        raise NotAcceptable({"error": missing}) from exc


def _team_admins(team):
    # A successor must be able to sign in and pass HasVerifiedEmail.
    return team.challengehost_set.filter(
        status__in=ACTIVE_HOST_STATUSES,
        permissions=ChallengeHost.ADMIN,
        user__is_active=True,
        user__emailaddress__verified=True,
    )


def _require_admin_if_nonempty(team):
    # Called inside the membership transaction. Raising rolls back the change.
    # The creator can still initialize an empty team through the legacy API.
    if not _team_admins(team).exists() and team.challengehost_set.exists():
        raise ValidationError(
            {"error": "Choose an active admin with a verified email first."}
        )


def _create_founding_host(team):
    return ChallengeHost.objects.create(
        team_name=team,
        user=team.created_by,
        status=ChallengeHost.SELF,
        permissions=ChallengeHost.ADMIN,
    )


@api_view(["GET", "POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes(
    (
        JWTAuthentication,
        ExpiringTokenAuthentication,
    )
)
def challenge_host_team_list(request):
    if request.method == "GET":
        challenge_host_team_ids = get_challenge_host_teams_for_user(
            request.user
        )
        challenge_host_teams = with_members(
            ChallengeHostTeam.objects.filter(id__in=challenge_host_team_ids)
        ).order_by("-id")
        filtered_teams = HostTeamsFilter(
            request.GET, queryset=challenge_host_teams
        )
        paginator, result_page = team_paginated_queryset(
            filtered_teams.qs, request
        )
        serializer = HostTeamDetailSerializer(result_page, many=True)
        response_data = serializer.data
        return paginator.get_paginated_response(response_data)

    elif request.method == "POST":
        serializer = ChallengeHostTeamSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(created_by=request.user)
            response_data = serializer.data
            return Response(response_data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(["GET", "PUT", "PATCH"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def challenge_host_team_detail(request, pk):
    try:
        challenge_host_team = with_members(ChallengeHostTeam.objects).get(
            pk=pk
        )
    except ChallengeHostTeam.DoesNotExist:
        response_data = {"error": "ChallengeHostTeam does not exist"}
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    if request.method == "GET":
        serializer = HostTeamDetailSerializer(challenge_host_team)
        response_data = serializer.data
        return Response(response_data, status=status.HTTP_200_OK)

    elif request.method in ["PUT", "PATCH"]:
        if not is_user_part_of_host_team(request.user, challenge_host_team):
            raise PermissionDenied("You are not a member of this team.")
        serializer = ChallengeHostTeamSerializer(
            challenge_host_team,
            data=request.data,
            partial=request.method == "PATCH",
        )
        if serializer.is_valid():
            serializer.save()
            response_data = serializer.data
            return Response(response_data, status=status.HTTP_200_OK)
        else:
            return Response(
                serializer.errors, status=status.HTTP_400_BAD_REQUEST
            )


@api_view(["GET", "POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def challenge_host_list(request, challenge_host_team_pk):
    challenge_host_team = _membership_team(request, challenge_host_team_pk)

    if request.method == "GET":
        challenge_host_status = request.query_params.get("status", None)
        filter_condition = {
            "team_name": challenge_host_team,
            "user": request.user,
        }
        if challenge_host_status:
            challenge_host_status = challenge_host_status.split(",")
            filter_condition.update({"status__in": challenge_host_status})

        challenge_host = ChallengeHost.objects.filter(
            **filter_condition
        ).order_by("-id")
        paginator, result_page = team_paginated_queryset(
            challenge_host, request
        )
        serializer = ChallengeHostSerializer(result_page, many=True)
        response_data = serializer.data
        return paginator.get_paginated_response(response_data)

    elif request.method == "POST":
        # The legacy two-step flow lets the creator initialize an empty team.
        # Once it has members, new hosts must be added through an invitation.
        admin = (
            _team_admins(challenge_host_team).filter(user=request.user).first()
        )
        if admin is None and (
            challenge_host_team.created_by_id != request.user.pk
            or challenge_host_team.challengehost_set.exists()
        ):
            raise PermissionDenied("Ask a member of this team to invite you.")

        # Keep the legacy request validation and response on retries. The
        # creator's identity and role come from the server in both flows.
        ChallengeHostSerializer(data=request.data).is_valid(
            raise_exception=True
        )
        if admin is None:
            admin = _create_founding_host(challenge_host_team)
        return Response(
            ChallengeHostSerializer(admin).data, status=status.HTTP_201_CREATED
        )


@api_view(["GET", "PUT", "PATCH", "DELETE"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def challenge_host_detail(request, challenge_host_team_pk, pk):
    challenge_host_team = _membership_team(request, challenge_host_team_pk)

    if request.method not in permissions.SAFE_METHODS:
        admins = _team_admins(challenge_host_team)
        if not admins.filter(user=request.user).exists():
            raise PermissionDenied(
                "Only team admins can manage host memberships."
            )

    try:
        challenge_host = challenge_host_team.challengehost_set.get(pk=pk)
    except ChallengeHost.DoesNotExist as exc:
        raise NotFound(f"ChallengeHost {pk} does not exist") from exc

    if request.method == "GET":
        serializer = ChallengeHostSerializer(challenge_host)
        response_data = serializer.data
        return Response(response_data, status=status.HTTP_200_OK)

    elif request.method in ["PUT", "PATCH"]:
        serializer = ChallengeHostSerializer(
            challenge_host,
            data=request.data,
            partial=request.method == "PATCH",
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        _require_admin_if_nonempty(challenge_host_team)
        return Response(serializer.data, status=status.HTTP_200_OK)

    elif request.method == "DELETE":
        challenge_host.delete()
        _require_admin_if_nonempty(challenge_host_team)
        return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def create_challenge_host_team(request):
    serializer = ChallengeHostTeamSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    team = serializer.save(created_by=request.user)
    _create_founding_host(team)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(["DELETE"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def remove_self_from_challenge_host_team(request, challenge_host_team_pk):
    """Leave the team while preserving admin access for remaining members."""
    team = _membership_team(request, challenge_host_team_pk)
    was_admin = _team_admins(team).filter(user=request.user).exists()
    team.challengehost_set.filter(user=request.user).delete()
    if was_admin:
        _require_admin_if_nonempty(team)
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def invite_host_to_team(request, pk):
    challenge_host_team = _membership_team(
        request, pk, "Host Team does not exist"
    )

    if not is_user_part_of_host_team(request.user, challenge_host_team):
        response_data = {"error": "You are not a member of this team!"}
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    email = request.data.get("email")
    try:
        user = get_user_by_email(email)
    except User.DoesNotExist:
        response_data = {
            "error": "User does not exist with this email address!"
        }
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    host = ChallengeHost.objects.filter(
        team_name=challenge_host_team, user=user
    )

    if host.exists():
        response_data = {"error": "User is already part of the team!"}
        return Response(response_data, status=status.HTTP_406_NOT_ACCEPTABLE)

    serializer = InviteHostToTeamSerializer(
        data=request.data,
        context={
            "challenge_host_team": challenge_host_team,
            "request": request,
        },
    )

    if serializer.is_valid():
        serializer.save()
        response_data = {
            "message": "User has been added successfully to the host team"
        }
        return Response(response_data, status=status.HTTP_202_ACCEPTED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
