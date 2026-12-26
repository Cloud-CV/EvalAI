"""Real mail and authentication contracts used by the migrated web app."""

import re
from secrets import token_urlsafe

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from rest_framework.test import APITestCase


class AccountFlow(APITestCase):
    def post(self, path, data):
        return self.client.post("/api/" + path, data, format="json")

    def link(self, pattern):
        link = re.search(
            re.escape(settings.NEXTWEB_ORIGIN) + "/auth/api/" + pattern,
            mail.outbox[-1].body,
        )
        self.assertIsNotNone(link, "Expected an email link to the web app")
        return link.groups()

    def assertThemed(self, subject, username):
        """Both versions have the same link, and the logo is inside the email."""
        message = mail.outbox[-1]
        self.assertEqual(message.subject, subject)
        ((page, kind),) = message.alternatives
        self.assertEqual(kind, "text/html")
        self.assertIn(f"Hi {username},", page)
        link = re.search(r"http\S+/auth/api/\S+", message.body).group()
        self.assertEqual(page.count(f'href="{link}"'), 2)
        parts = message.message()
        self.assertEqual(parts.get_content_type(), "multipart/related")
        self.assertIn("<evalai-logo>", parts.as_string())
        self.assertIn("cid:evalai-logo", page)

    def test_create_verify_recover_and_change_password(self):
        email = "new-member@example.test"
        old = token_urlsafe(16)
        new = token_urlsafe(16)
        result = self.post(
            "auth/registration/",
            {
                "email": email,
                "username": "sunset",
                "password1": old,
                "password2": old,
            },
        )
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(len(mail.outbox), 1)
        self.assertThemed("Confirm your email address for EvalAI", "sunset")
        (key,) = self.link(
            r"auth/registration/account-confirm-email/([A-Za-z0-9_:-]+)"
        )
        logged = self.post(
            "auth/login/", {"username": "sunset", "password": old}
        )
        self.assertEqual(logged.status_code, 200)
        self.client.credentials(
            HTTP_AUTHORIZATION="Token " + logged.data["token"]
        )
        self.assertFalse(
            self.client.get("/api/next/verified/").data["verified"]
        )
        self.assertEqual(
            self.post(
                "auth/registration/verify-email/", {"key": key}
            ).status_code,
            200,
        )
        self.assertTrue(
            self.client.get("/api/next/verified/").data["verified"]
        )
        cli = self.client.get("/api/accounts/user/get_auth_token")
        self.assertEqual(cli.status_code, 200)
        self.client.credentials()
        result = self.post("auth/password/reset/", {"email": email})
        unknown = self.post(
            "auth/password/reset/", {"email": "other@example.test"}
        )
        self.assertEqual(result.data, unknown.data)
        self.assertEqual(len(mail.outbox), 2)
        self.assertThemed("Reset your EvalAI password", "sunset")
        uid, token = self.link(r"password/reset/confirm/([\w-]+)/([\w-]+)")
        payload = {
            "uid": uid,
            "token": token,
            "new_password1": new,
            "new_password2": new,
        }
        self.assertEqual(
            self.post("auth/password/reset/confirm/", payload).status_code, 200
        )
        self.assertEqual(
            self.post("auth/password/reset/confirm/", payload).status_code, 400
        )
        self.assertTrue(User.objects.get(email=email).check_password(new))
        for scheme, token in (
            ("Token", logged.data["token"]),
            ("Bearer", cli.data["token"]),
        ):
            self.client.credentials(HTTP_AUTHORIZATION=scheme + " " + token)
            self.assertEqual(
                self.client.get("/api/auth/user/").status_code, 401
            )

    # A verified replacement must become primary before it can recover the account.
    def test_address_is_replaced_only_after_verification(self):
        from allauth.account.models import EmailAddress

        email = "first@example.test"
        user = User.objects.create_user(
            username="email-test", email=email, password=token_urlsafe(20)
        )
        EmailAddress.objects.create(
            user=user, email=email, primary=True, verified=True
        )
        self.client.force_authenticate(user)
        result = self.post(
            "accounts/user/update_email/", {"email": "second@example.test"}
        )
        self.assertEqual(result.status_code, 200, result.data)
        user.refresh_from_db()
        self.assertEqual(user.email, email)
        (key,) = self.link(
            r"auth/registration/account-confirm-email/([A-Za-z0-9_:-]+)"
        )
        self.assertEqual(
            self.post(
                "auth/registration/verify-email/", {"key": key}
            ).status_code,
            200,
        )
        user.refresh_from_db()
        self.assertEqual(user.email, "second@example.test")
        self.assertTrue(
            EmailAddress.objects.filter(
                user=user, email=user.email, verified=True, primary=True
            ).exists()
        )
        self.assertFalse(
            EmailAddress.objects.filter(
                user=user, email=email, verified=True
            ).exists()
        )

    def test_changing_password_expires_all_web_tokens_and_rejects_wrong_current_password(
        self,
    ):
        old, new = token_urlsafe(20), token_urlsafe(20)
        user = User.objects.create_user(
            username="test-user", email="user@example.test", password=old
        )
        login = self.post(
            "auth/login/", {"username": user.username, "password": old}
        )
        self.client.credentials(
            HTTP_AUTHORIZATION="Token " + login.data["token"]
        )
        payload = {
            "new_password1": new,
            "new_password2": new,
            "old_password": "wrong",
        }
        self.assertEqual(
            self.post("auth/password/change/", payload).status_code, 400
        )
        self.assertEqual(
            self.post(
                "auth/password/change/", dict(payload, old_password=old)
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/auth/user/").status_code, 401)

    # Sign-in must not allow unbounded invalid requests or disclose account existence.
    def test_failed_login_rate_limit(self):
        who = "limited-user"
        User.objects.create_user(
            username=who,
            email="limit@example.test",
            password=token_urlsafe(20),
        )
        for _ in range(5):
            result = self.post(
                "auth/login/", {"username": who, "password": "not-my-password"}
            )
            self.assertEqual(result.status_code, 400)
        limited = self.post(
            "auth/login/", {"username": who, "password": "not-my-password"}
        )
        self.assertEqual(limited.status_code, 429)
        self.assertIn("Retry-After", limited)
        # An unknown account gets the same answer as a wrong password.
        for unknown in ("nobody", "nobody@example.test"):
            answer = self.post(
                "auth/login/", {"username": unknown, "password": "x"}
            )
            self.assertEqual(answer.status_code, 400)
            self.assertEqual(answer.data, result.data)

    def test_resend_addresses_pending_change_instead_of_verified_email(self):
        from allauth.account.models import EmailAddress

        email = "started@example.test"
        user = User.objects.create_user(
            username="resend-test", email=email, password=token_urlsafe(20)
        )
        EmailAddress.objects.create(
            user=user, email=email, primary=True, verified=True
        )
        self.client.force_authenticate(user)
        payload = {"email": "new@example.test"}
        self.assertEqual(
            self.post("accounts/user/update_email/", payload).status_code, 200
        )
        info = self.client.get("/api/next/verified/")
        self.assertEqual(
            info.data, {"verified": True, "pending_email": payload["email"]}
        )
        mail.outbox.clear()
        self.assertEqual(
            self.post(
                "accounts/user/resend_email_verification/", {}
            ).status_code,
            200,
        )
        self.assertEqual(mail.outbox[0].to, [payload["email"]])
