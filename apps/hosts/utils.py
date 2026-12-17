from base.utils import get_model_object, is_user_a_staff
from challenges.models import Challenge

from .models import ChallengeHost, ChallengeHostTeam

ACTIVE_HOST_STATUSES = (ChallengeHost.SELF, ChallengeHost.ACCEPTED)


def eligible_host_admins(team_id):
    """An admin must be able to sign in and pass HasVerifiedEmail."""
    return ChallengeHost.objects.filter(
        team_name_id=team_id,
        status__in=ACTIVE_HOST_STATUSES,
        permissions=ChallengeHost.ADMIN,
        user__is_active=True,
        user__emailaddress__verified=True,
    )


def get_active_host_memberships(user):
    """Only the founding host and accepted members have team privileges."""
    return ChallengeHost.objects.filter(
        user=user, status__in=ACTIVE_HOST_STATUSES
    )


def get_challenge_host_teams_for_user(user):
    """Returns challenge host team ids for a particular user"""
    return get_active_host_memberships(user).values_list(
        "team_name", flat=True
    )


def is_user_a_host_of_challenge(user, challenge_pk):
    """Returns boolean if the user is host of a challenge."""
    if user.is_anonymous:
        return False
    challenge_host_teams = get_challenge_host_teams_for_user(user)
    return Challenge.objects.filter(
        pk=challenge_pk, creator_id__in=challenge_host_teams
    ).exists()


def is_user_part_of_host_team(user, host_team):
    """Return whether the user is an active member of this team."""
    return (
        get_active_host_memberships(user).filter(team_name=host_team).exists()
    )


def is_user_a_staff_or_host(user, challenge_pk):
    """
    Function to check if a user is staff or host

    Args:
        user ([User Class Object]): User model class object
        challenge_pk ([int]): Challenge primary key

    Return:
        {bool} : True/False if the user is staff or host
    """
    return is_user_a_staff(user) or is_user_a_host_of_challenge(
        user, challenge_pk
    )


get_challenge_host_team_model = get_model_object(ChallengeHostTeam)
