from django.db import transaction
from django.utils import timezone
from rest_framework_expiring_authtoken.models import ExpiringToken
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from .models import JwtToken


@transaction.atomic
def revoke_all_user_tokens(user):
    """Revoke browser tokens and every outstanding CLI refresh credential."""
    ExpiringToken.objects.filter(user=user).delete()
    JwtToken.objects.filter(user=user).delete()

    # EvalAI authenticates Bearer requests with Simple JWT refresh tokens.
    # Blacklist by database identity, without reading or decoding token text.
    pending = OutstandingToken.objects.filter(
        user=user, expires_at__gt=timezone.now(), blacklistedtoken__isnull=True
    ).values_list("pk", flat=True)
    BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token_id=pk) for pk in pending],
        batch_size=500,
        ignore_conflicts=True,
    )
