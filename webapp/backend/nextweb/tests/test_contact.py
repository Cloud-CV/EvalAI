from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from web.models import Contact

from .base import ChallengeCase


class ContactTest(ChallengeCase):
    def test_signed_in_identity_is_from_the_session_and_mail_is_captured(self):
        response = self.client.post(
            "/api/next/contact/",
            {
                "name": "Other",
                "email": "stranger@example.com",
                "message": "Support question",
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Contact.objects.get().email, self.member.email)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(NEXTWEB_LOCAL_EVALUATOR=False, DEBUG=False)
    def test_on_a_server_the_team_also_sees_the_account_identity(self):
        with patch("web.views.send_slack_notification") as notice:
            response = self.client.post(
                "/api/next/contact/",
                {
                    "name": "Other",
                    "email": "stranger@example.com",
                    "message": "Support question",
                },
            )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Contact.objects.get().email, self.member.email)
        fields = notice.call_args.kwargs["message"]["fields"]
        self.assertEqual(
            [field["value"] for field in fields],
            [self.member.username, self.member.email, "Support question"],
        )

    def test_guest_validation_does_not_send_invalid_messages(self):
        self.client.force_authenticate(None)
        response = self.client.post("/api/next/contact/", {"email": "bad"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Contact.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    # Reading challenge data must not consume the contact form's quota.
    def test_contact_budget_is_independent_and_still_rejects_excess_posts(
        self,
    ):
        self.client.force_authenticate(None)
        ip = {"REMOTE_ADDR": "192.0.2.33"}
        for _ in range(14):
            self.assertEqual(
                self.client.get(self.url + "schedule/", **ip).status_code, 200
            )
        for _ in range(12):
            self.assertEqual(
                self.client.post(
                    "/api/next/contact/", {"email": "bad"}, **ip
                ).status_code,
                400,
            )
        self.assertEqual(
            self.client.post(
                "/api/next/contact/", {"email": "bad"}, **ip
            ).status_code,
            429,
        )
        self.assertEqual(
            self.client.get(self.url + "schedule/", **ip).status_code, 200
        )
