from datetime import timedelta
from unittest import mock

from django.conf import settings
from jobs.models import Submission
from jobs.scoring_outbox import (
    SCORING_PUBLISH_GRACE,
    queue_for_scoring,
    queue_pending_scoring,
)
from jobs.tasks import queue_pending_scoring_messages

from tests.unit.jobs.test_code_upload_pending import CodeUploadPendingTestCase

PUBLISH = "jobs.scoring_outbox.publish_submission_message"


class ScoringOutboxTest(CodeUploadPendingTestCase):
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
            pending.select_related.return_value = found
            return pending

        with mock.patch.object(
            Submission.objects, "filter", side_effect=filter_then_finish
        ):
            self.assertEqual(queue_pending_scoring(now=self.now), [])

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
