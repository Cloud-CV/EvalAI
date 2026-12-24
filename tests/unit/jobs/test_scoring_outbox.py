from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs

from celery.exceptions import SoftTimeLimitExceeded
from challenges.models import PendingWorkerRollout
from django.conf import settings
from django.core.files.storage import Storage
from django.core.files.uploadedfile import SimpleUploadedFile
from jobs.models import Submission
from jobs.scoring_outbox import (
    SCORABLE_STATUSES,
    SCORING_PUBLISH_GRACE,
    queue_for_scoring,
    queue_pending_scoring,
)
from jobs.tasks import (
    download_file_and_publish_submission_message,
    queue_pending_scoring_messages,
)

from tests.unit.jobs.test_code_upload_pending import CodeUploadPendingTestCase

PUBLISH = "jobs.scoring_outbox.publish_submission_message"


class ScoringOutboxTest(CodeUploadPendingTestCase):
    @mock.patch(PUBLISH)
    @mock.patch("jobs.scoring_outbox.trigger_eks_node_autoscale")
    def test_hold_preserves_accepted_url_and_predictions_for_recovery(
        self, scale, publish
    ):
        hold = PendingWorkerRollout.objects.create(
            challenge=self.challenge, commit_id="a" * 40
        )
        self.submit_url()
        url_submission = Submission.objects.get(challenge_phase=self.phase)
        marked = self.pending_since(url_submission)
        self.assertIsNotNone(marked)
        saved = self.predictions_saved(ago=SCORING_PUBLISH_GRACE)
        queue_for_scoring(saved, saved.scoring_publish_pending_since)
        now = max(marked, self.now) + SCORING_PUBLISH_GRACE
        self.assertEqual(queue_pending_scoring(now=now), [])
        self.assertEqual(self.pending_since(url_submission), marked)
        publish.assert_not_called()
        scale.assert_not_called()
        hold.delete()
        self.assertCountEqual(
            queue_pending_scoring(now=now), [url_submission.pk, saved.pk]
        )
        self.assertEqual(publish.call_count, 2)
        self.assertIsNone(self.pending_since(saved))
        self.assertIsNone(self.pending_since(url_submission))

    def submit_url(self):
        self.challenge.is_static_dataset_code_upload = False
        self.challenge.is_docker_based = False
        self.challenge.save()
        with mock.patch(
            "jobs.tasks.get_participant_team_id_of_user_for_a_challenge",
            return_value=self.participant_team.pk,
        ), mock.patch(
            "jobs.tasks.get_file_from_url",
            return_value=SimpleUploadedFile("predictions.json", b"{}"),
        ):
            download_file_and_publish_submission_message(
                {
                    "file_url": "https://files.invalid/predictions.json",
                    "method_name": "Test method",
                    "method_description": "Description",
                    "project_url": "https://example.org/project",
                    "publication_url": "https://example.org/paper",
                },
                self.user.pk,
                "POST",
                self.phase.pk,
            )

    @mock.patch(PUBLISH)
    @mock.patch(
        "jobs.s3_retention.should_tag_submission_artifacts", return_value=True
    )
    def test_managed_input_carries_retention_even_if_upload_is_interrupted(
        self, should_tag, publish
    ):
        writes = []

        class InterruptedStorage(Storage):
            object_parameters = {"CacheControl": "private"}

            def exists(self, name):
                return False

            def _save(self, name, content):
                writes.append((name, self.object_parameters))
                raise SoftTimeLimitExceeded

        storage = InterruptedStorage()
        field = Submission._meta.get_field("input_file")
        with mock.patch.object(field, "storage", storage), self.assertRaises(
            SoftTimeLimitExceeded
        ):
            self.submit_url()
        publish.assert_not_called()
        self.assertFalse(
            Submission.objects.filter(challenge_phase=self.phase).exists()
        )
        self.assertEqual(len(writes), 1)
        name, parameters = writes[0]
        tags = parse_qs(parameters["Tagging"])
        self.assertEqual(tags["challenge-phase-id"], [str(self.phase.pk)])
        self.assertEqual(
            tags["retention-tier"],
            [self.phase.submission_artifact_retention_policy],
        )
        self.assertIn("submission_" + tags["submission-id"][0] + "/", name)
        self.assertEqual(parameters["CacheControl"], "private")
        self.assertEqual(
            storage.object_parameters, {"CacheControl": "private"}
        )

    @mock.patch(PUBLISH)
    def test_url_dispatch_that_times_out_replays_only_the_saved_submission(
        self, publish
    ):
        publish.side_effect = SoftTimeLimitExceeded
        with self.assertRaises(SoftTimeLimitExceeded):
            self.submit_url()
        submission = Submission.objects.get(challenge_phase=self.phase)
        self.assertIsNotNone(submission.scoring_publish_pending_since)
        publish.side_effect = None
        recover_at = (
            submission.scoring_publish_pending_since + SCORING_PUBLISH_GRACE
        )
        self.assertEqual(
            queue_pending_scoring(now=recover_at), [submission.pk]
        )
        self.assertEqual(publish.call_count, 2)
        self.assertEqual(publish.call_args_list[0], publish.call_args_list[1])
        self.assertIsNone(self.pending_since(submission))

    @mock.patch(PUBLISH)
    def test_recovery_does_not_dispatch_a_running_url_submission(
        self, publish
    ):
        self.make_submission(
            Submission.RUNNING,
            scoring_publish_pending_since=self.now - SCORING_PUBLISH_GRACE,
        )
        self.assertEqual(queue_pending_scoring(now=self.now), [])
        publish.assert_not_called()

    def predictions_saved(self, status=Submission.RUNNING, ago=None):
        """A submission whose upload saved its predictions and stopped
        before it queued them for scoring."""
        return self.make_submission(
            status,
            submission_input_file="predictions.json",
            scoring_publish_pending_since=self.now - (ago or timedelta()),
        )

    def pending_since(self, submission):
        submission.refresh_from_db()
        return submission.scoring_publish_pending_since

    @mock.patch(PUBLISH)
    def test_a_resumed_attempt_keeps_its_identity_on_redelivery(self, publish):
        submission = self.predictions_saved(ago=SCORING_PUBLISH_GRACE)
        submission.rerun_resumed_at = self.now
        submission.save(update_fields=["rerun_resumed_at"])
        self.assertEqual(queue_pending_scoring(now=self.now), [submission.pk])
        self.assertGreater(submission.evaluation_attempt, 0)
        self.assertEqual(
            publish.call_args.args[0]["evaluation_attempt"],
            submission.evaluation_attempt,
        )

    @mock.patch(PUBLISH)
    def test_a_lost_message_is_queued_once_its_upload_has_ended(
        self, mock_publish
    ):
        submission = self.predictions_saved()

        early = self.now + SCORING_PUBLISH_GRACE - timedelta(seconds=1)
        self.assertEqual(queue_pending_scoring(now=early), [])
        mock_publish.assert_not_called()

        later = self.now + SCORING_PUBLISH_GRACE
        self.assertEqual(queue_pending_scoring(now=later), [submission.pk])
        mock_publish.assert_called_once_with(
            {
                "challenge_pk": self.challenge.pk,
                "phase_pk": self.phase.pk,
                "submission_pk": submission.pk,
                "is_static_dataset_code_upload_submission": False,
            }
        )
        self.assertIsNone(self.pending_since(submission))

        # Queued messages are not queued again.
        self.assertEqual(
            queue_pending_scoring(now=later + SCORING_PUBLISH_GRACE), []
        )
        mock_publish.assert_called_once()

    @mock.patch(PUBLISH)
    def test_a_message_that_still_fails_is_tried_again_later(
        self, mock_publish
    ):
        submission = self.predictions_saved(ago=SCORING_PUBLISH_GRACE)
        mock_publish.side_effect = Exception("SQS unavailable")

        with mock.patch("jobs.scoring_outbox.logger") as mock_logger:
            self.assertEqual(queue_pending_scoring(now=self.now), [])
        mock_logger.exception.assert_called_once()
        # Claimed: the next run within the grace leaves it alone.
        self.assertEqual(self.pending_since(submission), self.now)
        self.assertEqual(queue_pending_scoring(now=self.now), [])
        self.assertEqual(mock_publish.call_count, 1)

        mock_publish.side_effect = None
        later = self.now + SCORING_PUBLISH_GRACE
        self.assertEqual(queue_pending_scoring(now=later), [submission.pk])
        self.assertIsNone(self.pending_since(submission))

    @mock.patch(PUBLISH)
    def test_a_submission_no_longer_waiting_to_be_scored_is_left(
        self, mock_publish
    ):
        for status in (
            Submission.FINISHED,
            Submission.FAILED,
            Submission.CANCELLED,
            Submission.PARTIALLY_EVALUATED,
        ):
            self.predictions_saved(status=status, ago=SCORING_PUBLISH_GRACE)
        waiting = [
            self.predictions_saved(status=status, ago=SCORING_PUBLISH_GRACE)
            for status in (
                Submission.SUBMITTED,
                Submission.QUEUED,
                Submission.RUNNING,
            )
        ]

        queued = queue_pending_scoring(now=self.now)

        self.assertCountEqual(queued, [s.pk for s in waiting])
        self.assertEqual(mock_publish.call_count, len(waiting))

    @mock.patch(PUBLISH)
    def test_a_submission_scored_after_the_query_is_not_queued(
        self, mock_publish
    ):
        """It finished between the task's query and its claim."""
        submission = self.predictions_saved(ago=SCORING_PUBLISH_GRACE)
        real_filter = Submission.objects.filter

        def filter_then_finish(*args, **kwargs):
            queryset = real_filter(*args, **kwargs)
            if "scoring_publish_pending_since__lte" not in kwargs:
                return queryset
            found = list(queryset)
            real_filter(pk=submission.pk).update(status=Submission.FINISHED)
            pending = mock.MagicMock()
            pending.exclude.return_value.select_related.return_value = found
            return pending

        with mock.patch.object(
            Submission.objects, "filter", side_effect=filter_then_finish
        ) as query:
            self.assertEqual(queue_pending_scoring(now=self.now), [])

        query.assert_any_call(
            pk=submission.pk,
            status__in=SCORABLE_STATUSES,
            scoring_publish_pending_since=submission.scoring_publish_pending_since,
        )
        mock_publish.assert_not_called()

    @mock.patch(PUBLISH)
    def test_a_newer_runs_mark_is_kept(self, mock_publish):
        """A resumed run uploaded meanwhile: its own message is pending."""
        submission = self.predictions_saved()
        newer = self.now + timedelta(minutes=1)
        Submission.objects.filter(pk=submission.pk).update(
            scoring_publish_pending_since=newer
        )

        queue_for_scoring(submission, self.now)

        mock_publish.assert_called_once()
        self.assertEqual(self.pending_since(submission), newer)

    @mock.patch("jobs.tasks.queue_pending_scoring", return_value=[1, 2])
    def test_the_scheduled_task_runs_the_outbox(self, mock_queue):
        self.assertEqual(queue_pending_scoring_messages(), 2)
        mock_queue.assert_called_once_with()
        (entry,) = [
            entry
            for entry in settings.CELERY_BEAT_SCHEDULE.values()
            if entry["task"] == "jobs.tasks.queue_pending_scoring_messages"
        ]
        self.assertLessEqual(entry["schedule"], SCORING_PUBLISH_GRACE)
