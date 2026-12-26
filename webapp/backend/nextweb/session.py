"""Retire browser and CLI credentials at the same boundary as Django password changes."""

import hashlib

from accounts.models import JwtToken
from accounts.serializers import UpdateEmailSerializer
from accounts.throttles import ResendEmailThrottle
from allauth.account.adapter import get_adapter
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.cache import caches
from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework_expiring_authtoken.models import ExpiringToken
from rest_framework_expiring_authtoken.views import ObtainExpiringAuthToken
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)


def revoke_credentials(sender, instance, raw, update_fields, **kwargs):
    if (
        raw
        or not instance.pk
        or (
            update_fields is not None
            and not {"password", "is_active"}.intersection(update_fields)
        )
    ):
        return
    old = (
        sender.objects.filter(pk=instance.pk)
        .values("password", "is_active")
        .first()
    )
    if not old:
        return
    changing = old["password"] != instance.password and (
        not update_fields or "password" in update_fields
    )
    disabling = (
        old["is_active"]
        and not instance.is_active
        and (not update_fields or "is_active" in update_fields)
    )
    if not (changing or disabling):
        return
    ExpiringToken.objects.filter(user_id=instance.pk).delete()
    tokens = OutstandingToken.objects.filter(
        user_id=instance.pk, expires_at__gt=timezone.now()
    )
    BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token=row) for row in tokens], ignore_conflicts=True
    )
    JwtToken.objects.filter(user_id=instance.pk).delete()


class ChangeAddress(UpdateEmailSerializer):
    def validate_email(self, value):
        address = value.strip().lower()
        user = self.context["user"]
        if not address or user.email.lower() == address:
            raise ValidationError("Enter a different email address.")
        if (
            EmailAddress.objects.filter(email__iexact=address)
            .exclude(user=user)
            .exists()
        ):
            raise ValidationError("This address is already in use.")
        return get_adapter().clean_email(address)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([ResendEmailThrottle])
@transaction.atomic
def change_address(request):
    user = User.objects.select_for_update().get(pk=request.user.pk)
    form = ChangeAddress(data=request.data, context={"user": user})
    form.is_valid(raise_exception=True)
    address = form.save()
    address.send_confirmation(request._request)
    return Response(
        {"message": "Check your new address for the confirmation link."}
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([ResendEmailThrottle])
def resend(request):
    pending = (
        EmailAddress.objects.filter(user=request.user, verified=False)
        .order_by("-pk")
        .first()
    )
    if not pending:
        raise ValidationError("This email is already verified.")
    pending.send_confirmation(request._request)
    return Response(
        {"message": "Check your inbox for a new verification link."}
    )


class LoginThrottle(AnonRateThrottle):
    rate = "180/min"
    scope = "nextweb_login"


class SignIn(ObtainExpiringAuthToken):
    authentication_classes = ()
    throttle_classes = (LoginThrottle,)

    def post(self, request):
        # Limit failures at the account boundary even behind a shared reverse proxy.
        data = request.data
        if not hasattr(data, "get"):
            raise ValidationError("Provide your username and password.")
        identifier = str(data.get("username", "")).strip().casefold()
        key = "login:" + hashlib.sha256(identifier.encode()).hexdigest()
        cache = caches["throttling"]
        if not cache.add(key, 1, 60):
            try:
                count = cache.incr(key)
            except ValueError:  # cache expired between commands
                cache.add(key, 1, 60)
            else:
                if count > 5:
                    raise Throttled(wait=60)
        response = super().post(request)
        if response.status_code == 200:
            cache.delete(key)
        return response
