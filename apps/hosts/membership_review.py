"""Read-only review of current host grants on selected teams."""

from allauth.account.models import EmailAddress
from challenges.models import Challenge
from django.db.models import Exists, OuterRef, Q

from .models import ChallengeHost
from .utils import ACTIVE_HOST_STATUSES, eligible_host_admins


def membership_review_rows(teams):
    """Stream only integer IDs and fixed reasons, never profile data."""
    yield "team_id,membership_id,user_id,reason\r\n"
    # Match the last-admin rule, including enabled challenges with no hosts.
    in_use = teams.annotate(
        has_members=Exists(
            ChallengeHost.objects.filter(team_name_id=OuterRef("pk"))
        ),
        has_challenges=Exists(
            Challenge.objects.filter(
                creator_id=OuterRef("pk"), is_disabled=False
            )
        ),
        has_admin=Exists(eligible_host_admins(OuterRef("pk"))),
    ).filter(Q(has_members=True) | Q(has_challenges=True), has_admin=False)
    for team_id in (
        in_use.order_by("pk").values_list("pk", flat=True).iterator()
    ):
        yield f"{team_id},,,NO_ELIGIBLE_ADMIN\r\n"

    verified_email = EmailAddress.objects.filter(
        user_id=OuterRef("user_id"), verified=True
    )
    grants = (
        ChallengeHost.objects.filter(
            team_name_id__in=teams.values("pk"),
            status__in=ACTIVE_HOST_STATUSES,
        )
        .annotate(verified=Exists(verified_email))
        .order_by("team_name_id", "pk")
        .values(
            "pk",
            "user_id",
            "user__is_active",
            "verified",
            "team_name_id",
            "team_name__created_by_id",
            "status",
        )
    )
    for grant in grants.iterator():
        ids = f"{grant['team_name_id']},{grant['pk']},{grant['user_id']}"
        if not grant["user__is_active"]:
            yield f"{ids},INACTIVE_ACCOUNT\r\n"
        if not grant["verified"]:
            yield f"{ids},NO_VERIFIED_EMAIL\r\n"
        # Accepted rows do not store the inviter. Missing evidence calls for
        # confirmation with the owner, never automatic removal.
        if grant["status"] == ChallengeHost.ACCEPTED:
            yield f"{ids},APPROVAL_UNRECORDED\r\n"
        elif grant["user_id"] != grant["team_name__created_by_id"]:
            yield f"{ids},SELF_NOT_CREATOR\r\n"
