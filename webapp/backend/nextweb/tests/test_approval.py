"""From a private draft to a staff-approved challenge, without cloud resources."""

from unittest.mock import Mock, patch

from challenges.models import Challenge
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from jobs.models import Submission

from .base import ChallengeCase


class LocalApproval(ChallengeCase):
    def setUp(self):
        super().setUp()
        Challenge.objects.filter(pk=self.challenge.pk).update(
            published=False,
            approved_by_admin=False,
            is_approval_requested=False,
        )
        self.challenge.refresh_from_db()
        self.client.force_authenticate(self.host)
        self.path = self.url + "request-approval/"

    def finish(self, phase):
        result = self.submit(phase=phase)
        result.status = Submission.FINISHED
        result.save()

    def test_all_phases_required_and_each_recipient_gets_one_local_message(
        self,
    ):
        second = self.new_phase("Final")
        self.finish(self.phase)
        self.assertEqual(self.client.post(self.path, {}).status_code, 409)
        self.assertEqual(len(mail.outbox), 0)
        self.finish(second)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(self.path, {}).status_code, 200)
            self.assertEqual(self.client.post(self.path, {}).status_code, 409)
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.is_approval_requested)
        self.assertFalse(self.challenge.approved_by_admin)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, [self.host.email])
        self.assertIn(self.challenge.title, mail.outbox[0].body)
        self.assertIn(f"/{self.challenge.pk}/manage", mail.outbox[0].body)
        self.assertIn(
            reverse(
                "admin:challenges_challenge_change", args=[self.challenge.pk]
            ),
            mail.outbox[1].body,
        )

    @override_settings(
        NEXTWEB_LOCAL_EVALUATOR=False,
        APPROVAL_WEBHOOK_URL="https://approvals.example.invalid/webhook",
    )
    def test_a_server_tells_staff_and_lets_the_host_retry_a_failure(self):
        self.finish(self.phase)
        with patch("challenges.views.send_subscription_plans_email"), patch(
            "challenges.views.send_slack_notification"
        ) as notify:
            for reply, status in (
                (None, 406),
                (Mock(content=b"no_service"), 406),
                (Mock(content=b"ok"), 200),
            ):
                notify.return_value = reply
                result = self.client.post(self.path, {})
                self.assertEqual(result.status_code, status, result.data)
                self.challenge.refresh_from_db()
                self.assertEqual(
                    self.challenge.is_approval_requested, status == 200
                )
            self.assertEqual(self.client.post(self.path, {}).status_code, 409)
        self.assertEqual(notify.call_count, 3)
        self.assertEqual(len(mail.outbox), 0)

    def test_staff_approval_does_not_start_cloud_workers_or_implicitly_publish(
        self,
    ):
        self.finish(self.phase)
        self.assertEqual(self.client.post(self.path, {}).status_code, 200)
        admin = self.account("staff")
        admin.is_staff = True
        admin.is_superuser = True
        admin.save()
        self.client.force_login(admin)
        url = reverse("admin:challenges_challenge_changelist")
        with patch("challenges.aws_utils.start_workers") as remote:
            response = self.client.post(
                url,
                {
                    "action": "approve_local_requests",
                    "_selected_action": [self.challenge.pk],
                    "index": "0",
                    "select_across": "0",
                },
                format="multipart",
            )
            remote.assert_not_called()
        self.assertEqual(response.status_code, 302)
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.approved_by_admin)
        self.assertFalse(self.challenge.published)
        self.client.logout()
        self.assertFalse(
            self.client.get(
                "/api/challenges/challenge/all/approved/public"
            ).data["results"]
        )
