import logging
from datetime import timedelta

from accounts.models import Profile
from accounts.serializers import UserDeactivateSerializer
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from evalai.celery import app

logger = logging.getLogger(__name__)

BOUNCE_GRACE_PERIOD = timedelta(hours=24)


@transaction.atomic
def deactivate_if_still_bounced(user_id, cutoff):
    user = (
        User.objects.select_for_update()
        .filter(pk=user_id, is_active=True)
        .first()
    )
    if user is None:
        return False
    stale = (
        Profile.objects.select_for_update()
        .filter(
            user_id=user_id,
            email_bounced=True,
            email_bounced_at__lte=cutoff,
        )
        .first()
    )
    if stale is None:
        return False
    UserDeactivateSerializer(user).deactivate()
    return True


@app.task
def deactivate_stale_bounced_accounts():
    """Deactivate accounts that have had email_bounced=True for over 24 hours
    without the user verifying a new email address."""
    cutoff = timezone.now() - BOUNCE_GRACE_PERIOD
    candidates = (
        Profile.objects.filter(
            email_bounced=True,
            email_bounced_at__lte=cutoff,
            user__is_active=True,
        )
        .order_by("user_id")
        .values_list("user_id", flat=True)
    )

    count = 0
    for user_id in candidates.iterator():
        try:
            if not deactivate_if_still_bounced(user_id, cutoff):
                continue
        except Exception as exc:
            # A token store failure rolls back just this account. Do not log
            # the database error text or the account's email address.
            logger.error(
                "Could not deactivate account %s (%s).",
                user_id,
                type(exc).__name__,
            )
            continue
        count += 1
        logger.warning(
            "Auto-deactivated account %s after the bounce grace period.",
            user_id,
        )

    if count:
        logger.info(
            "deactivate_stale_bounced_accounts: deactivated %d account(s).",
            count,
        )
    return count
