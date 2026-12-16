import hashlib

from django.conf import settings
from django.core.cache import caches
from rest_framework.throttling import SimpleRateThrottle


class _ThrottlingCacheMixin:
    """Use a dedicated cache backend in dev/test for reliable throttle tests."""

    if (settings.DEBUG is True) or (settings.TEST is True):
        cache = caches["throttling"]


class ResendEmailThrottle(_ThrottlingCacheMixin, SimpleRateThrottle):
    """
    Used to limit the requests to /accounts/user/resend_email_verification/
    to 3/hour.
    """

    scope = "resend_email"

    def get_cache_key(self, request, view):

        if request.user.is_authenticated:
            ident = request.user.pk
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class PasswordResetEmailThrottle(_ThrottlingCacheMixin, SimpleRateThrottle):
    """
    Limit password reset requests to 3/hour per target email address.
    """

    scope = "password_reset_email"

    def get_cache_key(self, request, view):
        email = (request.data.get("email") or "").strip().lower()
        if not email:
            return None
        # The address is whatever the client sent, and memcached refuses
        # keys with spaces or over 250 characters, so key on its digest.
        ident = hashlib.sha256(email.encode("utf-8")).hexdigest()
        return self.cache_format % {"scope": self.scope, "ident": ident}


class PasswordResetIPThrottle(_ThrottlingCacheMixin, SimpleRateThrottle):
    """
    Limit password reset requests to 10/hour per client IP address.
    """

    scope = "password_reset_ip"

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


class RegistrationIPThrottle(_ThrottlingCacheMixin, SimpleRateThrottle):
    """
    Limit sign-up requests to 20/hour per client IP address: enough for a
    class signing up together behind one address, far below a script.
    """

    scope = "registration_ip"

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }
