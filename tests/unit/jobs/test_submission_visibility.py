from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from challenges.models import Challenge, ChallengePhase
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connections
from django.db.models import QuerySet
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from hosts.models import ChallengeHostTeam
from jobs.models import Submission
from jobs.selection import (
    confirm_upload_selection,
    recover_upload_selections,
    remember_upload_selection,
    reserve_upload_selection,
    save_submission_selection,
)
from jobs.serializers import SubmissionEditSerializer
from participants.models import ParticipantTeam, PendingUploadSelection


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
            leaderboard_public=True,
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

    def finish_upload(self, upload, revision):
        edit = SubmissionEditSerializer(data={"is_public": True}, partial=True)
        edit.is_valid(raise_exception=True)
        return save_submission_selection(
            edit, self.team, self.phase, upload.pk, upload_version=revision
        )

    def test_queued_upload_cannot_replace_a_newer_team_choice(self):
        upload, selected = self.candidates
        revision = reserve_upload_selection(self.team, self.phase)
        self.select(selected)
        result = self.finish_upload(upload, revision)
        self.assertFalse(result.is_public)
        selected.refresh_from_db()
        self.assertTrue(selected.is_public)

    def test_reselecting_the_same_result_during_dispatch_keeps_it_public(self):
        selected, upload = self.candidates
        first = self.select(selected)
        # The initial publication precedes the upload.
        issued = first.when_made_public - timedelta(seconds=2)
        Submission.objects.filter(pk=selected.pk).update(
            when_made_public=issued
        )
        revision = reserve_upload_selection(self.team, self.phase)
        self.select(selected)
        result = self.finish_upload(upload, revision)
        selected.refresh_from_db()
        self.assertTrue(selected.is_public)
        self.assertFalse(result.is_public)
        self.assertEqual(selected.when_made_public, issued)

    def test_keep_private_during_dispatch_overrides_the_upload_choice(self):
        upload = self.candidates[0]
        revision = reserve_upload_selection(self.team, self.phase)
        edit = SubmissionEditSerializer(
            data={"is_public": False}, partial=True
        )
        edit.is_valid(raise_exception=True)
        save_submission_selection(edit, self.team, self.phase, upload.pk)
        result = self.finish_upload(upload, revision)
        self.assertFalse(result.is_public)
        self.assertIsNone(result.when_made_public)

    def test_an_unconfirmed_upload_cannot_veto_an_accepted_choice(self):
        older = reserve_upload_selection(self.team, self.phase)
        newer = reserve_upload_selection(self.team, self.phase)
        first, second = self.candidates
        self.assertTrue(self.finish_upload(first, older).is_public)
        self.assertTrue(self.finish_upload(second, newer).is_public)
        self.assertFalse(self.finish_upload(first, older).is_public)

    def test_older_dispatch_finishing_last_cannot_override_a_newer_acceptance(
        self,
    ):
        older = reserve_upload_selection(self.team, self.phase)
        newer = reserve_upload_selection(self.team, self.phase)
        first, second = self.candidates
        self.assertTrue(self.finish_upload(second, newer).is_public)
        self.assertFalse(self.finish_upload(first, older).is_public)

    def test_selection_during_file_storage_survives_the_post_save_signal(self):
        original = self.candidates[0]
        self.select(original)
        storage = Submission._meta.get_field("input_file").storage

        def choose_upload(name, content):
            upload = Submission.objects.latest("pk")
            self.select(upload)
            return name

        with patch.object(storage, "_save", side_effect=choose_upload):
            uploaded = Submission.objects.create(
                participant_team=self.team,
                created_by=original.created_by,
                challenge_phase=self.phase,
                input_file=SimpleUploadedFile("selected.txt", b"example"),
                is_public=False,
            )
        original.refresh_from_db()
        uploaded.refresh_from_db()
        self.assertTrue(uploaded.input_file)
        self.assertFalse(original.is_public)
        self.assertTrue(uploaded.is_public)
        self.assertIsNotNone(uploaded.when_made_public)

    def test_unrelated_changes_do_not_cancel_an_upload_choice(self):
        upload = self.candidates[0]
        revision = reserve_upload_selection(self.team, self.phase)
        other = ParticipantTeam.objects.create(
            team_name="Other", created_by=self.team.created_by
        )
        reserve_upload_selection(other, self.phase)
        edit = SubmissionEditSerializer(
            data={"method_name": "updated"}, partial=True
        )
        edit.is_valid(raise_exception=True)
        save_submission_selection(edit, self.team, self.phase, upload.pk)
        result = self.finish_upload(upload, revision)
        self.assertTrue(result.is_public)
        self.assertEqual(result.method_name, "updated")

    def test_recovery_does_not_override_a_private_edit_or_publish_a_failed_upload(
        self,
    ):
        previous, upload = self.candidates
        self.select(previous)
        pending = remember_upload_selection(
            upload, reserve_upload_selection(self.team, self.phase)
        )
        edit = SubmissionEditSerializer(
            data={"is_public": False}, partial=True
        )
        edit.is_valid(raise_exception=True)
        save_submission_selection(edit, self.team, self.phase, upload.pk)
        self.assertFalse(PendingUploadSelection.objects.exists())
        # A recovery pass may have read the pending row just before the edit.
        self.assertFalse(confirm_upload_selection(pending).is_public)
        remember_upload_selection(
            upload, reserve_upload_selection(self.team, self.phase)
        )
        Submission.objects.filter(pk=upload.pk).update(
            status=Submission.FAILED
        )
        recover_upload_selections()
        previous.refresh_from_db()
        upload.refresh_from_db()
        self.assertTrue(previous.is_public)
        self.assertFalse(upload.is_public)
        self.assertFalse(PendingUploadSelection.objects.exists())

    def test_rolled_back_recovery_keeps_the_pending_choice_for_retry(self):
        previous, upload = self.candidates
        self.select(previous)
        remember_upload_selection(
            upload, reserve_upload_selection(self.team, self.phase)
        )
        Submission.objects.filter(pk=upload.pk).update(
            status=Submission.FINISHED
        )
        with patch.object(QuerySet, "update", side_effect=DatabaseError):
            recover_upload_selections()
        previous.refresh_from_db()
        upload.refresh_from_db()
        self.assertTrue(previous.is_public)
        self.assertFalse(upload.is_public)
        self.assertTrue(PendingUploadSelection.objects.exists())
        recover_upload_selections()
        previous.refresh_from_db()
        upload.refresh_from_db()
        self.assertFalse(previous.is_public)
        self.assertTrue(upload.is_public)
        self.assertFalse(PendingUploadSelection.objects.exists())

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
