import secrets
import uuid

from allauth.account.models import EmailAddress
from challenges.models import Challenge, UserInvitation
from django.contrib.auth.models import User
from django.urls import reverse
from hosts.models import ChallengeHost, ChallengeHostTeam
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_expiring_authtoken.models import ExpiringToken


class InvitationAcceptanceTests(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="invitee",
            email="invitee@example.org",
            password=secrets.token_urlsafe(24),
            first_name="Owner",
        )
        self.primary = EmailAddress.objects.create(
            user=self.owner,
            email=self.owner.email,
            primary=True,
            verified=True,
        )
        self.host = User.objects.create_user(username="organizer")
        team = ChallengeHostTeam.objects.create(
            team_name="Organizers", created_by=self.host
        )
        self.invitation = UserInvitation.objects.create(
            user=self.owner,
            email=self.owner.email,
            invitation_key=str(uuid.uuid4()),
            status=UserInvitation.PENDING,
            challenge=Challenge.objects.create(title="Example", creator=team),
            invited_by=ChallengeHost.objects.create(
                user=self.host,
                team_name=team,
                status=ChallengeHost.ACCEPTED,
                permissions=ChallengeHost.ADMIN,
            ),
        )
        self.url = reverse(
            "challenges:accept_challenge_invitation",
            kwargs={
                "invitation_key": self.invitation.invitation_key,
            },
        )

    def assert_pending(self):
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, UserInvitation.PENDING)

    def test_invitation_cannot_replace_an_account_password(self):
        original = self.owner.password
        token = ExpiringToken.objects.create(user=self.owner)
        for actor in (None, self.host):
            self.client.force_authenticate(user=actor)
            response = self.client.patch(
                self.url,
                {
                    "password": secrets.token_urlsafe(24),
                    "first_name": "Updated",
                },
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.password, original)
            self.assertEqual(self.owner.first_name, "Owner")
            self.assertTrue(ExpiringToken.objects.filter(pk=token.pk).exists())
            self.assert_pending()

    def test_owner_accepts_without_editing_the_account(self):
        info = self.client.get(self.url)
        self.assertTrue(info.data["requires_login"])
        self.assertNotIn("email", info.data)
        self.assertNotIn("user_details", info.data)
        self.assertIn("no-store", info["Cache-Control"])
        original = self.owner.password
        token = ExpiringToken.objects.create(user=self.owner)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        response = self.client.patch(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.password, original)
        self.assertTrue(ExpiringToken.objects.filter(pk=token.pk).exists())
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, UserInvitation.ACCEPTED)
        self.assertEqual(
            self.client.patch(self.url, {}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_account_must_still_own_the_invited_address(self):
        self.client.force_authenticate(user=self.owner)
        for update in (
            {"primary": False},
            {"primary": True, "verified": False},
        ):
            EmailAddress.objects.filter(pk=self.primary.pk).update(**update)
            self.assertEqual(
                self.client.patch(self.url, {}).status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assert_pending()
        EmailAddress.objects.filter(pk=self.primary.pk).update(verified=True)
        User.objects.filter(pk=self.owner.pk).update(
            email="changed@example.org"
        )
        self.assertEqual(
            self.client.patch(self.url, {}).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assert_pending()

    def test_stale_authentication_cannot_accept_after_a_password_change(self):
        self.client.force_authenticate(user=self.owner)
        current = User.objects.get(pk=self.owner.pk)
        current.set_password(secrets.token_urlsafe(24))
        current.save(update_fields=["password"])
        self.assertEqual(
            self.client.patch(self.url, {}).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assert_pending()

    def test_new_invitee_can_register_only_once(self):
        invitee = User.objects.create(
            username="new@example.org",
            email="new@example.org",
        )
        address = EmailAddress.objects.create(
            user=invitee, email=invitee.email, primary=True, verified=False
        )
        self.invitation.user = invitee
        self.invitation.email = invitee.email
        self.invitation.save()
        response = self.client.get(self.url)
        self.assertFalse(response.data["requires_login"])
        self.assertEqual(response.data["email"], invitee.email)
        password = secrets.token_urlsafe(24)
        response = self.client.patch(
            self.url, {"password": password, "first_name": "New"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitee.refresh_from_db()
        address.refresh_from_db()
        self.assertTrue(invitee.check_password(password))
        self.assertEqual(invitee.first_name, "New")
        self.assertTrue(address.verified)
        response = self.client.patch(
            self.url, {"password": secrets.token_urlsafe(24)}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        invitee.refresh_from_db()
        self.assertTrue(invitee.check_password(password))

    def test_bad_key_is_not_echoed(self):
        self.invitation.delete()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn(self.invitation.invitation_key, str(response.data))
