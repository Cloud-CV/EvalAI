from secrets import token_urlsafe

from allauth.account.models import EmailAddress
from challenges.models import UserInvitation
from django.conf import settings
from django.core import mail

from .base import ChallengeCase


class InviteFlow(ChallengeCase):
    def send(self, email):
        self.client.force_authenticate(self.host)
        result = self.client.post(
            f"/api/challenges/{self.challenge.pk}/send-invitation/",
            {"emails": [email]},
            format="json",
        )
        self.assertEqual(result.status_code, 200, result.data)
        return UserInvitation.objects.get(email=email)

    def accept_url(self, invite):
        return f"/api/challenges/{invite.invitation_key}/accept-invitation/"

    def test_host_invite_and_registration_once(self):
        email = "new_user@example.test"
        self.challenge.title = "A <b>new</b> challenge"
        self.challenge.save()
        invitation = self.send(email)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(
            settings.NEXTWEB_ORIGIN + "/accept-invitation/",
            mail.outbox[0].body,
        )
        # A title that a host chose must not become markup in the email.
        self.assertIn("&lt;b&gt;", mail.outbox[0].alternatives[0][0])
        self.client.force_authenticate(None)
        path = self.accept_url(invitation)
        preview = self.client.get(path)
        self.assertTrue(preview.data["registration"])
        self.assertEqual(preview.data["challenge_title"], self.challenge.title)
        self.assertEqual(
            self.client.patch(path, {"password": "short"}).status_code, 400
        )
        secret = token_urlsafe(24)
        form = {"password": secret, "first_name": "Eva", "last_name": "Frost"}
        self.assertEqual(self.client.patch(path, form).status_code, 200)
        self.assertEqual(self.client.patch(path, form).status_code, 409)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, UserInvitation.ACCEPTED)
        self.assertTrue(invitation.user.check_password(secret))
        self.assertTrue(
            EmailAddress.objects.get(user=invitation.user).verified
        )

    def test_existing_account_accepts_as_its_owner_without_any_password_change(
        self,
    ):
        invite = self.send(self.member.email)
        self.client.force_authenticate(None)
        path = self.accept_url(invite)
        self.assertFalse(self.client.get(path).data["registration"])
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.patch(path, {}).status_code, 403)
        self.client.force_authenticate(self.member)
        self.assertEqual(
            self.client.patch(path, {"password": "unused"}).status_code, 400
        )
        original = self.member.password
        self.assertEqual(self.client.patch(path, {}).status_code, 200)
        self.member.refresh_from_db()
        self.assertEqual(original, self.member.password)

    def test_permissions_and_invalid_address(self):
        path = f"/api/challenges/{self.challenge.pk}/send-invitation/"
        self.assertEqual(
            self.client.post(
                path, {"emails": "other@example.test"}
            ).status_code,
            403,
        )
        self.client.force_authenticate(self.host)
        self.assertEqual(
            self.client.post(path, {"emails": "invalid"}).status_code, 400
        )
        self.assertFalse(UserInvitation.objects.exists())
        self.assertFalse(mail.outbox)
