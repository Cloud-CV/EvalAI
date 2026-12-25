from datetime import timedelta

from accounts.models import JwtToken
from accounts.saved_token import get_working_token
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse_lazy
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken


class SavedTokenTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="host", email="host@test.com", password="password"
        )
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, primary=True, verified=True
        )

    def save_token(self, refresh_token):
        return JwtToken.objects.create(
            user=self.user,
            refresh_token=str(refresh_token),
            access_token=str(refresh_token),
        )

    def assert_works(self, token):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        response = client.get(reverse_lazy("accounts:get_auth_token"))
        self.assertEqual(response.status_code, 200)
        return response.data["token"]

    def test_working_token_is_kept(self):
        saved = self.save_token(RefreshToken.for_user(self.user))

        token = get_working_token(self.user)

        self.assertEqual(token.pk, saved.pk)
        self.assertEqual(token.refresh_token, saved.refresh_token)

    def test_missing_token_is_created(self):
        self.assert_works(get_working_token(self.user).refresh_token)

    def test_token_signed_with_an_old_key_is_replaced(self):
        header, payload, signature = str(
            RefreshToken.for_user(self.user)
        ).split(".")
        saved = self.save_token(f"{header}.{payload}.{signature[::-1]}")

        token = get_working_token(self.user)

        self.assertEqual(token.pk, saved.pk)
        self.assertNotEqual(token.refresh_token, saved.refresh_token)
        self.assertEqual(
            self.assert_works(token.refresh_token), token.refresh_token
        )
        saved.refresh_from_db()
        self.assertEqual(saved.refresh_token, token.refresh_token)

    def test_expired_token_is_replaced(self):
        expired = RefreshToken.for_user(self.user)
        expired.set_exp(lifetime=-timedelta(days=1))
        self.save_token(expired)

        self.assert_works(get_working_token(self.user).refresh_token)

    def test_profile_page_shows_a_token_that_works(self):
        self.save_token("signed.with-an-old.key")
        client = APIClient()
        client.force_authenticate(user=self.user)

        response = client.get(reverse_lazy("accounts:get_auth_token"))

        self.assertEqual(response.status_code, 200)
        self.assert_works(response.data["token"])
