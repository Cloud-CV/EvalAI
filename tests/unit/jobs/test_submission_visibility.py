from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from challenges.models import Challenge, ChallengePhase
from django.contrib.auth.models import User
from django.db import DatabaseError, connections
from django.db.models import QuerySet
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from hosts.models import ChallengeHostTeam
from jobs.models import Submission
from jobs.serializers import SubmissionEditSerializer
from jobs.views import save_submission_selection
from participants.models import ParticipantTeam


class SubmissionSelectionTests(TransactionTestCase):
    def setUp(self):
        user = User.objects.create_user("participant")
        self.team = ParticipantTeam.objects.create(
            team_name="Team", created_by=user
        )
        host = ChallengeHostTeam.objects.create(
            team_name="Host", created_by=user
        )
        start = timezone.now() - timedelta(days=1)
        end = timezone.now() + timedelta(days=1)
        challenge = Challenge.objects.create(
            title="Visibility",
            creator=host,
            start_date=start,
            end_date=end,
        )
        self.phase = ChallengePhase.objects.create(
            name="Phase",
            codename="phase",
            challenge=challenge,
            start_date=start,
            end_date=end,
            test_annotation="labels.txt",
            is_restricted_to_select_one_submission=True,
            max_submissions=10,
            max_submissions_per_day=10,
            max_submissions_per_month=10,
        )
        self.candidates = [
            Submission.objects.create(
                participant_team=self.team,
                created_by=user,
                challenge_phase=self.phase,
                input_file=name,
                is_public=False,
            )
            for name in ("first.csv", "second.csv")
        ]

    def select(self, candidate, barrier=None):
        edit = SubmissionEditSerializer(data={"is_public": True}, partial=True)
        edit.is_valid(raise_exception=True)
        if barrier:
            barrier.wait(timeout=10)
        return save_submission_selection(
            edit, self.team, self.phase, candidate.pk
        )

    def test_failure_updating_previous_selection_rolls_back_the_new_selection(
        self,
    ):
        first, second = self.candidates
        self.select(first)
        with patch.object(
            QuerySet, "update", side_effect=DatabaseError
        ), self.assertRaises(DatabaseError):
            self.select(second)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(first.is_public)
        self.assertFalse(second.is_public)
        self.assertIsNone(second.when_made_public)

    def test_queued_upload_cannot_replace_a_newer_team_choice(self):
        upload, selected = self.candidates
        self.select(selected)
        edit = SubmissionEditSerializer(data={"is_public": True}, partial=True)
        edit.is_valid(raise_exception=True)
        result = save_submission_selection(
            edit, self.team, self.phase, upload.pk, after_upload=True
        )
        self.assertFalse(result.is_public)
        selected.refresh_from_db()
        self.assertTrue(selected.is_public)

    @skipUnlessDBFeature("has_select_for_update")
    def test_simultaneous_first_picks_leave_one_public_submission(self):
        ready = Barrier(2)

        def pick(candidate):
            try:
                return self.select(candidate, ready).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            selected = list(executor.map(pick, self.candidates))
        public = Submission.objects.get(
            participant_team=self.team,
            challenge_phase=self.phase,
            is_public=True,
        )
        self.assertIn(public.pk, selected)
        self.assertIsNotNone(public.when_made_public)
