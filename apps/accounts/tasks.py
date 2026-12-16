import logging
from datetime import timedelta

from accounts.models import Profile
from accounts.serializers import UserDeactivateSerializer
from django.utils import timezone

from evalai.celery import app

logger = logging.getLogger(__name__)

BOUNCE_GRACE_PERIOD = timedelta(hours=24)


@app.task
def deactivate_stale_bounced_accounts():
    """Deactivate accounts that have had email_bounced=True for over 24 hours
    without the user verifying a new email address."""
    cutoff = timezone.now() - BOUNCE_GRACE_PERIOD
    stale_profiles = Profile.objects.filter(
        email_bounced=True,
        email_bounced_at__lte=cutoff,
        user__is_active=True,
    ).select_related("user")

    count = 0
    for profile in stale_profiles:
        try:
            UserDeactivateSerializer(profile.user).deactivate()
        except Exception as exc:
            # A token store failure rolls back just this account. Do not log
            # the database error text or the account's email address.
            logger.error(
                "Could not deactivate account %s (%s).",
                profile.user_id,
                type(exc).__name__,
            )
            continue
        count += 1
        logger.warning(
            "Auto-deactivated account %s after the bounce grace period.",
            profile.user_id,
        )

    if count:
        logger.info(
            "deactivate_stale_bounced_accounts: deactivated %d account(s).",
            count,
        )
    return count
