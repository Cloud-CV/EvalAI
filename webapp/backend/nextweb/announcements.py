"""Preview the current audience, test as the host and queue individual local messages."""

import json
from collections import Counter
from datetime import timedelta
from datetime import timezone as utc
from smtplib import SMTPException

from allauth.account.models import EmailAddress
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import salted_hmac
from jobs.models import Submission
from participants.models import Participant
from rest_framework import serializers
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .access import (
    Conflict,
    WriteThrottle,
    challenge_for,
    is_host,
    member_api,
    require_host,
    strict_bool,
)
from .control import record
from .models import Announcement, Delivery


class AnnouncementThrottle(WriteThrottle):
    scope = "announcement"
    rate = "30/min"


class Draft(serializers.Serializer):
    mode = serializers.ChoiceField(choices=["preview", "test", "send"])
    audience = serializers.ChoiceField(
        choices=["approved", "pending", "active"]
    )
    subject = serializers.CharField(max_length=150)
    message = serializers.CharField(max_length=4000)
    previous_end = serializers.DateTimeField(allow_null=True, required=False)
    revision = serializers.CharField(required=False, max_length=64)
    id = serializers.IntegerField(
        required=False, min_value=1, max_value=2147483647
    )

    def validate_subject(self, value):
        if "\n" in value or "\r" in value:
            raise ValidationError("Use a single line for your subject.")
        return value


@api_view(["GET", "PATCH"])
@permission_classes([IsAuthenticated])
def notifications(request):
    profile = request.user.profile
    if request.method == "PATCH":
        profile.receive_participated_challenge_updates = strict_bool(
            request.data, "challenge_updates"
        )
        profile.save(
            update_fields=[
                "receive_participated_challenge_updates",
                "modified_at",
            ]
        )
    return Response(
        {"challenge_updates": profile.receive_participated_challenge_updates}
    )


def selected_teams(challenge, audience):
    teams = challenge.participant_teams.all()
    if audience == "active":
        active = Submission.objects.filter(
            challenge_phase__challenge=challenge, ignore_submission=False
        )
        return teams.filter(pk__in=active.values("participant_team_id"))
    if not challenge.manual_participant_approval:
        return teams if audience == "approved" else teams.none()
    approved = challenge.approved_participant_teams.values("id")
    return (
        teams.filter(pk__in=approved)
        if audience == "approved"
        else teams.exclude(pk__in=approved)
    )


def eligible_users(teams):
    verified = EmailAddress.objects.filter(
        verified=True, email__iexact=F("user__email")
    ).values("user_id")
    return Participant.objects.filter(
        status__in=[Participant.ACCEPTED, Participant.SELF],
        team__in=teams,
        user_id__in=verified,
        user__is_active=True,
        user__profile__email_bounced=False,
        user__profile__receive_participated_challenge_updates=True,
    ).exclude(user__email="")


def digest(value):
    return salted_hmac(
        "evalai.announcement", json.dumps(value, sort_keys=True)
    ).hexdigest()


def audience(challenge, name):
    teams = selected_teams(challenge, name)
    selected = dict(teams.order_by("pk").values_list("pk", "team_name"))
    reached = set()
    recipients = {}
    for tid, uid, email in (
        eligible_users(teams)
        .values_list("team_id", "user_id", "user__email")
        .order_by("user_id")
    ):
        reached.add(tid)
        recipients.setdefault(digest(email.strip().lower()), uid)
    return (
        selected,
        recipients,
        [name for tid, name in selected.items() if tid not in reached],
    )


def message(challenge, data):
    text = f"{challenge.title}\n\n{data['message']}"
    if data.get("previous_end"):
        previous = data["previous_end"].astimezone(utc.utc)
        current = challenge.end_date.astimezone(utc.utc)
        text += f"\n\nPrevious deadline · {previous:%Y-%m-%d %H:%M} UTC\nCurrent deadline · {current:%Y-%m-%d %H:%M} UTC"
    return (
        text
        + f"\n\n{settings.NEXTWEB_ORIGIN}/web/challenges/challenge-page/{challenge.pk}/overview"
    )


def check_transport():
    if settings.EMAIL_BACKEND not in {
        "django.core.mail.backends.filebased.EmailBackend",
        "django.core.mail.backends.locmem.EmailBackend",
    } or not getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False):
        raise PermissionDenied(
            "A local outbox is required for this workspace."
        )


def receipt(announcement):
    counts = Counter(item.state for item in announcement.deliveries.all())
    return {
        "id": announcement.pk,
        "subject": announcement.subject,
        "audience": announcement.audience,
        "confirmed": announcement.confirmed,
        "teams": announcement.teams,
        "skipped_teams": json.loads(announcement.skipped_teams),
        **{
            key: counts[key]
            for key in ("queued", "accepted", "skipped", "failed")
        },
    }


@member_api("GET", "POST")
@throttle_classes([AnnouncementThrottle])
@transaction.atomic
def announcements(request, cid):
    challenge = challenge_for(cid, lock=request.method == "POST")
    require_host(request.user, challenge)
    history = Announcement.objects.filter(challenge=challenge)
    if request.method == "GET":
        recent = (
            history.filter(confirmed__isnull=False)
            .prefetch_related("deliveries")
            .order_by("-confirmed")[:25]
        )
        return Response([receipt(row) for row in recent])

    draft = Draft(data=request.data)
    draft.is_valid(raise_exception=True)
    data = draft.validated_data
    group, subject = data["audience"], data["subject"]
    body = message(challenge, data)
    ids, recipients, skipped = audience(challenge, group)
    revision = digest(
        [request.user.pk, cid, group, ids, recipients, subject, body]
    )
    summary = {
        "revision": revision,
        "teams": len(ids),
        "recipients": len(recipients),
        "skipped_teams": skipped,
        "body": body,
    }
    if data["mode"] == "preview":
        return Response(summary)
    check_transport()
    changed = "Recipients or message changed. Preview the announcement again."
    if not recipients:
        raise Conflict(changed)
    if data["mode"] == "test":
        if data.get("revision") != revision:
            raise Conflict(changed)
        if (
            not request.user.email
            or request.user.profile.email_bounced
            or not EmailAddress.objects.filter(
                user=request.user,
                email__iexact=request.user.email,
                verified=True,
            ).exists()
        ):
            raise Conflict("Verify your host email first.")
        announcement = history.create(
            actor=request.user,
            subject=subject,
            body=body,
            revision=revision,
            audience=group,
            teams=len(ids),
            skipped_teams=json.dumps(skipped),
            challenge=challenge,
        )
        if not send_mail(
            "[Test] " + subject, body, None, [request.user.email]
        ):
            raise Conflict("The test message could not be saved.")
        return Response({**summary, "id": announcement.pk})
    announcement = history.filter(
        actor=request.user, pk=data.get("id")
    ).first()
    if not announcement or announcement.revision != revision:
        raise Conflict("Send a test of this exact message to yourself first.")
    if announcement.confirmed is None:
        if announcement.tested < timezone.now() - timedelta(hours=1):
            raise Conflict("Preview this announcement and send a fresh test.")
        Delivery.objects.bulk_create(
            [
                Delivery(
                    announcement=announcement,
                    recipient_id=uid,
                    address_digest=key,
                )
                for key, uid in recipients.items()
            ]
        )
        announcement.confirmed = timezone.now()
        announcement.save(update_fields=["confirmed"])
        record(
            challenge,
            request.user,
            f"Queued announcement for {len(recipients)} recipients",
        )
    return Response(receipt(announcement))


@transaction.atomic
def deliver_one():
    """Process one durable receipt. Recheck the host, membership, address and preference."""
    check_transport()
    row = (
        Delivery.objects.select_for_update(skip_locked=True)
        .filter(state="queued")
        .order_by("pk")
        .first()
    )
    if not row:
        return False
    item = row.announcement
    challenge = item.challenge
    user = row.recipient
    row.state = "skipped"
    if (
        user
        and item.actor
        and item.actor.is_active
        and not challenge.is_disabled
        and is_host(item.actor, challenge)
        and digest(user.email.strip().lower()) == row.address_digest
        and eligible_users(selected_teams(challenge, item.audience))
        .filter(user=user)
        .exists()
    ):
        try:
            result = send_mail(item.subject, item.body, None, [user.email])
            row.state = "accepted" if result else "failed"
        except (SMTPException, OSError, ValueError):
            row.state = "failed"
    row.processed = timezone.now()
    row.save(update_fields=["state", "processed"])
    return True
