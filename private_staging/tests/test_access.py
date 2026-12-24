"""Exercise the private URL configuration using the ordinary Django test DB."""

import secrets
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from accounts.models import JwtToken
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache, caches
from django.test import Client, TestCase, override_settings
from rest_framework_expiring_authtoken.models import ExpiringToken

HOST = "staging.eval.ai"
ORIGIN = "https://" + HOST


def test_private_startup():
    """Load the actual settings and URLs outside the test app registry."""
    from private_staging.tests.test_runtime import environment

    for process in ("web", "migrate"):
        subprocess.run(
            [sys.executable, "-B", "-m", "private_staging.tests.boot"],
            cwd=Path(__file__).resolve().parents[2],
            env=environment(process),
            check=True,
            timeout=60,
        )


@override_settings(
    SETTINGS_MODULE="private_staging.settings",
    ROOT_URLCONF="private_staging.urls",
    ENVIRONMENT="staging",
    ALLOWED_HOSTS=["staging.eval.ai"],
    PRIVATE_AUTHORITY=HOST,
    DEBUG=False,
    SESSION_ENGINE="django.contrib.sessions.backends.cache",
    SESSION_COOKIE_NAME="__Host-evalai-staging",
    SESSION_COOKIE_AGE=900,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    CSRF_COOKIE_SECURE=True,
    EMAIL_BACKEND="django.core.mail.backends.dummy.EmailBackend",
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "private-staging-tests",
        }
    },
)
class PrivateAccessTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client(enforce_csrf_checks=True)
        self.password = secrets.token_urlsafe(20)
        self.user = User.objects.create_user(
            "participant", "participant@example.invalid", self.password
        )

    def state(self):
        return self.client.get(
            "/access/session", secure=True, HTTP_HOST=HOST
        ).json()

    def post(self, operation, fields, *, csrf=True, origin=ORIGIN):
        token = self.state()["csrf"] if csrf is True else csrf or ""
        return self.client.post(
            "/access/" + operation,
            urlencode(fields),
            content_type="application/x-www-form-urlencoded",
            secure=True,
            HTTP_HOST=HOST,
            HTTP_ORIGIN=origin,
            HTTP_REFERER=ORIGIN + "/",
            HTTP_X_CSRFTOKEN=token,
        ).status_code

    def credentials(self):
        return {"username": self.user.username, "password": self.password}

    def test_only_session_routes_and_health_are_available(self):
        for uri, status in [
            ("/api/health/", 200),
            ("/api/auth/login/", 404),
            ("/access/request", 404),
            ("/access/confirm", 404),
            ("/admin/", 404),
        ]:
            response = self.client.get(uri, secure=True, HTTP_HOST=HOST)
            self.assertEqual(response.status_code, status)

    def test_existing_account_keeps_password_and_tokens(self):
        previous = self.user.password
        token = ExpiringToken.objects.create(user=self.user)
        jwt = JwtToken.objects.create(user=self.user)
        self.assertFalse(self.state()["signedIn"])
        self.assertEqual(self.post("login", self.credentials()), 204)
        self.assertTrue(self.state()["signedIn"])
        self.assertEqual(self.post("logout", {"intent": "logout"}), 204)
        self.assertFalse(self.state()["signedIn"])
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, previous)
        self.assertTrue(ExpiringToken.objects.filter(pk=token.pk).exists())
        self.assertTrue(JwtToken.objects.filter(pk=jwt.pk).exists())

    def test_logout_checks_revocation_and_keeps_cookie_for_retry(self):
        self.assertEqual(self.post("login", self.credentials()), 204)
        token = self.state()["csrf"]
        name = settings.SESSION_COOKIE_NAME
        original = self.client.cookies[name].value
        second = Client()
        second.cookies[name] = original
        fields = {"intent": "logout"}
        backend = caches["default"]
        with patch.object(backend, "delete", return_value=None):
            self.assertEqual(self.post("logout", fields, csrf=token), 503)
        self.assertEqual(self.client.cookies[name].value, original)
        self.assertTrue(self.state()["signedIn"])
        self.assertEqual(self.post("logout", fields), 204)
        replay = second.get("/access/session", secure=True, HTTP_HOST=HOST)
        self.assertFalse(replay.json()["signedIn"])

    def test_cache_outage_does_not_discard_the_only_logout_handle(self):
        self.assertEqual(self.post("login", self.credentials()), 204)
        token = self.state()["csrf"]
        name = settings.SESSION_COOKIE_NAME
        original = self.client.cookies[name].value
        backend = caches["default"]
        with patch.object(backend, "get", return_value=None), patch.object(
            backend, "delete", return_value=None
        ), patch.object(backend, "add", return_value=0):
            response = self.client.get(
                "/access/session", secure=True, HTTP_HOST=HOST
            )
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(name, response.cookies)
            self.assertEqual(
                self.post("logout", {"intent": "logout"}, csrf=token), 503
            )
        self.assertEqual(self.client.cookies[name].value, original)
        self.assertTrue(self.state()["signedIn"])
        self.assertEqual(self.post("logout", {"intent": "logout"}), 204)

    def test_uses_usual_account_rules_without_new_api_tokens(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.assertEqual(self.post("login", self.credentials()), 204)
        self.assertTrue(self.state()["signedIn"])
        self.assertFalse(ExpiringToken.objects.filter(user=self.user).exists())
        self.assertFalse(JwtToken.objects.filter(user=self.user).exists())
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertFalse(self.state()["signedIn"])
        self.assertEqual(self.post("login", self.credentials()), 403)

    def test_password_and_csrf_are_required(self):
        fields = self.credentials()
        self.assertEqual(self.post("login", fields, csrf=False), 403)
        self.assertEqual(
            self.post("login", fields, origin="https://example.invalid"), 403
        )
        fields["password"] = secrets.token_urlsafe(20)
        self.assertEqual(self.post("login", fields), 403)
        self.assertFalse(self.state()["signedIn"])

    def test_repeated_login_attempts_are_throttled(self):
        fields = {"username": "missing", "password": self.password}
        for _ in range(6):
            self.assertEqual(self.post("login", fields), 403)
        self.assertEqual(self.post("login", fields), 429)
