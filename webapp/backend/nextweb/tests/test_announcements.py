from django.core import mail
from django.test import override_settings
from participants.models import Participant

from .base import ChallengeCase


class Announcements(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.member.profile.receive_participated_challenge_updates = True
        self.member.profile.save()
        self.path = self.url + "announcements/"
        self.message = {
            "audience": "approved",
            "subject": "New deadline",
            "message": "Please check the final date.",
        }
        self.client.force_authenticate(self.host)

    def action(self, mode, **changes):
        return self.client.post(
            self.path, {**self.message, **changes, "mode": mode}, format="json"
        )

    def test_approved_pending_and_active_counts_use_real_members_and_deduplicate(
        self,
    ):
        self.assertEqual(self.action("preview").status_code, 200)
        self.assertEqual(self.action("preview").data["teams"], 0)
        self.assertEqual(
            self.action("preview", audience="pending").data["recipients"], 1
        )
        self.assertEqual(
            self.action("preview", audience="active").data["recipients"], 0
        )
        self.submit()
        self.assertEqual(
            self.action("preview", audience="active").data["recipients"], 1
        )
        Participant.objects.create(
            user=self.member, team=self.team, status=Participant.ACCEPTED
        )
        Participant.objects.create(
            user=self.stranger, team=self.team, status=Participant.PENDING
        )
        self.challenge.approved_participant_teams.add(self.team)
        draft = self.action("preview")
        self.assertEqual(draft.data["teams"], 1)
        self.assertEqual(draft.data["recipients"], 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.action("send").status_code, 409)
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.action("preview").status_code, 403)
        self.assertEqual(self.client.get(self.path).status_code, 403)

    def test_test_message_approval_deduplication_and_receipt(self):
        self.challenge.approved_participant_teams.add(self.team)
        preview = self.action("preview").data
        test = self.action("test", revision=preview["revision"])
        self.assertEqual(test.status_code, 200)
        self.assertEqual(mail.outbox[0].to, [self.host.email])
        self.assertEqual(
            self.action(
                "send", id=test.data["id"], subject="Changed"
            ).status_code,
            409,
        )
        for _ in range(2):
            sent = self.action("send", id=test.data["id"])
            self.assertEqual(sent.status_code, 200)
            self.assertEqual(sent.data["queued"], 1)
        from nextweb.announcements import deliver_one

        self.assertTrue(deliver_one())
        self.assertFalse(deliver_one())
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[-1].to, [self.member.email])
        receipt = self.client.get(self.path).data[0]
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(receipt["queued"], 0)

    def test_opt_out_before_processing_skips_the_recipient(self):
        self.challenge.approved_participant_teams.add(self.team)
        preview = self.action("preview").data
        trial = self.action("test", revision=preview["revision"])
        self.action("send", id=trial.data["id"])
        self.client.force_authenticate(self.member)
        url = "/api/next/notifications/"
        self.assertTrue(self.client.get(url).data["challenge_updates"])
        self.assertEqual(
            self.client.patch(
                url, {"challenge_updates": False}, format="json"
            ).status_code,
            200,
        )
        self.assertFalse(self.client.get(url).data["challenge_updates"])
        from nextweb.announcements import deliver_one

        self.assertTrue(deliver_one())
        self.assertEqual(len(mail.outbox), 1)
        self.client.force_authenticate(self.host)
        self.assertEqual(self.client.get(self.path).data[0]["skipped"], 1)

    def test_roster_change_requires_new_preview_and_bounces_are_skipped(self):
        self.challenge.approved_participant_teams.add(self.team)
        preview = self.action("preview").data
        self.member.profile.email_bounced = True
        self.member.profile.save()
        self.assertEqual(
            self.action("test", revision=preview["revision"]).status_code, 409
        )
        skipped = self.action("preview").data
        self.assertEqual(skipped["recipients"], 0)
        self.assertEqual(skipped["skipped_teams"], [self.team.team_name])

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend"
    )
    def test_local_announcement_does_not_use_external_transports(self):
        self.challenge.approved_participant_teams.add(self.team)
        preview = self.action("preview").data
        self.assertEqual(
            self.action("test", revision=preview["revision"]).status_code, 403
        )
