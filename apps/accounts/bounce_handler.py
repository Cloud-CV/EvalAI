import logging

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django_ses.signals import bounce_received, complaint_received

from .models import Profile
from .serializers import EmailBounceSerializer, UserDeactivateSerializer

logger = logging.getLogger(__name__)


@transaction.atomic
def _apply_bad_email(email):
    """Decide against the current account and address under the same locks."""
    try:
        user = User.objects.select_for_update().get(
            email__iexact=email, is_active=True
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
        serializer = EmailBounceSerializer(
            profile,
            data={"email_bounced": True, "email_bounced_at": timezone.now()},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
    else:
        UserDeactivateSerializer(user).deactivate()


def _handle_bad_email(email, reason):
    try:
        _apply_bad_email(email)
    except Exception as exc:
        # Roll back one recipient without skipping the rest of the delivery.
        logger.error("Could not process %s (%s).", reason, type(exc).__name__)


def handle_bounce(sender, mail_obj, bounce_obj, raw_message, **kwargs):
    bounce_type = bounce_obj.get("bounceType", "")
    bounced_recipients = bounce_obj.get("bouncedRecipients", [])

    for recipient in bounced_recipients:
        email = recipient.get("emailAddress", "").lower()
        if not email:
            continue

        if bounce_type == "Permanent":
            _handle_bad_email(email, "Permanent bounce")
        else:
            logger.info("Ignoring transient email bounce.")


def handle_complaint(sender, mail_obj, complaint_obj, raw_message, **kwargs):
    complained_recipients = complaint_obj.get("complainedRecipients", [])

    for recipient in complained_recipients:
        email = recipient.get("emailAddress", "").lower()
        if not email:
            continue
        _handle_bad_email(email, "Spam complaint")


def connect_signals():
    bounce_received.connect(handle_bounce)
    complaint_received.connect(handle_complaint)
