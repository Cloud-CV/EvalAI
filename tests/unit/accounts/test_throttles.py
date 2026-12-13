from unittest.mock import MagicMock

from accounts.throttles import (
    PasswordResetEmailThrottle,
    PasswordResetIPThrottle,
    ResendEmailThrottle,
)
from django.test import TestCase


class TestResendEmailThrottle(TestCase):
    def test_get_cache_key_else_statement(self):
        throttle = ResendEmailThrottle()
        request = MagicMock()
        request.user.is_authenticated = False
        request.META = {"REMOTE_ADDR": "192.168.1.1"}

        cache_key = throttle.get_cache_key(request, MagicMock())

        self.assertIn("throttle_resend_email", cache_key)
        self.assertIn("192.168.1.1", cache_key)

    def test_get_cache_key_else_statement_with_auth_user(self):
        throttle = ResendEmailThrottle()
        user = MagicMock()
        user.pk = 1
        request = MagicMock()
        request.user = user
        request.user.is_authenticated = True

        cache_key = throttle.get_cache_key(request, MagicMock())

        self.assertIn("throttle_resend_email", cache_key)
        self.assertIn("1", cache_key)


class TestPasswordResetEmailThrottle(TestCase):
    def _cache_key(self, email):
        request = MagicMock()
        request.data = {"email": email}
        return PasswordResetEmailThrottle().get_cache_key(request, MagicMock())

    def test_get_cache_key_normalizes_email(self):
        cache_key = self._cache_key("  User@Example.COM  ")

        self.assertIn("throttle_password_reset_email", cache_key)
        self.assertEqual(cache_key, self._cache_key("user@example.com"))
        self.assertNotEqual(cache_key, self._cache_key("other@example.com"))

    def test_get_cache_key_fits_memcached_whatever_the_client_sends(self):
        # The address is unvalidated input, and memcached refuses keys over
        # 250 characters or with spaces, raising instead of returning.
        for email in ("a b@example.com", "x" * 300 + "@example.com"):
            with self.subTest(email=email[:20]):
                cache_key = self._cache_key(email)

                self.assertLessEqual(len(cache_key), 200)
                self.assertNotRegex(cache_key, r"\s")

    def test_get_cache_key_returns_none_without_email(self):
        throttle = PasswordResetEmailThrottle()
        request = MagicMock()
        request.data = {}

        cache_key = throttle.get_cache_key(request, MagicMock())

        self.assertIsNone(cache_key)


class TestPasswordResetIPThrottle(TestCase):
    def test_get_cache_key_uses_client_ip(self):
        throttle = PasswordResetIPThrottle()
        request = MagicMock()
        request.META = {"REMOTE_ADDR": "10.0.0.1"}

        cache_key = throttle.get_cache_key(request, MagicMock())

        self.assertIn("throttle_password_reset_ip", cache_key)
        self.assertIn("10.0.0.1", cache_key)
