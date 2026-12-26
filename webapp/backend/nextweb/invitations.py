"""Keep the challenge invite URLs and serializers. Account setup is only for new users."""

from datetime import timedelta
from uuid import uuid4

from allauth.account.models import EmailAddress
from challenges.models import UserInvitation
from challenges.serializers import (
    ChallengeInvitationAcceptSerializer,
    ChallengeInvitationRegisterSerializer,
)
from challenges.utils import parse_invite_email_list
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from hosts.models import ChallengeHost
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from .access import Conflict, challenge_for, member_api, require_host
from .control import record
from .mail import letter


class InvitationThrottle(UserRateThrottle):
    rate = "20/min"
    scope = "challenge_invite"


def check_challenge(challenge):
    if (
        not challenge.is_active
        or not challenge.approved_by_admin
        or challenge.is_disabled
    ):
        raise PermissionDenied(
            "Invitations require an approved, active challenge."
        )


def recipient(email):
    user = User.objects.filter(email__iexact=email).first()
    if not user:
        if User.objects.filter(username__iexact=email).exists():
            return None
        user = User.objects.create_user(username=email, email=email)
        EmailAddress.objects.create(
            user=user, email=email, primary=True, verified=False
        )
    if not user.is_active or getattr(
        getattr(user, "profile", None), "email_bounced", False
    ):
        return None
    return user


@member_api("POST")
@throttle_classes([InvitationThrottle])
@transaction.atomic
def invite(request, cid):
    challenge = challenge_for(cid, lock=True)
    require_host(request.user, challenge)
    check_challenge(challenge)
    actor = ChallengeHost.objects.get(
        team_name=challenge.creator, user=request.user
    )
    try:
        emails = parse_invite_email_list(request.data.get("emails"))
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    emails = list(dict.fromkeys(e.lower() for e in emails))
    if len(emails) > 100 or any(len(email) > 150 for email in emails):
        raise ValidationError(
            "Invite up to 100 people at a time. Each address must be 150 characters or fewer."
        )
    for email in emails:
        user = recipient(email)
        if not user:
            continue
        invitation = UserInvitation.objects.filter(
            challenge=challenge, user=user, email__iexact=email
        ).first()
        if invitation and invitation.status == UserInvitation.ACCEPTED:
            continue
        if not invitation:
            invitation = UserInvitation(
                challenge=challenge,
                email=email,
                user=user,
                status=UserInvitation.PENDING,
            )
        invitation.invited_by = actor
        invitation.invitation_key = str(uuid4())
        invitation.save()
        link = (
            settings.NEXTWEB_ORIGIN
            + "/accept-invitation/"
            + invitation.invitation_key
            + "/"
        )
        letter(
            user.email,
            "You’re invited to an EvalAI challenge",
            heading="You’re invited to a challenge",
            lines=[
                f"{challenge.creator.team_name} invites you to participate in {challenge.title}."
            ],
            action="View invitation",
            link=link,
            note="If you weren’t expecting this invitation, ignore this email.",
        ).send()
    record(
        challenge,
        request.user,
        f"Requested {len(emails)} challenge invitation(s)",
    )
    return Response(
        {"success": "Invitations processed.", "invalid_emails": []}
    )


def needs_registration(user, email):
    return (
        (not user.has_usable_password() or not user.password)
        and user.username == email
        and not user.is_staff
        and not user.is_superuser
        and not EmailAddress.objects.filter(user=user, verified=True).exists()
    )


@api_view(["GET", "PATCH"])
@permission_classes([AllowAny])
@throttle_classes([InvitationThrottle])
@transaction.atomic
def accept(request, invitation_key):
    invite = (
        UserInvitation.objects.select_for_update()
        .select_related("user", "challenge", "challenge__creator")
        .filter(invitation_key=invitation_key)
        .first()
    )
    if not invite:
        raise Http404
    check_challenge(invite.challenge)
    if invite.status != UserInvitation.PENDING:
        raise Conflict(
            "This invitation was already accepted. Sign in to continue."
        )
    if invite.modified_at < timezone.now() - timedelta(
        days=settings.ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS
    ):
        raise Conflict(
            "This invitation expired. Ask the host to send another."
        )
    user = invite.user
    if not user.is_active or user.email.lower() != invite.email.lower():
        raise Http404
    setup = needs_registration(user, invite.email)
    if request.method == "GET":
        result = ChallengeInvitationAcceptSerializer(invite).data
        return Response(
            {
                **result,
                "challenge_id": invite.challenge_id,
                "registration": setup,
            }
        )
    if setup:
        if request.user.is_authenticated:
            raise PermissionDenied(
                "Sign out before registering another account."
            )
        serializer = ChallengeInvitationRegisterSerializer(
            data=request.data, context={"user": user}
        )
        serializer.is_valid(raise_exception=True)
        for name in ("first_name", "last_name"):
            value = serializer.validated_data.get(name, "")
            if len(value) > User._meta.get_field(name).max_length:
                raise ValidationError({name: "This name is too long."})
            setattr(user, name, value)
        user.set_password(serializer.validated_data["password"])
        user.save(update_fields=["first_name", "last_name", "password"])
        EmailAddress.objects.update_or_create(
            user=user,
            email=invite.email,
            defaults={"verified": True, "primary": True},
        )
    else:
        if (
            request.user != user
            or not EmailAddress.objects.filter(
                user=user, email__iexact=invite.email, verified=True
            ).exists()
        ):
            raise PermissionDenied(
                "Sign in and verify the invited address to accept."
            )
        if request.data:
            raise ValidationError(
                "Manage your existing account details from your profile."
            )
    invite.status = UserInvitation.ACCEPTED
    invite.save(update_fields=["status", "modified_at"])
    return Response(ChallengeInvitationAcceptSerializer(invite).data)
