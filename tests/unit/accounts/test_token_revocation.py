import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from accounts.models import JwtToken, Profile
from accounts.serializers import (
    CustomPasswordChangeSerializer,
    ProfileSerializer,
    UserDetailsSerializer,
)
from accounts.token_revocation import revoke_all_user_tokens
from allauth.account.adapter import get_adapter
from allauth.account.models import EmailAddress
from django.contrib.auth import SESSION_KEY, authenticate
from django.contrib.auth.hashers import PBKDF2SHA1PasswordHasher, make_password
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient, APITestCase
from rest_framework_expiring_authtoken.models import ExpiringToken
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)
from rest_framework_simplejwt.tokens import RefreshToken


class BaseAPITestClass(APITestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.original_password = secrets.token_urlsafe(24)
        self.new_password = secrets.token_urlsafe(24)

        self.user = User.objects.create_user(
            username="someuser",
            email="user@test.com",
            password=self.original_password,
        )

        EmailAddress.objects.create(
            user=self.user, email="user@test.com", primary=True, verified=True
        )

    def assert_credentials_rejected(self, api_key, *refresh_tokens):
        client = APIClient()
        for value in [
            f"Token {api_key}",
            *(f"Bearer {t}" for t in refresh_tokens),
        ]:
            client.credentials(HTTP_AUTHORIZATION=value)
            self.assertEqual(
                client.get(reverse_lazy("rest_user_details")).status_code, 401
            )


class RevokeAllUserTokensTest(BaseAPITestClass):
    def test_deactivation_rechecks_credentials_after_waiting_for_the_account(
        self,
    ):
        old_api = ExpiringToken.objects.create(user=self.user)
        old_refresh = RefreshToken.for_user(self.user)
        revoke_all_user_tokens(self.user)
        current = ExpiringToken.objects.create(user=self.user)
        for previous in (old_api, old_refresh):
            self.client.force_authenticate(user=self.user, token=previous)
            response = self.client.post(reverse_lazy("accounts:disable_user"))
            self.assertEqual(response.status_code, 401)
            self.user.refresh_from_db()
            self.assertTrue(self.user.is_active)
            self.assertTrue(
                ExpiringToken.objects.filter(
                    user=self.user, pk=current.pk
                ).exists()
            )

    def test_profile_update_advances_its_modification_time(self):
        before = timezone.now() - timedelta(days=1)
        Profile.objects.filter(user=self.user).update(modified_at=before)
        serializer = ProfileSerializer(
            self.user, data={"affiliation": "Research group"}, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        profile = Profile.objects.get(user=self.user)
        self.assertEqual(profile.affiliation, "Research group")
        self.assertGreater(profile.modified_at, before)

    def test_stale_profile_edit_preserves_replacement_credentials(self):
        serializer = ProfileSerializer(
            self.user, data={"first_name": "Updated"}, partial=True
        )
        serializer.is_valid(raise_exception=True)
        current = User.objects.get(pk=self.user.pk)
        current.set_password(secrets.token_urlsafe(24))
        current.save(update_fields=["password"])
        token = ExpiringToken.objects.create(user=current)
        serializer.save()
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Updated")
        self.assertTrue(self.user.password == current.password)
        self.assertTrue(ExpiringToken.objects.filter(pk=token.pk).exists())

    def test_user_details_do_not_serialize_credentials(self):
        self.assertNotIn(
            "password", list(UserDetailsSerializer(self.user).data)
        )

    def test_login_preserves_existing_token_and_rotates_expired_token(self):
        token = ExpiringToken.objects.create(user=self.user)
        login = reverse_lazy("obtain_expiring_auth_token")
        data = {
            "username": self.user.username,
            "password": self.original_password,
        }
        self.assertEqual(
            self.client.post(login, data).data["token"], token.key
        )
        ExpiringToken.objects.filter(pk=token.pk).update(
            created=timezone.now() - timedelta(days=400)
        )
        self.assertNotEqual(
            self.client.post(login, data).data["token"], token.key
        )
        self.assertFalse(ExpiringToken.objects.filter(pk=token.pk).exists())

    def test_replaced_tokens_cannot_be_used_by_in_flight_requests(self):
        api = ExpiringToken.objects.create(user=self.user)
        refresh = RefreshToken.for_user(self.user)
        revoke_all_user_tokens(self.user)
        for previous in (api, refresh):
            self.client.force_authenticate(user=self.user, token=previous)
            self.assertEqual(
                self.client.get(
                    reverse_lazy("accounts:refresh_auth_token")
                ).status_code,
                401,
            )
        self.assertFalse(JwtToken.objects.filter(user=self.user).exists())

    def test_refresh_rechecks_expiry_after_waiting_for_the_user_lock(self):
        refresh = RefreshToken.for_user(self.user)
        self.client.force_authenticate(self.user, refresh)
        # Authentication succeeded earlier. The account lock is acquired
        # after the credential has expired.
        with patch(
            "django.utils.timezone.now",
            return_value=refresh.current_time + timedelta(days=400),
        ):
            response = self.client.get(
                reverse_lazy("accounts:refresh_auth_token")
            )
        self.assertEqual(response.status_code, 401)
        self.assertFalse(JwtToken.objects.filter(user=self.user).exists())

    def test_completed_password_change_blocks_in_flight_token_issuance(self):
        changed = User.objects.get(pk=self.user.pk)
        changed.set_password(self.new_password)
        changed.save(update_fields=["password"])
        # The first request finished validating with the earlier user state.
        with patch(
            "rest_framework.authtoken.serializers.authenticate",
            return_value=self.user,
        ):
            response = self.client.post(
                reverse_lazy("obtain_expiring_auth_token"),
                {
                    "username": self.user.username,
                    "password": self.original_password,
                },
            )
        self.assertEqual(response.status_code, 401)
        self.client.force_authenticate(user=self.user)
        for name in ("get_auth_token", "refresh_auth_token"):
            response = self.client.get(reverse_lazy(f"accounts:{name}"))
            self.assertEqual(response.status_code, 401)
        self.assertFalse(ExpiringToken.objects.filter(user=changed).exists())
        self.assertFalse(
            OutstandingToken.objects.filter(user=changed).exists()
        )

    def test_new_login_after_change_issues_a_fresh_token(self):
        previous = ExpiringToken.objects.create(user=self.user)
        self.user.set_password(self.new_password)
        self.user.save(update_fields=["password"])
        response = self.client.post(
            reverse_lazy("obtain_expiring_auth_token"),
            {
                "username": self.user.username,
                "password": self.new_password,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(previous.key, response.data["token"])
        self.assertTrue(
            ExpiringToken.objects.filter(
                user=self.user, key=response.data["token"]
            ).exists()
        )

    def test_repeated_revocation_keeps_one_blacklist_record_per_token(self):
        first = RefreshToken.for_user(self.user)
        first.blacklist()
        RefreshToken.for_user(self.user)
        revoke_all_user_tokens(self.user)
        revoke_all_user_tokens(self.user)
        self.assertEqual(
            BlacklistedToken.objects.filter(token__user=self.user).count(), 2
        )

    def test_deactivation_and_reactivation_do_not_restore_old_credentials(
        self,
    ):
        token = ExpiringToken.objects.create(user=self.user)
        refresh = RefreshToken.for_user(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        response = self.client.post(reverse_lazy("accounts:disable_user"))
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        self.assert_credentials_rejected(token.key, refresh)

    def test_other_password_writers_and_partial_deactivations_revoke(self):
        for field in ("password", "is_active"):
            token = ExpiringToken.objects.create(user=self.user)
            refresh = RefreshToken.for_user(self.user)
            if field == "password":
                self.user.set_password(self.new_password)
            else:
                self.user.is_active = False
            self.user.save(update_fields=[field])
            self.assertFalse(
                ExpiringToken.objects.filter(pk=token.pk).exists()
            )
            with self.assertRaises(TokenError):
                RefreshToken(str(refresh))

    def test_ordinary_user_save_does_not_revoke(self):
        token = ExpiringToken.objects.create(user=self.user)
        refresh = RefreshToken.for_user(self.user)
        self.user.first_name = "New"
        self.user.save()
        self.assertTrue(ExpiringToken.objects.filter(pk=token.pk).exists())
        RefreshToken(str(refresh))

    def test_revoke_all_user_tokens_deletes_api_token(self):
        api_token = ExpiringToken.objects.create(user=self.user)

        revoke_all_user_tokens(self.user)

        self.assertFalse(
            ExpiringToken.objects.filter(pk=api_token.pk).exists()
        )

    def test_revoke_all_user_tokens_blacklists_jwt_and_deletes_record(self):
        refresh = RefreshToken.for_user(self.user)
        jwt_token = JwtToken.objects.create(
            user=self.user,
            refresh_token=str(refresh),
            access_token=str(refresh.access_token),
        )
        outstanding_token = OutstandingToken.objects.filter(
            user=self.user
        ).latest("created_at")

        revoke_all_user_tokens(self.user)

        self.assertFalse(JwtToken.objects.filter(pk=jwt_token.pk).exists())
        self.assertTrue(
            BlacklistedToken.objects.filter(token=outstanding_token).exists()
        )
        with self.assertRaises(TokenError):
            RefreshToken(str(refresh))


@override_settings(
    PASSWORD_HASHERS=[
        "django.contrib.auth.hashers.PBKDF2PasswordHasher",
        "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    ]
)
class PasswordUpgradeTest(TransactionTestCase):
    def setUp(self):
        self.value = secrets.token_urlsafe(24)
        self.user = User.objects.create(
            username="upgrade",
            password=make_password(self.value, hasher="pbkdf2_sha1"),
        )
        self.token = ExpiringToken.objects.create(user=self.user)

    def test_login_upgrades_the_hash_without_revoking_existing_access(self):
        signed_in = authenticate(
            username=self.user.username, password=self.value
        )
        self.user.refresh_from_db()
        self.assertEqual(signed_in.pk, self.user.pk)
        self.assertTrue(self.user.password.startswith("pbkdf2_sha256$"))
        self.assertTrue(signed_in.password == self.user.password)
        self.assertTrue(
            ExpiringToken.objects.filter(pk=self.token.pk).exists()
        )

    def test_password_validation_is_read_only_for_legacy_hashes(self):
        original = self.user.password
        serializer = CustomPasswordChangeSerializer(
            context={"request": SimpleNamespace(user=self.user)}
        )
        serializer.validate_old_password(self.value)
        self.user.refresh_from_db()
        self.assertTrue(self.user.password == original)
        self.assertTrue(
            ExpiringToken.objects.filter(pk=self.token.pk).exists()
        )

    def test_inactive_user_cannot_sign_in_after_a_hash_upgrade(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertIsNone(
            authenticate(username=self.user.username, password=self.value)
        )

    def assert_reset_wins(self, username):
        verify = PBKDF2SHA1PasswordHasher.verify
        replacement = secrets.token_urlsafe(24)

        def finish_reset(hasher, value, encoded):
            valid = verify(hasher, value, encoded)
            get_adapter().set_password(self.user, replacement)
            self.current = ExpiringToken.objects.create(user=self.user)
            self.refresh = RefreshToken.for_user(self.user)
            return valid

        with patch.object(PBKDF2SHA1PasswordHasher, "verify", finish_reset):
            result = authenticate(username=username, password=self.value)
        self.assertIsNone(result)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(replacement))
        self.assertTrue(
            ExpiringToken.objects.filter(pk=self.current.pk).exists()
        )
        self.refresh.check_blacklist()

    def test_django_upgrade_cannot_undo_a_concurrent_reset(self):
        self.assert_reset_wins(self.user.username)

    def test_allauth_upgrade_cannot_undo_a_concurrent_reset(self):
        self.assert_reset_wins(self.user.username.upper())


class OtherPasswordWritersTest(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "account", password=secrets.token_urlsafe(24)
        )
        self.original = self.user.password
        self.token = ExpiringToken.objects.create(user=self.user)
        self.replacement = secrets.token_urlsafe(24)

    def assert_failed_save_preserves_account(self, change):
        with patch(
            "accounts.token_revocation.BlacklistedToken.objects.bulk_create",
            side_effect=DatabaseError,
        ), self.assertRaises(DatabaseError):
            change()
        self.user.refresh_from_db()
        self.assertTrue(self.user.password == self.original)
        self.assertTrue(
            ExpiringToken.objects.filter(pk=self.token.pk).exists()
        )

    def test_admin_password_failure_rolls_back(self):
        staff = User.objects.create_superuser(
            "operator", "operator@example.invalid", secrets.token_urlsafe(24)
        )
        self.client.force_login(staff)
        url = reverse_lazy(
            "admin:auth_user_password_change", args=[self.user.pk]
        )
        data = {"password1": self.replacement, "password2": self.replacement}
        self.assert_failed_save_preserves_account(
            lambda: self.client.post(url, data)
        )

    def test_account_adapter_password_failure_rolls_back(self):
        self.assert_failed_save_preserves_account(
            lambda: get_adapter().set_password(self.user, self.replacement)
        )

    def test_allauth_rejects_a_password_validated_before_another_change(self):
        current = User.objects.get(pk=self.user.pk)
        current.set_password(secrets.token_urlsafe(24))
        current.save(update_fields=["password"])
        replacement = ExpiringToken.objects.create(user=current)
        with self.assertRaises(PermissionDenied):
            get_adapter().set_password(self.user, self.replacement)
        self.user.refresh_from_db()
        self.assertTrue(self.user.password == current.password)
        self.assertTrue(
            ExpiringToken.objects.filter(pk=replacement.pk).exists()
        )

    def test_password_writer_waits_for_the_current_user_row(self):
        def update_on_another_connection():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '500ms'")
                    get_adapter().set_password(self.user, self.replacement)
            except DatabaseError as exc:
                return exc.__cause__.pgcode
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=self.user.pk)
                result = executor.submit(update_on_another_connection)
                self.assertEqual(result.result(timeout=10), "55P03")
        self.user.refresh_from_db()
        self.assertTrue(self.user.password == self.original)
        self.assertTrue(
            ExpiringToken.objects.filter(pk=self.token.pk).exists()
        )

    def test_failed_revocation_prevents_an_automatic_hash_upgrade(self):
        with self.settings(
            PASSWORD_HASHERS=[
                "django.contrib.auth.hashers.PBKDF2PasswordHasher",
                "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
            ]
        ):
            value = secrets.token_urlsafe(24)
            self.original = make_password(value, hasher="pbkdf2_sha1")
            User.objects.filter(pk=self.user.pk).update(password=self.original)
            self.user.refresh_from_db()
            self.assert_failed_save_preserves_account(
                lambda: self.user.check_password(value)
            )

    def change_from_command(self):
        with patch("getpass.getpass", return_value=self.replacement):
            call_command(
                "changepassword", self.user.username, stdout=StringIO()
            )

    def test_command_failure_rolls_back(self):
        self.assert_failed_save_preserves_account(self.change_from_command)

    def test_command_success_retires_previous_access(self):
        self.change_from_command()
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.replacement))
        self.assertFalse(
            ExpiringToken.objects.filter(pk=self.token.pk).exists()
        )


class PasswordChangeTokenRevocationTest(BaseAPITestClass):
    url = reverse_lazy("rest_password_change")

    def setUp(self):
        super().setUp()
        self.api_token = ExpiringToken.objects.create(user=self.user)
        self.client.credentials(
            HTTP_AUTHORIZATION="Token {}".format(self.api_token.key)
        )

    def test_password_change_revokes_existing_api_token(self):
        session = APIClient()
        session.force_login(self.user)
        self.assertIn(SESSION_KEY, session.session)
        first = RefreshToken.for_user(self.user)
        second = RefreshToken.for_user(self.user)
        someone = User.objects.create_user(
            username="another", email="other@example.test"
        )
        other = RefreshToken.for_user(someone)
        browser = APIClient()
        browser.credentials(HTTP_AUTHORIZATION=f"Bearer {first}")
        self.assertEqual(
            browser.get(reverse_lazy("rest_user_details")).status_code, 200
        )
        response = self.client.post(
            self.url,
            {
                "old_password": self.original_password,
                "new_password1": self.new_password,
                "new_password2": self.new_password,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(
            ExpiringToken.objects.filter(pk=self.api_token.pk).exists()
        )
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.new_password))
        self.assert_credentials_rejected(self.api_token.key, first, second)
        RefreshToken(str(other))
        session.get(reverse_lazy("admin:index"))
        self.assertNotIn(SESSION_KEY, session.session)

    def test_stale_password_change_cannot_overwrite_a_completed_change(self):
        serializer = CustomPasswordChangeSerializer(
            context={"request": SimpleNamespace(user=self.user)},
            data={
                "old_password": self.original_password,
                "new_password1": self.new_password,
                "new_password2": self.new_password,
            },
        )
        serializer.is_valid(raise_exception=True)
        current = User.objects.get(pk=self.user.pk)
        completed_password = secrets.token_urlsafe(24)
        current.set_password(completed_password)
        current.save(update_fields=["password"])
        with self.assertRaises(ValidationError):
            serializer.save()
        current.refresh_from_db()
        self.assertTrue(current.check_password(completed_password))

    def test_wrong_old_password_keeps_existing_access(self):
        refresh = RefreshToken.for_user(self.user)
        response = self.client.post(
            self.url,
            {
                "old_password": secrets.token_urlsafe(24),
                "new_password1": self.new_password,
                "new_password2": self.new_password,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            self.client.get(reverse_lazy("rest_user_details")).status_code, 200
        )
        RefreshToken(str(refresh))

    def test_failed_revocation_rolls_back_the_password_and_token_deletion(
        self,
    ):
        refresh = RefreshToken.for_user(self.user)
        with patch.object(
            JwtToken.objects, "filter", side_effect=DatabaseError
        ), self.assertRaises(DatabaseError):
            self.client.post(
                self.url,
                {
                    "old_password": self.original_password,
                    "new_password1": self.new_password,
                    "new_password2": self.new_password,
                },
            )
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.original_password))
        self.assertTrue(ExpiringToken.objects.filter(user=self.user).exists())
        RefreshToken(str(refresh))

    def test_password_change_revokes_jwt_credentials(self):
        refresh = RefreshToken.for_user(self.user)
        JwtToken.objects.create(
            user=self.user,
            refresh_token=str(refresh),
            access_token=str(refresh.access_token),
        )
        outstanding_token = OutstandingToken.objects.filter(
            user=self.user
        ).latest("created_at")

        response = self.client.post(
            self.url,
            {
                "old_password": self.original_password,
                "new_password1": self.new_password,
                "new_password2": self.new_password,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(JwtToken.objects.filter(user=self.user).exists())
        self.assertTrue(
            BlacklistedToken.objects.filter(token=outstanding_token).exists()
        )


class PasswordResetConfirmTokenRevocationTest(BaseAPITestClass):
    url = reverse_lazy("rest_password_reset_confirm")

    def setUp(self):
        super().setUp()
        self.api_token = ExpiringToken.objects.create(user=self.user)
        self.uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        self.token = default_token_generator.make_token(self.user)

    def test_password_reset_confirm_revokes_existing_credentials(self):
        refresh = RefreshToken.for_user(self.user)
        JwtToken.objects.create(
            user=self.user,
            refresh_token=str(refresh),
            access_token=str(refresh.access_token),
        )
        outstanding_token = OutstandingToken.objects.filter(
            user=self.user
        ).latest("created_at")

        response = self.client.post(
            self.url,
            {
                "uid": self.uid,
                "token": self.token,
                "new_password1": self.new_password,
                "new_password2": self.new_password,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(
            ExpiringToken.objects.filter(pk=self.api_token.pk).exists()
        )
        self.assertFalse(JwtToken.objects.filter(user=self.user).exists())
        self.assertTrue(
            BlacklistedToken.objects.filter(token=outstanding_token).exists()
        )
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.new_password))
        self.assert_credentials_rejected(self.api_token.key, refresh)

    def test_invalid_confirmation_does_not_retire_active_credentials(self):
        refresh = RefreshToken.for_user(self.user)
        response = self.client.post(
            self.url,
            {
                "uid": self.uid,
                "token": "invalid",
                "new_password1": self.new_password,
                "new_password2": self.new_password,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(ExpiringToken.objects.filter(user=self.user).exists())
        RefreshToken(str(refresh))
