"""The web layer exposes meaningful API contracts, including non-JSON files."""

import os

from django.core.management import call_command
from django.test import SimpleTestCase
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.validation import validate_schema


class WebSchema(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schema = SchemaGenerator().get_schema(request=None, public=True)
        cls.paths = cls.schema["paths"]

    def test_new_operations_have_outputs_and_unique_identifiers(self):
        seen = set()
        for path, operations in self.paths.items():
            if not path.startswith("/api/next/"):
                continue
            for method, definition in operations.items():
                with self.subTest(path=path, method=method):
                    uid = definition["operationId"]
                    self.assertNotIn(uid, seen)
                    seen.add(uid)
                    if method != "delete":
                        self.assertTrue(
                            any(
                                "content" in val
                                for val in definition["responses"].values()
                            )
                        )
        self.assertGreater(len(seen), 30)

    def test_every_endpoint_is_described_without_guessing(self):
        call_command("spectacular", file=os.devnull, fail_on_warn=True)

    def test_original_and_migrated_endpoints_share_a_valid_schema(self):
        validate_schema(self.schema)
        ids = [
            definition["operationId"]
            for operations in self.paths.values()
            for definition in operations.values()
        ]
        self.assertEqual(len(ids), len(set(ids)))

    def test_legacy_team_analytics_and_quota_keep_their_envelopes(self):
        for suffix, key in (
            ("/participant/count", "participant_count"),
            ("/team/count", "participant_team_count"),
            ("/remaining_submissions/", "phases"),
            ("/challenge_phase", "results"),
            ("/download_all_participants/", "participant_teams"),
        ):
            with self.subTest(suffix=suffix):
                definition = next(
                    v["get"]
                    for k, v in self.paths.items()
                    if k.endswith(suffix)
                )
                content = definition["responses"]["200"]["content"]
                body = content["application/json"]["schema"]
                self.assertIn(key, body["properties"])
                if "download" in suffix:
                    self.assertIn("text/csv", content)

    def test_schedule_files_and_drafts(self):
        schedule = next(
            v
            for k, v in self.paths.items()
            if k.startswith("/api/next/") and k.endswith("/schedule/")
        )
        fields = schedule["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]["properties"]
        self.assertTrue(
            {"phases", "splits", "approved", "can_review", "participant_team"}
            <= fields.keys()
        )
        upload = next(
            v
            for k, v in self.paths.items()
            if k.startswith("/api/next/") and k.endswith("/submit/")
        )
        self.assertIn(
            "multipart/form-data", upload["post"]["requestBody"]["content"]
        )
        self.assertIn("201", upload["post"]["responses"])
        create = next(
            v
            for k, v in self.paths.items()
            if k.startswith("/api/next/teams/") and k.endswith("/create/")
        )
        self.assertIn(
            "application/json", create["post"]["requestBody"]["content"]
        )
        self.assertIn(
            "multipart/form-data", create["post"]["requestBody"]["content"]
        )
        files = next(
            v
            for k, v in self.paths.items()
            if k.startswith("/api/next/") and "/files/{" in k
        )
        self.assertIn(
            "application/octet-stream",
            files["get"]["responses"]["200"]["content"],
        )
