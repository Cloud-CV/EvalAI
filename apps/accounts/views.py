import logging

from allauth.account.utils import send_email_confirmation
from django.contrib.auth import logout
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from rest_auth.registration.views import RegisterView
from rest_auth.views import PasswordResetView
from rest_framework import permissions, status
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework_expiring_authtoken.models import ExpiringToken
from rest_framework_expiring_authtoken.views import ObtainExpiringAuthToken
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from .authentication import ExpiringTokenAuthentication
from .models import JwtToken
from .permissions import HasVerifiedEmail
from .serializers import (
    JwtTokenSerializer,
    UpdateEmailSerializer,
    UserDeactivateSerializer,
)
from .throttles import (
    PasswordResetEmailThrottle,
    PasswordResetIPThrottle,
    RegistrationIPThrottle,
    ResendEmailThrottle,
)

logger = logging.getLogger(__name__)


PASSWORD_RESET_GENERIC_MESSAGE = (
    "If your email exists in our database, you'll receive a password "
    "reset link."
)


def _lock_token_owner(user, credential=None):
    """Serialize issuance with changes to the credentials just checked."""
    current = (
        User.objects.select_for_update()
        .filter(pk=user.pk, is_active=True)
        .first()
    )
    if current is None or current.password != user.password:
        raise AuthenticationFailed("Please sign in again.")
    if isinstance(credential, ExpiringToken):
        if (
            credential.expired()
            or not ExpiringToken.objects.filter(
                user=current, pk=credential.pk
            ).exists()
        ):
            raise AuthenticationFailed("Please sign in again.")
    elif isinstance(credential, RefreshToken):
        try:
            credential.check_exp()
            credential.check_blacklist()
        except TokenError as exc:
            raise AuthenticationFailed("Please sign in again.") from exc
    return current


class AccountTokenLogin(ObtainExpiringAuthToken):
    """Preserve the login response while guarding the issue-after-reset race."""

    def post(self, request):
        serializer = self.serializer_class(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            user = _lock_token_owner(serializer.validated_data["user"])
            token, _ = ExpiringToken.objects.get_or_create(user=user)
            if token.expired():
                token.delete()
                token = ExpiringToken.objects.create(user=user)
        return Response({"token": token.key})


class SafePasswordResetView(PasswordResetView):
    """Password reset view that returns a generic response to prevent
    email enumeration."""

    throttle_classes = (PasswordResetEmailThrottle, PasswordResetIPThrottle)

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            {"detail": PASSWORD_RESET_GENERIC_MESSAGE},
            status=status.HTTP_200_OK,
        )


class SafeRegisterView(RegisterView):
    """Registration view that converts duplicate-email IntegrityErrors into
    a 400 response instead of letting them bubble up as 500 errors.

    The adapter's clean_email() catches most duplicates at validation time,
    but a race condition (two concurrent requests with the same email) can
    slip past the check. This view acts as a safety net for that case.
    """

    throttle_classes = (RegistrationIPThrottle,)

    def create(self, request, *args, **kwargs):
        try:
            return super().create(request, *args, **kwargs)
        except IntegrityError as exc:
            if "auth_user_email_unique" in str(exc):
                logger.warning(
                    "Duplicate-email IntegrityError caught during "
                    "registration for email=%s",
                    request.data.get("email", "<unknown>"),
                )
                return Response(
                    {
                        "email": [
                            "A user is already registered with this email address."
                        ]
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            raise


@api_view(["POST"])
@permission_classes((permissions.IsAuthenticated,))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def disable_user(request):
    with transaction.atomic():
        current = _lock_token_owner(request.user, request.auth)
        UserDeactivateSerializer(current).deactivate()
    logout(request)
    return Response(status=status.HTTP_200_OK)


@api_view(["GET"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def get_auth_token(request):
    user = _lock_token_owner(request.user, request.auth)
    try:
        token = JwtToken.objects.get(user=user)
    except JwtToken.DoesNotExist:
        jwt_refresh_token = RefreshToken.for_user(user)
        token = JwtToken(user=user)
        token_serializer = JwtTokenSerializer(
            token,
            data={
                "refresh_token": str(jwt_refresh_token),
                "access_token": str(jwt_refresh_token.access_token),
            },
            partial=True,
        )
        if token_serializer.is_valid():
            token_serializer.save()
        token = token_serializer.instance

    outstanding_token = OutstandingToken.objects.filter(user=user).order_by(
        "-created_at"
    )[0]
    response_data = {
        "token": "{}".format(token.refresh_token),
        "expires_at": outstanding_token.expires_at,
    }
    return Response(response_data, status=status.HTTP_200_OK)


@api_view(["POST"])
@throttle_classes([ResendEmailThrottle])
@permission_classes((permissions.IsAuthenticated,))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def resend_email_confirmation(request):
    """
    Resends the confirmation email on user request.
    """
    user = request.user
    send_email_confirmation(request._request, user)
    return Response(status=status.HTTP_200_OK)


@api_view(["GET"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated, HasVerifiedEmail))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
@transaction.atomic
def refresh_auth_token(request):
    user = _lock_token_owner(request.user, request.auth)
    token = None
    try:
        token = JwtToken.objects.get(user=user)
        try:
            existing_token = RefreshToken(token.refresh_token)
            existing_token.blacklist()
            token.delete()
        except TokenError:
            # No need to blacklist when token is expired
            pass
    except JwtToken.DoesNotExist:
        token = JwtToken(user=user)

    jwt_refresh_token = RefreshToken.for_user(user)
    token_serializer = JwtTokenSerializer(
        token,
        data={
            "refresh_token": str(jwt_refresh_token),
            "access_token": str(jwt_refresh_token.access_token),
        },
        partial=True,
    )

    if token_serializer.is_valid():
        token_serializer.save()
        token = token_serializer.instance
        response_data = {"token": "{}".format(token.refresh_token)}
        return Response(response_data, status=status.HTTP_200_OK)

    return Response(response_data, status=status.HTTP_400_BAD_REQUEST)


@api_view(["POST"])
@throttle_classes([UserRateThrottle])
@permission_classes((permissions.IsAuthenticated,))
@authentication_classes((JWTAuthentication, ExpiringTokenAuthentication))
def update_email(request):
    """
    Allows an authenticated user to change their email address.
    Validates MX records, creates a new unverified EmailAddress, and
    sends a confirmation email. The old address stays until the new
    one is confirmed (handled by allauth).
    """
    serializer = UpdateEmailSerializer(
        data=request.data, context={"user": request.user}
    )
    if not serializer.is_valid():
        errors = serializer.errors
        first_error = next(iter(errors.values()))[0]
        return Response(
            {"error": str(first_error)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    serializer.save()
    new_email = serializer.validated_data["email"]
    send_email_confirmation(request._request, request.user, email=new_email)

    return Response(
        {
            "message": "A confirmation email has been sent to {}.".format(
                new_email
            )
        },
        status=status.HTTP_200_OK,
    )
