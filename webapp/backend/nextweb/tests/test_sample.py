from challenges.models import (
    ChallengePhaseSplit,
    DatasetSplit,
    Leaderboard,
    LeaderboardData,
)
from jobs.models import Submission

from nextweb.sample import evaluate_message

from .base import ChallengeCase


class LocalScoringTest(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.split = ChallengePhaseSplit.objects.create(
            challenge_phase=self.phase,
            dataset_split=DatasetSplit.objects.create(
                name="Development", codename="dev"
            ),
            leaderboard=Leaderboard.objects.create(
                schema={"labels": ["score"], "default_order_by": "score"}
            ),
        )

    def message(self, item):
        return {
            "submission_pk": item.pk,
            "challenge_pk": self.challenge.pk,
            "phase_pk": self.phase.pk,
        }

    def test_local_worker_writes_once_and_preserves_private_visibility(self):
        entry = self.submit(data=b"[0,1,1,0,1,0,1,1]", public=False)
        self.assertTrue(evaluate_message(self.message(entry)))
        self.assertTrue(evaluate_message(self.message(entry)))
        entry.refresh_from_db()
        self.assertFalse(entry.is_public)
        self.assertEqual(entry.status, Submission.FINISHED)
        self.assertEqual(LeaderboardData.objects.get().result, {"score": 87.5})
        self.assertTrue(entry.submission_result_file)

    def test_unreadable_predictions_generate_a_log_and_no_score(self):
        entry = self.submit(data=b"bad")
        self.assertTrue(evaluate_message(self.message(entry)))
        entry.refresh_from_db()
        self.assertEqual(entry.status, Submission.FAILED)
        self.assertTrue(entry.stderr_file)
        self.assertFalse(LeaderboardData.objects.exists())

    def test_cancelled_jobs_and_mismatched_phases_are_never_scored(self):
        entry = self.submit()
        self.assertFalse(
            evaluate_message({**self.message(entry), "phase_pk": 0})
        )
        Submission.objects.update(status=Submission.CANCELLED)
        self.assertTrue(evaluate_message(self.message(entry)))
        self.assertFalse(LeaderboardData.objects.exists())

    # The local metric pair is entirely derived from the evaluator's scored labels.
    def test_error_rate_and_uncertainty_match_the_reference(self):
        board = self.split.leaderboard
        board.schema = {
            "default_order_by": "score",
            "labels": ["score", "error rate"],
        }
        board.save()
        entry = self.submit(data=b"[0,1,1,0,1,0,1,1]")
        self.assertTrue(evaluate_message(self.message(entry)))
        result = LeaderboardData.objects.get()
        self.assertEqual(result.result, {"score": 87.5, "error rate": 12.5})
        self.assertAlmostEqual(result.error["error_score"], 11.69268, places=4)
