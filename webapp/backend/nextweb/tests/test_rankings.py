"""The original ranking algorithm with field filtering at the API boundary."""

from challenges.models import (
    ChallengePhaseSplit,
    DatasetSplit,
    Leaderboard,
    LeaderboardData,
)
from jobs.models import Submission

from .base import ChallengeCase


class Rankings(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.schema = {
            "labels": ["score", "mean loss"],
            "default_order_by": "score",
            "metadata": {
                "mean loss": {
                    "sort_ascending": True,
                    "description": "Lower is better",
                }
            },
        }
        self.split = ChallengePhaseSplit.objects.create(
            challenge_phase=self.phase,
            leaderboard_decimal_precision=3,
            dataset_split=DatasetSplit.objects.create(
                name="Visible", codename="vis"
            ),
            leaderboard=Leaderboard.objects.create(schema=self.schema),
        )
        self.path = self.url + f"rankings/{self.split.pk}/"
        self.meta = [
            {"name": "Tags", "type": "checkbox", "values": ["a", "b"]}
        ]
        for score, loss, public in [
            (75.1255, 0.01, True),
            (80, 0.9, True),
            (100, 0.3, False),
        ]:
            row = self.submit(public=public)
            row.status = Submission.FINISHED
            row.method_name = "Identifying method"
            row.submission_metadata = self.meta
            row.save()
            LeaderboardData.objects.create(
                submission=row,
                challenge_phase_split=self.split,
                leaderboard=self.split.leaderboard,
                result={"score": score, "mean loss": loss},
                error={"error_score": 0.001},
            )

    def test_preserve_original_order_by_metric_errors_and_metadata(self):
        self.client.force_authenticate(None)
        outcome = self.client.get(self.path, {"metric": "mean loss"})
        self.assertEqual(outcome.status_code, 200)
        self.assertEqual(outcome.data["precision"], 3)
        first = outcome.data["rows"][0]
        self.assertEqual(first["scores"], [75.1255, 0.01])
        self.assertEqual(first["errors"], [0.001, None])
        self.assertEqual(first["metadata"], self.meta)
        self.assertEqual(
            self.client.get(self.path).data["rows"][0]["scores"][0], 80
        )
        self.assertEqual(
            self.client.get(self.path, {"metric": "unknown"}).status_code, 400
        )

    def test_public_rankings_exclude_diagnostic_file_fields(self):
        Submission.objects.filter(
            challenge_phase=self.phase, is_public=True
        ).update(
            stdout_file="sample-output.log",
            stderr_file="sample-error.log",
            environment_log_file="sample-environment.log",
        )
        for user in (None, self.stranger, self.member):
            self.client.force_authenticate(user)
            response = self.client.get(self.path)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data["rows"])
            for key in (
                "stdout_file",
                "stderr_file",
                "environment_log_file",
                ".log",
            ):
                self.assertNotIn(key, response.content.decode())

    def test_hidden_scores_and_anonymity_apply_to_the_payload(self):
        self.challenge.anonymous_leaderboard = True
        self.challenge.save()
        self.split.show_scores_on_leaderboard = False
        self.split.save()
        self.client.force_authenticate(self.stranger)
        outcome = self.client.get(self.path)
        self.assertEqual(outcome.status_code, 200)
        for value in (
            "Northstar",
            "Identifying method",
            "Tags",
            "0.001",
            "filtering_score",
        ):
            self.assertNotIn(value, outcome.content.decode())
        first = outcome.data["rows"][0]
        self.assertEqual(first["scores"], [])
        self.assertTrue(first["masked"])
        self.assertEqual(
            self.client.get(self.path, {"metric": "mean loss"}).status_code,
            400,
        )
        self.client.force_authenticate(self.member)
        self.assertTrue(self.client.get(self.path).data["rows"][0]["own"])

    def test_private_entries_splits_and_phase_allowlists(self):
        self.assertEqual(
            self.client.get(self.path, {"include_private": "1"}).status_code,
            403,
        )
        self.client.force_authenticate(self.host)
        result = self.client.get(self.path, {"include_private": "1"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data["rows"][0]["scores"][0], 100)
        self.assertFalse(result.data["rows"][0]["public"])
        self.phase.allowed_email_ids = ["redacted@example.test"]
        self.phase.save()
        self.client.force_authenticate(self.member)
        schedule = self.client.get(self.url + "schedule/")
        self.assertNotIn("redacted@example.test", schedule.content.decode())
        self.assertFalse(schedule.data["phases"][0]["eligible"])
        self.split.visibility = ChallengePhaseSplit.HOST
        self.split.save()
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.assertEqual(
            self.client.get(self.url + "schedule/").data["splits"], []
        )
        self.client.force_authenticate(self.host)
        self.assertEqual(self.client.get(self.path).status_code, 200)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.path).status_code, 404)

    # Display edits can change order and descriptions, never orphan stored result keys.
    def test_a_metric_in_use_cannot_be_removed_or_renamed(self):
        self.client.force_authenticate(self.host)
        settings = self.url + "settings/"
        initial = self.client.get(settings).data
        before = list(
            LeaderboardData.objects.order_by("pk").values(
                "result", "error", "leaderboard_id"
            )
        )
        payload = {
            "revision": initial["revision"],
            "split": {
                "id": self.split.pk,
                "schema": {
                    "labels": ["new score"],
                    "default_order_by": "new score",
                    "metadata": {},
                },
            },
        }
        response = self.client.patch(settings, payload, format="json")
        self.assertEqual(response.status_code, 409)
        self.split.refresh_from_db()
        self.assertEqual(self.split.leaderboard.schema, self.schema)
        self.assertEqual(
            before,
            list(
                LeaderboardData.objects.order_by("pk").values(
                    "result", "error", "leaderboard_id"
                )
            ),
        )
        self.assertTrue(
            self.client.get(settings).data["splits"][0]["metrics_locked"]
        )
        payload["split"]["schema"] = {
            **self.schema,
            "default_order_by": "mean loss",
        }
        self.assertEqual(
            self.client.patch(settings, payload, format="json").status_code,
            200,
        )

    # The original job utility defaults to ascending for description-only metadata.
    def test_description_only_metadata_follows_effective_sort_direction(self):
        board = self.split.leaderboard
        board.schema["metadata"]["score"] = {"description": "Lower score wins"}
        board.save()
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["rows"][0]["scores"][0], 75.1255)
        self.assertFalse(response.data["descending"])
