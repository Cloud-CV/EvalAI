"""Exercise the same set-intersection rule as the original EvalAI example1."""

import json

from challenges.models import Challenge, ChallengePhase, LeaderboardData
from django.core.files.uploadedfile import SimpleUploadedFile
from jobs.models import Submission

from nextweb.runs import process_one
from nextweb.sample import evaluate_message

from .base import ChallengeCase


class MatchingLines(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.host)
        self.endpoint = f"/api/next/teams/{self.organizer.pk}/create/"
        self.data = {
            "title": "Count matching lines",
            "start_date": self.start.isoformat(),
            "end_date": self.end.isoformat(),
            "domain": "CV",
            "local_evaluator": "lines",
        }

    def draft(self):
        created = self.client.post(self.endpoint, self.data, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.challenge = Challenge.objects.get(pk=created.data["id"])
        self.team = self.challenge.participant_teams.get(created_by=self.host)
        self.member = self.host
        self.phase, self.final = ChallengePhase.objects.filter(
            challenge=self.challenge
        ).order_by("id")
        self.url = f"/api/next/challenges/{self.challenge.pk}/"
        self.queue_url = self.url + "runs/"

    def calculate(self, payload):
        entry = Submission.objects.create(
            challenge_phase=self.phase,
            participant_team=self.team,
            created_by=self.member,
            input_file=SimpleUploadedFile("predictions.txt", payload),
            is_public=True,
        )
        self.assertTrue(
            evaluate_message(
                {
                    "submission_pk": entry.pk,
                    "phase_pk": self.phase.pk,
                    "challenge_pk": self.challenge.pk,
                }
            )
        )
        entry.refresh_from_db()
        return entry

    def replace(self, data, phase=None):
        phase = phase or self.phase
        return self.client.post(
            self.url + "files/",
            {
                "phase": phase.pk,
                "confirmation": phase.name,
                "test_annotation": SimpleUploadedFile("labels.txt", data),
            },
            format="multipart",
        )

    def stage(self, kind="finished", **overrides):
        payload = {"kind": kind, "phase": self.phase.pk, **overrides}
        preview = self.client.post(
            self.queue_url, {**payload, "mode": "preview"}, format="json"
        )
        self.assertEqual(preview.status_code, 200, preview.data)
        queued = self.client.post(
            self.queue_url,
            {**payload, "mode": "queue", "revision": preview.data["revision"]},
            format="json",
        )
        self.assertEqual(queued.status_code, 201, queued.data)
        return self.queue_url + str(queued.data["id"]) + "/"

    def test_explicit_choice_only_and_private_annotations(self):
        invalid = self.client.post(
            self.endpoint,
            {**self.data, "local_evaluator": "other"},
            format="json",
        )
        self.assertEqual(invalid.status_code, 400)
        self.draft()
        host_settings = self.client.get(self.url + "settings/").data
        self.assertEqual(host_settings["local_evaluator"], "lines")
        self.assertTrue(all(p["annotation"] for p in host_settings["phases"]))
        self.assertFalse(host_settings["evaluator"])
        for bad in [b"\xff", b"\x00", b"x" * 65537]:
            self.assertEqual(self.replace(bad).status_code, 400)
        self.assertEqual(
            self.replace(b"private-reference-value\n").status_code, 200
        )
        info = self.client.get(self.url + "participation/")
        self.assertEqual(info.data["local_evaluator"], "lines")
        self.assertNotIn("private-reference-value", info.content.decode())
        self.assertNotIn("annotation", info.content.decode())

    def test_original_reference_scores_distinct_lines_and_preserves_line_endings(
        self,
    ):
        self.draft()
        # The checked-in example reads text with universal newlines into a set.
        for payload, expected in [
            (b"1\n2\n2\n99\n10\n", 3),
            (b"9\r\n10", 1),
            (b"alpha\n", 0),
        ]:
            with self.subTest(payload=payload):
                entry = self.calculate(payload)
                self.assertEqual(entry.status, Submission.FINISHED)
                self.assertEqual(
                    LeaderboardData.objects.get(submission=entry).result,
                    {"score": expected},
                )
                self.assertEqual(
                    json.loads(entry.output)["evaluator"],
                    "evalai-example1-lines-v1",
                )
        self.assertEqual(self.replace(b"alpha\nbeta\n").status_code, 200)
        changed = self.calculate(b"alpha\n")
        self.assertEqual(
            LeaderboardData.objects.get(submission=changed).result,
            {"score": 1},
        )
        failed = self.calculate(b"\xff")
        self.assertEqual(failed.status, Submission.FAILED)
        self.assertFalse(
            LeaderboardData.objects.filter(submission=failed).exists()
        )

    def test_rehearsal_uses_the_current_annotations_without_creating_entries(
        self,
    ):
        self.draft()
        self.replace(b"A\nB\nC\n")
        url = self.stage(
            "rehearsal", predictions="B\nA\nB\nD\n", expected=2, tolerance=0
        )
        self.assertTrue(process_one())
        report = self.client.get(url).data
        self.assertTrue(report["comparison"]["passed"])
        self.assertEqual(report["comparison"]["actual"], 2)
        self.assertNotIn("A\nB\nC\n", str(report))
        self.assertFalse(Submission.objects.exists())

    def test_replacing_annotations_cancels_stale_scores_before_release(self):
        self.draft()
        entry = self.calculate(b"1\n2\n3\n")
        url = self.stage()
        self.assertTrue(process_one())
        self.assertEqual(self.replace(b"2\n").status_code, 200)
        self.assertEqual(
            self.client.post(
                url, {"action": "release"}, format="json"
            ).status_code,
            409,
        )
        self.assertEqual(
            LeaderboardData.objects.get(submission=entry).result, {"score": 3}
        )
        self.assertEqual(
            self.client.post(
                url, {"action": "discard"}, format="json"
            ).status_code,
            200,
        )
        url = self.stage()
        self.assertTrue(process_one())
        self.assertEqual(
            self.client.post(
                url, {"action": "release"}, format="json"
            ).status_code,
            200,
        )
        self.assertEqual(
            LeaderboardData.objects.get(submission=entry).result, {"score": 1}
        )

    def test_phase_change_before_the_worker_starts_requires_a_new_preview(
        self,
    ):
        self.draft()
        self.calculate(b"1\n2\n")
        url = self.stage()
        self.replace(b"1\n")
        self.assertTrue(process_one())
        report = self.client.get(url).data
        self.assertEqual(report["failed"], 1)
        self.assertIn("changed", report["results"][0]["detail"])

    def test_final_evaluation_uses_target_annotations_and_retains_source(self):
        self.draft()
        entry = self.calculate(b"1\n2\n3\n")
        self.replace(b"2\n", self.final)
        url = self.stage("final", target=self.final.pk)
        self.assertTrue(process_one())
        report = self.client.get(url).data
        self.assertEqual(report["results"][0]["result"], 1)
        self.assertEqual(
            self.client.post(
                url, {"action": "release"}, format="json"
            ).status_code,
            200,
        )
        self.assertEqual(
            LeaderboardData.objects.get(submission=entry).result, {"score": 3}
        )
        self.assertEqual(
            LeaderboardData.objects.get(
                submission__challenge_phase=self.final
            ).result,
            {"score": 1},
        )
