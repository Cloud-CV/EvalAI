import logging

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_ses.signals import bounce_received, complaint_received

from .models import Profile
from .serializers import EmailBounceSerializer, UserDeactivateSerializer

logger = logging.getLogger(__name__)


@transaction.atomic
def _apply_bad_email(email, sent_at):
    """Decide against the current account and address under the same locks."""
    try:
        user = User.objects.select_for_update().get(
            email__iexact=email, is_active=True, date_joined__lte=sent_at
        )
    except User.DoesNotExist:
        return
    # Lock unverified rows too. A concurrent confirmation must not slip
    # between the verification check and the credential changes.
    verified = (
        EmailAddress.objects.select_for_update()
        .filter(
            user=user,
            email__iexact=email,
        )
        .values_list("verified", flat=True)
    )
    if any(verified):
        profile, _ = Profile.objects.select_for_update().get_or_create(
            user=user
        )
        # Retried notifications must not restart the grace period.
        if profile.email_bounced and profile.email_bounced_at:
            return
        serializer = EmailBounceSerializer(
            profile,
            data={"email_bounced": True, "email_bounced_at": timezone.now()},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
    else:
        UserDeactivateSerializer(user).deactivate()


def _original_send_time(mail):
    # SES mail.timestamp identifies the original send. Feedback may arrive
    # much later, after a different account has registered the same address.
    value = mail.get("timestamp") if isinstance(mail, dict) else None
    if not isinstance(value, str):
        return None
    try:
        timestamp = parse_datetime(value.replace(" +", "+").replace(" -", "-"))
    except (ValueError, OverflowError):
        return None
    if timestamp is not None and timezone.is_aware(timestamp):
        return timestamp
    return None


def _handle_recipients(mail, recipients, reason):
    sent_at = _original_send_time(mail)
    if sent_at is None:
        logger.warning(
            "Ignoring %s without a valid original send time.", reason
        )
        return

    failed = False
    for recipient in recipients:
        email = recipient.get("emailAddress")
        if not email:
            continue
        try:
            _apply_bad_email(email, sent_at)
        except Exception as exc:
            failed = True
            logger.error(
                "Could not process %s (%s).", reason, type(exc).__name__
            )

    if failed:
        # Let the delivery caller retry only after processing the remaining
        # recipients. Keep addresses and database exceptions out of the error.
        raise RuntimeError("Email notification processing failed.")


def handle_bounce(sender, mail_obj, bounce_obj, raw_message, **kwargs):
    if bounce_obj.get("bounceType") == "Permanent":
        _handle_recipients(
            mail_obj,
            bounce_obj.get("bouncedRecipients", []),
            "permanent bounce",
        )


def handle_complaint(sender, mail_obj, complaint_obj, raw_message, **kwargs):
    _handle_recipients(
        mail_obj,
        complaint_obj.get("complainedRecipients", []),
        "spam complaint",
    )


def connect_signals():
    bounce_received.connect(handle_bounce)
    complaint_received.connect(handle_complaint)
