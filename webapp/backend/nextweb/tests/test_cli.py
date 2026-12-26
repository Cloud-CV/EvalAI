from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from jobs.models import Submission
from rest_framework.test import APIClient

from .base import ChallengeCase

SERVICE = "/internal/cli/api"


class LocalClient(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.challenge.approved_participant_teams.add(self.team)
        self.prompt = (
            f"{SERVICE}/challenges/challenge/{self.challenge.pk}"
            f"/challenge_phase/{self.phase.pk}"
        )
        self.upload = (
            f"{SERVICE}/jobs/challenge/{self.challenge.pk}"
            f"/challenge_phase/{self.phase.pk}/submission/"
        )
        self.phase.submission_meta_attributes = [
            {"name": "Architecture", "type": "text", "required": True}
        ]
        self.phase.allowed_submission_file_types = ".json"
        self.phase.save()

    def test_prompt_scoped_to_a_registered_team_and_public_phase(self):
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.get(self.prompt).status_code, 403)
        self.client.force_authenticate(self.member)
        result = self.client.get(self.prompt)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(set(result.data), {"submission_meta_attributes"})
        self.assertEqual(
            result.data["submission_meta_attributes"][0]["description"], ""
        )
        self.phase.is_public = False
        self.phase.save()
        self.assertEqual(self.client.get(self.prompt).status_code, 404)

    def test_legacy_custom_fields_cannot_format_the_local_terminal(self):
        self.phase.submission_meta_attributes = [
            {"name": "Invalid\x07control", "type": "text"}
        ]
        self.phase.save()
        self.assertEqual(self.client.get(self.prompt).status_code, 400)

    @patch("jobs.views.publish_submission_message")
    def test_cli_honors_web_form_and_private_visibility(self, publish):
        self.member.set_password("local-test-only")
        self.member.save()
        cli = APIClient()
        auth = cli.post(
            f"{SERVICE}/auth/login",
            "username=member&password=local-test-only",
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(auth.status_code, 200)
        cli.credentials(HTTP_AUTHORIZATION="Token " + auth.data["token"])
        token = cli.get(f"{SERVICE}/accounts/user/get_auth_token")
        self.assertEqual(token.status_code, 200)
        cli.credentials(HTTP_AUTHORIZATION="Bearer " + token.data["token"])
        self.assertEqual(cli.get(self.prompt).status_code, 200)

        def send(metadata):
            return cli.post(
                self.upload,
                {
                    "status": "submitting",
                    "input_file": SimpleUploadedFile(
                        "sample.json", b"[0,1,0,1]"
                    ),
                    "submission_metadata": metadata,
                    "is_public": "false",
                },
                format="multipart",
            )

        rejected = send("[]")
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("error", rejected.data)
        self.assertFalse(Submission.objects.exists())
        result = send('[{"name":"Architecture","value":"Tree"}]')
        self.assertEqual(result.status_code, 201, result.data)
        saved = Submission.objects.get()
        self.assertEqual(result.data, {"id": saved.id})
        self.assertFalse(saved.is_public)
        self.assertEqual(saved.participant_team, self.team)
        publish.assert_called_once()

    # Different installations can require a minimum or a pinned CLI.
    def test_client_respects_the_challenge_version_requirement(self):
        participation = self.url + "participation/"
        for raw, ok in [
            (">=1.3.0", True),
            ("1.0.9", True),
            ("==1.3.18", True),
            ("==1.3.9", False),
            ("2.0", False),
            ("bad version", False),
        ]:
            with self.subTest(requirement=raw):
                self.challenge.cli_version = raw
                self.challenge.save()
                self.assertIs(
                    self.client.get(participation).data["local_cli_available"],
                    ok,
                )
                self.assertEqual(
                    self.client.get(self.prompt).status_code,
                    200 if ok else 400,
                )

    def test_cli_cannot_select_public_upload_or_bypass_team_approval(self):
        def send(visibility):
            return self.client.post(
                self.upload,
                {
                    "status": "submitting",
                    "is_public": visibility,
                    "submission_metadata": '[{"name":"Architecture","value":"Tree"}]',
                    "input_file": SimpleUploadedFile("test.json", b"[]"),
                },
                format="multipart",
            )

        self.assertEqual(send("true").status_code, 400)
        self.challenge.approved_participant_teams.remove(self.team)
        self.assertEqual(send("false").status_code, 403)
        self.assertFalse(Submission.objects.exists())
