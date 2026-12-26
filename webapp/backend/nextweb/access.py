"""Role checks shared by the new API, using EvalAI membership records."""

from collections.abc import Mapping
from functools import wraps

from accounts.permissions import HasVerifiedEmail
from allauth.account.models import EmailAddress
from challenges.models import Challenge
from django.http import Http404
from django.shortcuts import get_object_or_404
from hosts.models import ChallengeHost
from hosts.utils import is_user_a_host_of_challenge
from participants.models import Participant
from participants.utils import get_participant_team_id_of_user_for_a_challenge
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import (
    APIException,
    PermissionDenied,
    ValidationError,
)
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import UserRateThrottle


class Conflict(APIException):
    status_code = 409
    default_detail = (
        "This record changed. Reload and review it before continuing."
    )


class WriteThrottle(UserRateThrottle):
    def get_cache_key(self, request, view):
        return (
            None
            if request.method == "GET"
            else super().get_cache_key(request, view)
        )


def require_mapping(data):
    if not isinstance(data, Mapping):
        raise ValidationError("Provide an object with the requested fields.")
    return data


def member_api(*methods):
    """Keep the installed authentication, rate limits and email check."""

    def decorate(view):
        @wraps(view)
        def checked(request, *args, **kwargs):
            if request.method in ("POST", "PATCH", "PUT", "DELETE"):
                require_mapping(request.data)
            return view(request, *args, **kwargs)

        return api_view(list(methods))(
            permission_classes([IsAuthenticated, HasVerifiedEmail])(checked)
        )

    return decorate


def challenge_for(pk, lock=False):
    rows = Challenge.objects.filter(is_disabled=False)
    if lock:
        rows = rows.select_for_update()
    return get_object_or_404(rows, pk=pk)


def host_memberships(team_id=None, write=True):
    permissions = [ChallengeHost.ADMIN, ChallengeHost.WRITE]
    if not write:
        permissions.append(ChallengeHost.READ)
    roles = ChallengeHost.objects.filter(
        status__in=[ChallengeHost.SELF, ChallengeHost.ACCEPTED],
        permissions__in=permissions,
    )
    return roles if team_id is None else roles.filter(team_name_id=team_id)


def participant_memberships(user):
    return Participant.objects.filter(
        user=user, status__in=[Participant.SELF, Participant.ACCEPTED]
    )


def is_verified(user):
    return (
        user.is_authenticated
        and EmailAddress.objects.filter(
            user=user, email__iexact=user.email, verified=True
        ).exists()
    )


def visible_challenge(user, cid, lock=False):
    challenge = challenge_for(cid, lock=lock)
    privileged = is_verified(user) and (
        user.is_staff or is_host(user, challenge)
    )
    if not (
        privileged or (challenge.approved_by_admin and challenge.published)
    ):
        raise Http404
    return challenge, privileged


def is_host(user, challenge):
    return (
        is_user_a_host_of_challenge(user, challenge.pk)
        and host_memberships(challenge.creator_id).filter(user=user).exists()
    )


def require_host(user, challenge):
    if not is_host(user, challenge):
        raise PermissionDenied(
            "You need write access on this challenge’s host team."
        )


def registered_team(user, challenge):
    team_id = get_participant_team_id_of_user_for_a_challenge(
        user, challenge.pk
    )
    if (
        team_id
        and participant_memberships(user).filter(team_id=team_id).exists()
    ):
        return team_id
    return None


def require_team(user, challenge):
    team = registered_team(user, challenge)
    if not team:
        raise PermissionDenied(
            "Join the challenge with an eligible team first."
        )
    return team


def strict_bool(data, name):
    if type(require_mapping(data).get(name)) is not bool:
        raise ValidationError({name: "Choose yes or no."})
    return data[name]
