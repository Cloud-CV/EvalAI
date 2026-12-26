"""Stored diagnostics may predate filtering at ingestion."""

from unittest.mock import patch

from django.core.files.base import ContentFile

from .base import ChallengeCase


class Diagnostics(ChallengeCase):
    sample = "synthetic-baseline-example"
    text = f"Scored 4 examples\nAUTH_TOKEN=synthetic-older-value\n{sample}\n"

    def setUp(self):
        super().setUp()
        self.challenge.aws_secret_access_key = self.sample
        self.challenge.evaluation_module_error = self.text
        self.challenge.save()
        self.entry = self.submit()
        self.files = self.url + f"entries/{self.entry.pk}/files/"
        for field in [
            "stdout_file",
            "stderr_file",
            "environment_log_file",
            "submission_result_file",
        ]:
            getattr(self.entry, field).save(
                field + ".txt", ContentFile(self.text.encode()), save=False
            )
        self.entry.save()

    def filtered(self, value):
        self.assertTrue(value)
        self.assertNotIn(self.sample, value)
        self.assertNotIn("synthetic-older-value", value)
        if "unavailable" not in value:
            self.assertIn("Scored 4 examples", value)

    def read(self, field):
        response = self.client.get(self.files + field + "/")
        self.assertEqual(response.status_code, 200)
        return b"".join(response.streaming_content).decode()

    @patch("challenges.views.get_logs_from_cloudwatch")
    def test_worker_log_requests_require_a_verified_host(self, provider):
        path = f"/api/challenges/{self.challenge.pk}/get_worker_logs/"
        for user, status in (
            (None, 401),
            (self.member, 403),
            (self.stranger, 403),
        ):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(path).status_code, status)
        provider.assert_not_called()

    def test_public_score_keeps_diagnostic_files_with_the_host_and_team(self):
        self.assertTrue(self.entry.is_public)
        history = self.url + f"phases/{self.phase.pk}/history/"
        for user, scope in ((self.member, "mine"), (self.host, "all")):
            self.client.force_authenticate(user)
            row = self.client.get(history, {"scope": scope}).data["results"][0]
            self.assertIs(row["stdout_file"], True)
            self.assertIs(row["stderr_file"], True)
            if user == self.member:
                self.assertNotIn("environment_log_file", row)
            else:
                self.assertIs(row["environment_log_file"], True)
        for user, status in ((None, 401), (self.stranger, 403)):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(history).status_code, status)
            for name in ("stdout_file", "stderr_file", "environment_log_file"):
                response = self.client.get(self.files + name + "/")
                self.assertEqual(response.status_code, status)
                self.assertNotIn(self.sample, response.content.decode())

    def test_legacy_worker_logs_preserve_visibility_and_original_files(self):
        self.filtered(self.read("stdout_file"))
        self.filtered(self.read("stderr_file"))
        self.assertEqual(self.read("submission_result_file"), self.text)
        self.assertEqual(
            self.client.get(self.files + "environment_log_file/").status_code,
            403,
        )
        self.phase.disable_logs = True
        self.phase.save()
        self.assertEqual(
            self.client.get(self.files + "stdout_file/").status_code, 403
        )
        self.client.force_authenticate(self.host)
        self.filtered(self.read("environment_log_file"))
        self.filtered(self.read("stdout_file"))
        with self.entry.stdout_file.open("rb") as original:
            self.assertEqual(original.read(), self.text.encode())

    def test_challenge_configuration_filters_historical_diagnostics(self):
        self.client.force_authenticate(self.host)
        settings = self.client.get(self.url + "settings/").data
        self.filtered(settings["platform"]["evaluation_module_error"])
        detail = self.client.get(
            f"/api/challenges/challenge/{self.challenge.pk}/"
        ).data
        self.filtered(detail["evaluation_module_error"])
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.evaluation_module_error, self.text)
        self.client.force_authenticate(None)
        public = self.client.get(
            f"/api/challenges/challenge/{self.challenge.pk}/"
        )
        self.assertNotIn("evaluation_module_error", public.data)

    def test_missing_original_filter_and_invalid_logs_never_return_unfiltered_content(
        self,
    ):
        with patch("nextweb.diagnostics.WorkerLogRedactor", None):
            self.assertIn("unavailable", self.read("stderr_file"))
        with patch("nextweb.diagnostics.MAX_LOG_BYTES", 10):
            self.assertIn("unavailable", self.read("stdout_file"))
        self.entry.stderr_file.save(
            "stderr.log", ContentFile(b"\xc0\x80" + self.text.encode())
        )
        self.assertIn("unavailable", self.read("stderr_file"))
