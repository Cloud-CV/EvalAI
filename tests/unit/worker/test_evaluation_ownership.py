import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from challenges.models import Challenge, ChallengePhase
from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from hosts.models import ChallengeHostTeam
from jobs.evaluation import (
    EvaluationOwnershipLost,
    check_evaluation_owner,
    evaluation_is_current,
    evaluation_lock,
)
from jobs.models import EvaluationLease, Submission
from participants.models import ParticipantTeam

from scripts.workers import submission_worker


class EvaluationOwnershipTest(TransactionTestCase):
    def setUp(self):
        user = User.objects.create(username="scorer")
        challenge = Challenge.objects.create(
            title="Example",
            creator=ChallengeHostTeam.objects.create(
                team_name="Hosts", created_by=user
            ),
            remote_evaluation=False,
        )
        self.phase = ChallengePhase.objects.create(
            challenge=challenge,
            name="Test",
            codename="test",
            start_date=timezone.now() - timedelta(days=1),
            end_date=timezone.now() + timedelta(days=1),
            max_submissions=10,
            max_submissions_per_day=10,
            max_submissions_per_month=10,
            disable_logs=True,
        )
        self.submission = Submission.objects.create(
            participant_team=ParticipantTeam.objects.create(
                team_name="Team", created_by=user
            ),
            challenge_phase=self.phase,
            created_by=user,
            input_file="example.txt",
        )

    def another_submission(self):
        return Submission.objects.create(
            participant_team=self.submission.participant_team,
            challenge_phase=self.phase,
            created_by=self.submission.created_by,
            input_file="other.txt",
        )

    def test_two_abandoned_evaluations_can_recover_with_one_slot(self):
        challenge = self.phase.challenge
        challenge.max_concurrent_submission_evaluation = 1
        challenge.save()
        rows = [self.submission, self.another_submission()]
        messages = []
        for row in rows:
            Submission.objects.filter(pk=row.pk).update(
                status=Submission.RUNNING, started_at=timezone.now()
            )
            EvaluationLease.objects.create(
                submission=row,
                owner=uuid4(),
                expires_at=timezone.now() - timedelta(seconds=1),
            )
            messages.append(Mock(body=json.dumps({"submission_pk": row.pk})))

        def complete(message):
            Submission.objects.filter(pk=message["submission_pk"]).update(
                status=Submission.FINISHED
            )

        with self.settings(DEBUG=False, TEST=False), patch.multiple(
            submission_worker,
            GracefulKiller=Mock(return_value=SimpleNamespace(kill_now=True)),
            delete_old_temp_directories=Mock(),
            create_dir_as_python_package=Mock(),
            load_challenge_and_return_max_submissions=Mock(
                return_value=(1, challenge)
            ),
            process_submission_message=Mock(side_effect=complete),
        ), patch.object(submission_worker, "get_or_create_sqs_queue") as queue:
            queue.return_value.receive_messages.return_value = messages
            submission_worker.main()
        for row, message in zip(rows, messages):
            row.refresh_from_db()
            self.assertEqual(row.status, Submission.FINISHED)
            message.delete.assert_called_once_with()

    def test_one_live_claim_reserves_a_slot_even_before_scoring(self):
        challenge = self.phase.challenge
        challenge.max_concurrent_submission_evaluation = 1
        challenge.save()
        other = self.another_submission()
        Submission.objects.filter(pk=other.pk).update(
            status=Submission.RUNNING, started_at=timezone.now()
        )
        EvaluationLease.objects.create(
            submission=other,
            owner=uuid4(),
            expires_at=timezone.now() - timedelta(seconds=1),
        )

        def claim_other():
            try:
                with evaluation_lock(
                    other.pk, limited_challenge_id=challenge.pk
                ) as acquired:
                    return acquired
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with evaluation_lock(
                self.submission.pk, limited_challenge_id=challenge.pk
            ) as acquired:
                self.assertTrue(acquired)
                self.assertFalse(pool.submit(claim_other).result(timeout=10))
            self.assertTrue(pool.submit(claim_other).result(timeout=10))

    def test_simultaneous_admissions_cannot_share_the_last_slot(self):
        challenge = self.phase.challenge
        challenge.max_concurrent_submission_evaluation = 1
        challenge.save()
        rows = [self.submission, self.another_submission()]
        ready, checked = Barrier(2, timeout=10), Barrier(2, timeout=10)

        def claim(pk):
            try:
                ready.wait()
                with evaluation_lock(
                    pk, limited_challenge_id=challenge.pk
                ) as acquired:
                    checked.wait()
                    return acquired
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(
                pool.map(claim, [row.pk for row in rows]), [True, False]
            )

    def test_external_job_without_a_hosted_claim_retains_its_slot(self):
        challenge = self.phase.challenge
        challenge.max_concurrent_submission_evaluation = 1
        challenge.remote_evaluation = True
        challenge.save()
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.RUNNING, started_at=timezone.now()
        )
        other = self.another_submission()
        with evaluation_lock(
            other.pk, limited_challenge_id=challenge.pk
        ) as acquired:
            self.assertFalse(acquired)

    def test_owner_must_still_hold_the_lease_after_downloading(self):
        row = self.submission
        message = {
            "submission_pk": row.pk,
            "challenge_pk": self.phase.challenge_id,
            "phase_pk": self.phase.pk,
        }
        with evaluation_lock(
            row.pk
        ) as acquired, TemporaryDirectory() as folder, patch.multiple(
            submission_worker,
            SUBMISSION_DATA_DIR=folder + "/submission_{submission_id}",
            PHASE_ANNOTATION_FILE_NAME_MAP={
                self.phase.challenge_id: {self.phase.pk: "test"}
            },
        ), patch.object(
            submission_worker, "extract_submission_data", return_value=row
        ):
            self.assertTrue(acquired)
            EvaluationLease.objects.filter(pk=row.pk).update(owner=uuid4())
            with self.assertRaises(EvaluationOwnershipLost):
                submission_worker.process_submission_message(message)
            row.refresh_from_db()
            self.assertEqual(row.status, Submission.SUBMITTED)
            self.assertIsNone(row.started_at)

    def test_failed_input_removes_partial_files_and_releases_lease(self):
        def interrupted():
            yield b"partial"
            raise OSError("input interrupted")

        message = json.dumps(
            {
                "submission_pk": self.submission.pk,
                "challenge_pk": self.phase.challenge_id,
                "phase_pk": self.phase.pk,
            }
        )
        with TemporaryDirectory() as root, patch.multiple(
            submission_worker,
            SUBMISSION_DATA_DIR=root + "/{submission_id}",
            SUBMISSION_INPUT_FILE_PATH=root + "/{submission_id}/{input_file}",
        ), patch.object(submission_worker.requests, "get") as get:
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = interrupted()
            self.assertFalse(
                submission_worker.process_submission_callback(message)
            )
            self.assertEqual(list(Path(root).iterdir()), [])
            self.assertFalse(EvaluationLease.objects.exists())
            self.submission.refresh_from_db()
            self.assertEqual(self.submission.status, Submission.SUBMITTED)

    def test_completed_static_submission_cannot_restart(self):
        challenge = self.phase.challenge
        challenge.is_static_dataset_code_upload = True
        challenge.save()
        self.submission.status = Submission.FINISHED
        self.submission.submission_input_file = "completed.txt"
        self.submission.save()
        with patch.object(
            submission_worker, "download_and_extract_file"
        ) as fetch:
            self.assertIsNone(
                submission_worker.extract_submission_data(self.submission.pk)
            )
            fetch.assert_not_called()
        self.assertFalse(
            submission_worker._start_submission(self.submission, None)
        )
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.FINISHED)

    @patch.object(submission_worker, "trigger_eks_node_autoscale")
    @patch.object(submission_worker, "download_and_extract_file")
    def test_live_evaluator_keeps_ownership_after_disconnect(
        self, download, scale
    ):
        phase = self.phase
        message = json.dumps(
            {
                "submission_pk": self.submission.pk,
                "challenge_pk": phase.challenge_id,
                "phase_pk": phase.pk,
            }
        )
        entered, finish = Event(), Event()
        calls = []

        def score(*args, **kwargs):
            calls.append(phase.pk)
            if len(calls) == 1:
                connection.close()
                entered.set()
                finish.wait(10)
            return {"result": []}

        def deliver():
            try:
                return submission_worker.process_submission_callback(message)
            finally:
                connections.close_all()

        with TemporaryDirectory() as folder, patch.multiple(
            submission_worker,
            SUBMISSION_DATA_DIR=folder + "/submission_{submission_id}",
            PHASE_ANNOTATION_FILE_NAME_MAP={
                phase.challenge_id: {phase.pk: "example.txt"}
            },
            EVALUATION_SCRIPTS={
                phase.challenge_id: SimpleNamespace(evaluate=score)
            },
        ), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(deliver)
            try:
                self.assertTrue(entered.wait(10))
                self.assertFalse(
                    submission_worker.process_submission_callback(message)
                )
                self.assertEqual(calls, [phase.pk])
                download.assert_called_once()
            finally:
                finish.set()
            self.assertTrue(first.result(timeout=10))
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.FINISHED)

    def deliver(self, pk):
        try:
            return submission_worker.process_submission_callback(
                json.dumps({"submission_pk": pk})
            )
        finally:
            connections.close_all()

    @patch.object(submission_worker, "process_submission_message")
    def test_busy_delivery_stays_queued_and_other_submissions_proceed(
        self, process
    ):
        first = self.submission.pk
        other = self.another_submission().pk
        with ThreadPoolExecutor(max_workers=1) as pool:
            with evaluation_lock(first) as acquired:
                self.assertTrue(acquired)
                self.assertFalse(
                    pool.submit(self.deliver, first).result(timeout=10)
                )
                process.assert_not_called()
                self.assertTrue(
                    pool.submit(self.deliver, other).result(timeout=10)
                )
                process.assert_called_once_with({"submission_pk": other})
            self.assertTrue(
                pool.submit(self.deliver, first).result(timeout=10)
            )
            process.assert_called_with({"submission_pk": first})

    @patch.object(submission_worker, "process_submission_message")
    def test_expired_owner_can_be_replaced_and_deleted_row_acked(
        self, process
    ):
        pk = self.submission.pk
        EvaluationLease.objects.create(
            submission=self.submission,
            owner=uuid4(),
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertTrue(self.deliver(pk))
        process.assert_called_once_with({"submission_pk": pk})
        self.assertFalse(EvaluationLease.objects.exists())
        self.submission.delete()
        self.assertTrue(self.deliver(pk))
        process.assert_called_once()

    def test_stale_worker_cannot_renew_or_release_replacement(self):
        pk = self.submission.pk
        replacement = uuid4()
        with evaluation_lock(pk):
            EvaluationLease.objects.filter(pk=pk).update(owner=replacement)
            with self.assertRaises(EvaluationOwnershipLost):
                check_evaluation_owner()
            self.assertFalse(evaluation_is_current())
        self.assertEqual(EvaluationLease.objects.get(pk=pk).owner, replacement)

    def test_local_deadline_stops_scorer_before_expiry_when_renewal_stalls(
        self,
    ):
        with patch("jobs.evaluation.monotonic", return_value=0) as clock:
            with evaluation_lock(self.submission.pk):
                self.assertTrue(evaluation_is_current())
                clock.return_value = 119
                self.assertFalse(evaluation_is_current())

    @patch.object(submission_worker, "trigger_eks_node_autoscale")
    @patch.object(submission_worker, "download_and_extract_file")
    def test_uncertain_remote_dispatch_waits_for_reconciliation(
        self, download, scale
    ):
        challenge = self.phase.challenge
        challenge.remote_evaluation = True
        challenge.max_concurrent_submission_evaluation = 1
        challenge.save()
        message = json.dumps(
            {
                "submission_pk": self.submission.pk,
                "challenge_pk": challenge.pk,
                "phase_pk": self.phase.pk,
            }
        )
        with TemporaryDirectory() as folder, patch.multiple(
            submission_worker,
            SUBMISSION_DATA_DIR=folder + "/submission_{submission_id}",
            PHASE_ANNOTATION_FILE_NAME_MAP={
                challenge.pk: {self.phase.pk: "example.txt"}
            },
        ), patch.object(submission_worker, "EVALUATION_SCRIPTS") as scripts:
            handoff = scripts.__getitem__.return_value.evaluate
            with patch.object(
                submission_worker, "record_remote_handoff", side_effect=OSError
            ):
                self.assertFalse(
                    submission_worker.process_submission_callback(message)
                )
            self.submission.refresh_from_db()
            started = self.submission.started_at
            self.assertIsNotNone(started)
            self.assertFalse(
                submission_worker.process_submission_callback(message)
            )
            self.submission.refresh_from_db()
            self.assertEqual(self.submission.started_at, started)
            self.assertEqual(self.submission.status, Submission.RUNNING)
            handoff.assert_called_once()
            download.assert_called_once()
            other = self.another_submission()
            with evaluation_lock(
                other.pk, limited_challenge_id=challenge.pk
            ) as acquired:
                self.assertFalse(acquired)
            Submission.objects.filter(pk=self.submission.pk).update(
                status=Submission.FINISHED
            )
            self.assertTrue(
                submission_worker.process_submission_callback(message)
            )
            with evaluation_lock(
                other.pk, limited_challenge_id=challenge.pk
            ) as acquired:
                self.assertTrue(acquired)
            handoff.assert_called_once()

    @patch.object(submission_worker, "trigger_eks_node_autoscale")
    @patch.object(submission_worker, "download_and_extract_file")
    def test_remote_handoff_is_skipped_on_redelivery_but_not_resume(
        self, download, scale
    ):
        phase = self.phase
        challenge = phase.challenge
        challenge.remote_evaluation = True
        challenge.save()
        message = json.dumps(
            {
                "submission_pk": self.submission.pk,
                "challenge_pk": challenge.pk,
                "phase_pk": phase.pk,
            }
        )
        with TemporaryDirectory() as folder, patch.multiple(
            submission_worker,
            SUBMISSION_DATA_DIR=folder + "/submission_{submission_id}",
            PHASE_ANNOTATION_FILE_NAME_MAP={
                challenge.pk: {phase.pk: "example.txt"}
            },
        ), patch.object(submission_worker, "EVALUATION_SCRIPTS") as scripts:
            handoff = scripts.__getitem__.return_value.evaluate
            for _ in range(2):
                self.assertTrue(
                    submission_worker.process_submission_callback(message)
                )
            handoff.assert_called_once()
            download.assert_called_once()
            self.submission.refresh_from_db()
            self.assertEqual(self.submission.status, Submission.RUNNING)
            self.submission.status = Submission.RESUMING
            self.submission.rerun_resumed_at = timezone.now()
            self.submission.save()
            self.assertTrue(
                submission_worker.process_submission_callback(message)
            )
            self.assertEqual(handoff.call_count, 2)
