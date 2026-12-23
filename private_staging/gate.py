"""Use EvalAI's standard password checks for a short-lived browser session."""

from accounts.authentication import lock_token_owner
from django.conf import settings
from django.contrib.auth import login
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.views.decorators.debug import sensitive_variables
from rest_framework.authtoken.serializers import AuthTokenSerializer
from rest_framework.exceptions import AuthenticationFailed


def stage_only():
    if (
        settings.SETTINGS_MODULE != "private_staging.settings"
        or settings.ENVIRONMENT != "staging"
        or settings.DEBUG
        or settings.PRIVATE_AUTHORITY != "staging.evalai.test:8443"
        or settings.SESSION_COOKIE_NAME != "__Host-evalai-staging"
        or not settings.SESSION_COOKIE_SECURE
        or not settings.SESSION_COOKIE_HTTPONLY
        or settings.SESSION_COOKIE_DOMAIN
        or settings.SESSION_COOKIE_PATH != "/"
        or settings.SESSION_ENGINE != "django.contrib.sessions.backends.cache"
        or not 0 < settings.SESSION_COOKIE_AGE <= 900
    ):
        raise PermissionDenied


@sensitive_variables()
def authenticate_session(request):
    # Use the same serializer and row-lock check as AccountTokenLogin.
    # A staging session never issues an API token.
    serializer = AuthTokenSerializer(
        data=request.POST, context={"request": request}
    )
    if not serializer.is_valid():
        raise PermissionDenied
    user = serializer.validated_data["user"]
    with transaction.atomic():
        try:
            current = lock_token_owner(user)
        except AuthenticationFailed:
            raise PermissionDenied from None
        request.session.flush()
        login(request, current, backend=user.backend)
        request.session.set_expiry(settings.SESSION_COOKIE_AGE)
