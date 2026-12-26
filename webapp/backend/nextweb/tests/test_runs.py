"""Regression tests for the boundary between staged scoring and public results."""

from challenges.models import (
    ChallengePhaseSplit,
    DatasetSplit,
    Leaderboard,
    LeaderboardData,
)
from jobs.models import Submission

from .base import ChallengeCase


class HostRuns(ChallengeCase):
    good = b"[0,1,1,0,1,0,1,1]"

    def setUp(self):
        super().setUp()
        self.endpoint = self.url + "runs/"
        self.challenge.approved_participant_teams.add(self.team)
        self.client.force_authenticate(self.host)
        self.split = self.split_for(self.phase)

    def split_for(self, phase):
        return ChallengePhaseSplit.objects.create(
            challenge_phase=phase,
            dataset_split=DatasetSplit.objects.create(
                name=phase.name, codename=phase.codename
            ),
            leaderboard=Leaderboard.objects.create(
                schema={"labels": ["score"], "default_order_by": "score"}
            ),
        )

    def score_old(self, data=None, public=True, status=Submission.FINISHED):
        row = self.submit(
            data=self.good if data is None else data, public=public
        )
        row.status = status
        row.save()
        if status == Submission.FINISHED:
            LeaderboardData.objects.create(
                submission=row,
                challenge_phase_split=self.split,
                leaderboard=self.split.leaderboard,
                result={"score": 25},
            )
        return row

    def action(self, kind="finished", mode="preview", **options):
        return self.client.post(
            self.endpoint,
            {"phase": self.phase.pk, "kind": kind, "mode": mode, **options},
            format="json",
        )

    def queue(self, kind="finished", **options):
        preview = self.action(kind, **options)
        self.assertEqual(preview.status_code, 200)
        response = self.action(
            kind, mode="queue", revision=preview.data["revision"], **options
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def review(self, batch, action):
        return self.client.post(
            self.endpoint + str(batch["id"]) + "/",
            {"action": action},
            format="json",
        )

    def work(self):
        from nextweb.runs import process_one

        for _ in range(20):
            if not process_one():
                return
        self.fail("Pending work never finished")

    def test_staged_rerun_preserves_ranking_until_explicit_release(self):
        row = self.score_old()
        self.score_old(public=False)
        self.score_old(status=Submission.FAILED)
        self.submit()
        preview = self.action()
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.data["selected"], 2)
        self.assertEqual(preview.data["public"], 1)
        self.assertEqual(preview.data["counts"]["submitted"], 1)
        self.assertEqual(self.action("failed").data["selected"], 1)
        batch = self.queue()
        duplicate = self.action(
            mode="queue", revision=preview.data["revision"]
        )
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.data["id"], batch["id"])
        self.assertEqual(self.review(batch, "release").status_code, 409)
        self.work()
        saved = LeaderboardData.objects.get(submission=row)
        self.assertEqual(saved.result, {"score": 25})
        self.assertEqual(self.client.get(self.endpoint).data[0]["ready"], 2)
        self.assertEqual(self.review(batch, "release").status_code, 200)
        saved.refresh_from_db()
        self.assertEqual(saved.result, {"score": 87.5})
        self.assertEqual(Submission.objects.filter(is_public=False).count(), 1)
        self.assertEqual(self.review(batch, "release").status_code, 409)

    def test_failed_items_and_discard_never_overwrite_original_scores(self):
        self.score_old(b"bad")
        self.score_old()
        batch = self.queue()
        self.work()
        receipt = self.client.get(self.endpoint).data[0]
        self.assertEqual((receipt["ready"], receipt["failed"]), (1, 1))
        self.assertEqual(self.review(batch, "discard").status_code, 200)
        self.assertEqual(self.review(batch, "release").status_code, 409)
        self.assertEqual(
            LeaderboardData.objects.filter(result={"score": 25}).count(), 2
        )

    def test_fresh_preview_required_and_only_hosts_can_manage(self):
        row = self.score_old()
        previous = self.action()
        self.assertEqual(previous.status_code, 200)
        row.is_public = False
        row.save()
        self.assertEqual(
            self.action(
                mode="queue", revision=previous.data["revision"]
            ).status_code,
            409,
        )
        batch = self.queue()
        self.client.force_authenticate(self.member)
        self.assertEqual(self.action().status_code, 403)
        self.assertEqual(self.client.get(self.endpoint).status_code, 403)
        self.assertEqual(self.review(batch, "discard").status_code, 403)
        self.client.force_authenticate(self.host)
        self.assertEqual(self.review(batch, "discard").status_code, 200)
        self.work()
        self.assertEqual(LeaderboardData.objects.get().result, {"score": 25})

    # Final evaluation copies submissions only at release.
    def test_final_carries_only_approved_public_successes_within_the_target_quota(
        self,
    ):
        target = self.new_phase("Final")
        target.max_submissions = 1
        target.is_submission_public = True
        target.save()
        self.split_for(target)
        self.score_old()
        newest = self.score_old()
        self.score_old(public=False)
        self.score_old(status=Submission.FAILED)
        options = {"target": target.pk, "limit": 2}
        preview = self.action("final", **options)
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["selected"], 1)
        self.assertEqual(preview.data["entries"][0]["id"], newest.pk)
        batch = self.queue("final", **options)
        self.work()
        self.assertFalse(
            Submission.objects.filter(challenge_phase=target).exists()
        )
        self.assertEqual(self.review(batch, "release").status_code, 200)
        result = Submission.objects.get(challenge_phase=target)
        self.assertTrue(result.is_public)
        self.assertEqual(result.created_by, self.member)
        self.assertEqual(
            LeaderboardData.objects.get(submission=result).result,
            {"score": 87.5},
        )
        self.assertEqual(self.action("final", **options).data["selected"], 0)
        self.assertEqual(
            LeaderboardData.objects.get(submission=newest).result,
            {"score": 25},
        )

    def test_final_rechecks_approval_restrictions_and_pauses(self):
        target = self.new_phase("Final")
        self.split_for(target)
        self.score_old()
        self.challenge.approved_participant_teams.clear()
        options = {"target": target.pk, "limit": 1}
        self.assertEqual(self.action("final", **options).data["selected"], 0)
        self.challenge.approved_participant_teams.add(self.team)
        batch = self.queue("final", **options)
        self.work()
        target.allowed_email_ids = [self.stranger.email]
        target.save()
        self.assertEqual(self.review(batch, "release").status_code, 409)
        self.assertFalse(
            Submission.objects.filter(challenge_phase=target).exists()
        )
        target.is_submission_paused = True
        target.save()
        self.assertEqual(self.action("final", **options).status_code, 409)
        self.assertEqual(
            self.action("final", target=self.phase.pk).status_code, 400
        )

    # Reference scoring is isolated from published submissions.
    def test_rehearsal_compares_tolerance_and_exports_a_reproducible_report(
        self,
    ):
        options = {
            "predictions": self.good.decode(),
            "expected": 87.49,
            "tolerance": 0.02,
        }
        run = self.queue("rehearsal", **options)
        self.work()
        detail = self.client.get(self.endpoint + str(run["id"]) + "/")
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(detail.data["comparison"]["passed"])
        self.assertEqual(detail.data["results"][0]["result"], 87.5)
        self.assertAlmostEqual(detail.data["comparison"]["difference"], 0.01)
        self.assertEqual(
            detail.data["options"]["predictions"], options["predictions"]
        )
        self.assertEqual(detail.data["configuration"]["metric"], "score")
        self.assertTrue(detail.data["evaluator"])
        self.assertEqual(self.review(run, "release").status_code, 409)
        self.assertFalse(Submission.objects.exists())
        self.assertFalse(LeaderboardData.objects.exists())

    def test_rehearsal_detects_mismatch_and_bad_files_without_publication(
        self,
    ):
        self.challenge.published = False
        self.challenge.save()
        for input_text in (self.good.decode(), "not predictions"):
            run = self.queue(
                "rehearsal",
                predictions=input_text,
                expected=96.0,
                tolerance=0.01,
            )
            self.work()
            data = self.client.get(self.endpoint + str(run["id"]) + "/").data
            self.assertFalse(data["comparison"]["passed"])
            self.assertTrue(data["results"][0]["detail"])
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.published)
        self.assertEqual(
            self.action(
                "rehearsal", predictions="[]", expected="NaN", tolerance=0.01
            ).status_code,
            400,
        )

    # A discarded run should account for all items, including work that never started.
    def test_discard_partway_through_queue_reports_cancelled_rows(self):
        from nextweb.runs import process_one

        self.score_old()
        self.score_old()
        batch = self.queue()
        self.assertTrue(process_one())
        self.assertEqual(self.review(batch, "discard").status_code, 200)
        self.work()
        receipt = self.client.get(self.endpoint).data[0]
        self.assertEqual(receipt["ready"], 1)
        self.assertEqual(receipt["cancelled"], 1)
        self.assertEqual(receipt["pending"], 0)
        self.assertEqual(
            receipt["total"],
            receipt["ready"] + receipt["failed"] + receipt["cancelled"],
        )
