"""R24/R25. Verify the actual database query and permission boundary."""

from challenges.models import (
    ChallengePhaseSplit,
    DatasetSplit,
    Leaderboard,
    LeaderboardData,
)
from jobs.models import Submission
from participants.models import Participant, ParticipantTeam

from .base import ChallengeCase


class HistoryTests(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.history = self.url + f"phases/{self.phase.pk}/history/"
        self.entry = self.submit(public=False)
        self.entry.method_name = "Road detector"
        self.entry.status = Submission.FINISHED
        self.entry.save()
        self.split = ChallengePhaseSplit.objects.create(
            challenge_phase=self.phase,
            dataset_split=DatasetSplit.objects.create(
                name="Residential", codename="residential"
            ),
            leaderboard=Leaderboard.objects.create(
                schema={"labels": ["score"], "default_order_by": "score"}
            ),
            visibility=ChallengePhaseSplit.OWNER_AND_HOST,
            leaderboard_decimal_precision=3,
        )
        self.row = LeaderboardData.objects.create(
            submission=self.entry,
            challenge_phase_split=self.split,
            leaderboard=self.split.leaderboard,
            result={"score": 83.12609, "hidden": 78},
            error={"error_score": 2.92},
        )

    def rows(self, **query):
        result = self.client.get(self.history, query)
        self.assertEqual(result.status_code, 200, result.data)
        return result.data["results"]

    def test_own_private_scores_exclude_hidden_metrics_and_host_identity_fields(
        self,
    ):
        row = self.rows()[0]
        self.assertEqual(
            row["scores"],
            [
                {
                    "split": "Residential",
                    "split_id": self.split.pk,
                    "metric": "score",
                    "value": 83.12609,
                    "error": 2.92,
                    "precision": 3,
                }
            ],
        )
        self.assertNotIn("participant_team_members_email_ids", row)
        self.assertIs(row["input_file"], True)
        self.assertNotIn("environment_log_file", row)
        self.assertEqual(
            self.client.get(self.history, {"scope": "all"}).status_code, 403
        )
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.get(self.history).status_code, 403)

    def test_phase_split_permissions_and_disabled_results_apply_before_export(
        self,
    ):
        self.split.visibility = ChallengePhaseSplit.HOST
        self.split.save()
        self.assertEqual(self.rows()[0]["scores"], [])
        self.client.force_authenticate(self.host)
        self.assertTrue(self.rows(scope="all")[0]["scores"])
        self.split.show_scores_on_leaderboard = False
        self.split.save()
        self.assertEqual(self.rows(scope="all")[0]["scores"], [])
        self.split.show_scores_on_leaderboard = True
        self.split.save()
        self.row.is_disabled = True
        self.row.save()
        self.assertEqual(self.rows(scope="all")[0]["scores"], [])
        self.client.force_authenticate(self.member)
        self.phase.is_public = False
        self.phase.save()
        self.assertEqual(self.client.get(self.history).status_code, 404)

    def test_team_method_status_and_id_are_applied_before_pagination_and_counts(
        self,
    ):
        other = ParticipantTeam.objects.create(
            team_name="Other", created_by=self.stranger
        )
        Participant.objects.create(
            user=self.stranger, team=other, status=Participant.SELF
        )
        self.challenge.participant_teams.add(other)
        self.phase.max_submissions_per_day = 20
        self.phase.save()
        for _ in range(14):
            self.submit()
        Submission.objects.exclude(pk=self.entry.pk).update(
            participant_team=other,
            created_by=self.stranger,
            status=Submission.FAILED,
        )
        old = self.submit()
        Submission.objects.filter(pk=old.pk).update(
            status=Submission.FAILED, ignore_submission=True
        )
        self.assertEqual([r["id"] for r in self.rows()], [self.entry.pk])
        counts = self.url + "entries/counts/"
        self.assertEqual(self.client.get(counts).status_code, 403)
        self.client.force_authenticate(self.host)
        self.assertEqual(
            self.client.get(counts).data,
            {self.phase.pk: {"failed": 14, "finished": 1}},
        )
        match = self.rows(
            scope="all",
            team="STAR",
            method="road",
            status="finished",
            entry=self.entry.pk,
        )
        self.assertEqual(len(match), 1)
        self.assertEqual(
            match[0]["participant_team_members_email_ids"], [self.member.email]
        )
        self.assertEqual(
            self.rows(scope="all", team="star", status="failed"), []
        )
        self.assertEqual(self.rows(scope="all", method="nothing"), [])
        self.assertEqual(self.rows(scope="all", entry=old.pk), [])
        self.assertEqual(
            self.client.get(
                self.history, {"scope": "all", "entry": "bad"}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                self.history, {"scope": "all", "status": "unknown"}
            ).status_code,
            400,
        )

    def test_flag_and_restore_require_write_access_and_affect_the_original_leaderboard(
        self,
    ):
        Submission.objects.filter(pk=self.entry.pk).update(is_public=True)
        self.split.visibility = ChallengePhaseSplit.PUBLIC
        self.split.save()
        url = self.url + f"entries/{self.entry.pk}/"
        board = self.url + f"rankings/{self.split.pk}/"
        self.assertEqual(
            self.client.patch(
                url, {"is_flagged": True}, format="json"
            ).status_code,
            403,
        )
        self.client.force_authenticate(self.host)
        self.assertEqual(len(self.client.get(board).data["rows"]), 1)
        for flag in [True, False]:
            response = self.client.patch(
                url, {"is_flagged": flag}, format="json"
            )
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.rows(scope="all")[0]["is_flagged"], flag)
            self.assertEqual(
                len(self.client.get(board).data["rows"]), int(not flag)
            )
        self.assertEqual(
            self.client.patch(
                url, {"is_flagged": "false"}, format="json"
            ).status_code,
            400,
        )

    # Analytics and the history grid must agree on the same active phase rows.
    def test_grouped_filters_preserve_phase_and_visibility_before_pagination(
        self,
    ):
        self.client.force_authenticate(self.host)
        expected = {
            "in_progress": set(),
            "other": set(),
            "failed": set(),
            "finished": {self.entry.pk},
        }
        for state in [
            "queued",
            "submitted",
            "submitting",
            "running",
            "resuming",
            "partially_evaluated",
            "cancelled",
            "archived",
            "failed",
        ]:
            entry = self.submit()
            Submission.objects.filter(pk=entry.pk).update(status=state)
            group = (
                "other"
                if state in {"archived", "cancelled", "partially_evaluated"}
                else ("failed" if state == "failed" else "in_progress")
            )
            expected[group].add(entry.pk)
        ignored = self.submit()
        Submission.objects.filter(pk=ignored.pk).update(
            status="queued", ignore_submission=True
        )
        another = self.submit(phase=self.new_phase("Other"))
        Submission.objects.filter(pk=another.pk).update(status="running")
        for group, ids in expected.items():
            self.assertEqual(
                {row["id"] for row in self.rows(scope="all", status=group)},
                ids,
            )
        self.assertEqual(len(self.rows(scope="all", status="running")), 1)
        self.assertEqual(
            self.client.get(
                self.history, {"scope": "all", "status": "unknown"}
            ).status_code,
            400,
        )
