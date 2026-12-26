from pathlib import Path

from challenges.models import Challenge, ChallengePhase, ChallengePhaseSplit
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile

from .base import ChallengeCase


class CreateTest(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.endpoint = f"/api/next/teams/{self.organizer.pk}/create/"
        self.form = {
            "title": "Example challenge",
            "start_date": self.start.isoformat(),
            "end_date": self.end.isoformat(),
            "domain": "CV",
        }

    def test_create_requires_an_accepted_member_of_that_host_team(self):
        self.assertEqual(
            self.client.post(self.endpoint, self.form).status_code, 403
        )
        self.client.force_authenticate(self.host)
        response = self.client.post(
            self.endpoint, {**self.form, "approved_by_admin": True}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Challenge.objects.count(), 1)

    def test_new_challenge_has_a_working_private_baseline_and_two_phases(self):
        self.client.force_authenticate(self.host)
        result = self.client.post(self.endpoint, self.form)
        self.assertEqual(result.status_code, 201, result.data)
        created = Challenge.objects.get(pk=result.data["id"])
        self.assertFalse(created.published or created.approved_by_admin)
        self.assertTrue(
            created.participant_teams.filter(created_by=self.host).exists()
        )
        self.assertEqual(
            ChallengePhaseSplit.objects.filter(
                challenge_phase__challenge=created
            ).count(),
            2,
        )
        self.assertTrue(created.queue)

    def test_use_the_original_multiphase_zip_and_evalai_validator(self):
        self.client.force_authenticate(self.host)
        filename = (
            Path(settings.BASE_DIR) / "examples/example4/test_zip_file.zip"
        )
        data = filename.read_bytes()

        def submit(mode):
            return self.client.post(
                self.endpoint,
                {
                    "zip_configuration": SimpleUploadedFile(
                        "config.zip", data
                    ),
                    "mode": mode,
                },
                format="multipart",
            )

        preview = submit("validate")
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["phases"], 2)
        self.assertEqual(Challenge.objects.count(), 1)
        result = submit("create")
        self.assertEqual(result.status_code, 201, result.data)
        created = Challenge.objects.get(pk=result.data["id"])
        self.assertFalse(created.published or created.approved_by_admin)
        self.assertEqual(
            ChallengePhase.objects.filter(challenge=created).count(), 2
        )
        self.assertEqual(
            ChallengePhaseSplit.objects.filter(
                challenge_phase__challenge=created
            ).count(),
            4,
        )
        self.assertTrue(created.evaluation_script)

    def test_invalid_config_keeps_existing_challenges_intact(self):
        self.client.force_authenticate(self.host)
        response = self.client.post(
            self.endpoint,
            {
                "zip_configuration": SimpleUploadedFile(
                    "config.zip", b"invalid"
                ),
                "mode": "create",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Challenge.objects.count(), 1)
