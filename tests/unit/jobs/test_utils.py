import unittest
from datetime import datetime, timezone
from unittest import TestCase, mock
from unittest.mock import MagicMock, Mock, patch

from jobs.utils import (
    calculate_distinct_sorted_leaderboard_data,
    get_leaderboard_data_model,
    get_remaining_submission_for_a_phase,
    handle_submission_rerun,
    handle_submission_resume,
    reorder_submissions_comparator_to_key,
    response_if_submissions_paused,
    start_of_next_month,
)
from jobs.views import _compute_remaining_limits
from rest_framework import status


class TestUtils(unittest.TestCase):
    @patch("challenges.models.LeaderboardData.objects.exclude")
    @patch("challenges.models.LeaderboardData.objects.filter")
    def test_calculate_distinct_sorted_leaderboard_data(
        self, mock_filter, mock_exclude
    ):
        mock_user = MagicMock()
        mock_challenge_obj = MagicMock()
        mock_challenge_phase_split = MagicMock()
        mock_leaderboard_data = MagicMock()
        mock_filter.return_value = mock_leaderboard_data
        mock_leaderboard_data.exclude.return_value = mock_leaderboard_data
        mock_leaderboard_data.filter.return_value = mock_leaderboard_data
        mock_leaderboard_data.order_by.return_value = mock_leaderboard_data
        mock_leaderboard_data.annotate.return_value = mock_leaderboard_data
        mock_leaderboard_data.values.return_value = []

        (
            leaderboard_data,
            status_code,
        ) = calculate_distinct_sorted_leaderboard_data(
            mock_user,
            mock_challenge_obj,
            mock_challenge_phase_split,
            True,
            "order_by",
        )
        self.assertEqual(status_code, 200)

    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_get_remaining_submission_for_a_phase_max_limit(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
    ):
        mock_user = MagicMock()
        mock_challenge_phase = MagicMock()
        mock_challenge_phase.max_submissions = 1
        mock_challenge_phase.max_submissions_per_month = 5
        mock_challenge_phase.max_submissions_per_day = 2
        mock_get_challenge_phase_model.return_value = mock_challenge_phase
        mock_get_team_id.return_value = 123

        mock_qs = MagicMock()
        mock_qs.count.return_value = 1
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs

        response, status_code = get_remaining_submission_for_a_phase(
            mock_user, 1, 1
        )
        self.assertEqual(status_code, 200)
        self.assertTrue(response["submission_limit_exceeded"])
        self.assertIn(
            "You have exhausted maximum submission limit!", response["message"]
        )

    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_get_remaining_submission_for_a_phase_monthly_and_daily_limit(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
    ):
        # Setup mocks
        mock_user = MagicMock()
        mock_challenge_phase = MagicMock()
        mock_challenge_phase.max_submissions = 10
        mock_challenge_phase.max_submissions_per_month = 2
        mock_challenge_phase.max_submissions_per_day = 1
        mock_get_challenge_phase_model.return_value = mock_challenge_phase
        mock_get_team_id.return_value = 123

        mock_qs = MagicMock()
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs

        mock_qs.count.side_effect = [1, 2, 0]
        response, status_code = get_remaining_submission_for_a_phase(
            mock_user, 1, 1
        )
        self.assertEqual(status_code, 200)
        self.assertIn(
            "You have exhausted this month's submission limit!",
            response["message"],
        )
        self.assertIn("remaining_time", response)

        mock_qs.count.side_effect = [1, 2, 1]
        response, status_code = get_remaining_submission_for_a_phase(
            mock_user, 1, 1
        )
        self.assertEqual(status_code, 200)
        self.assertIn(
            "Both daily and monthly submission limits are exhausted!",
            response["message"],
        )
        self.assertIn("remaining_time", response)

    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_get_remaining_submission_for_a_phase_both_monthly_and_daily_limit(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
    ):
        mock_user = MagicMock()
        mock_challenge_phase = MagicMock()
        mock_challenge_phase.max_submissions = 10
        mock_challenge_phase.max_submissions_per_month = 2
        mock_challenge_phase.max_submissions_per_day = 1
        mock_get_challenge_phase_model.return_value = mock_challenge_phase
        mock_get_team_id.return_value = 123

        mock_qs = MagicMock()

        mock_qs.count.side_effect = [1, 2, 1]
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs

        response, status_code = get_remaining_submission_for_a_phase(
            mock_user, 1, 1
        )
        self.assertEqual(status_code, 200)

        mock_qs.count.side_effect = [1, 2, 2]
        response, status_code = get_remaining_submission_for_a_phase(
            mock_user, 1, 1
        )
        self.assertEqual(status_code, 200)
        self.assertIn(
            "Both daily and monthly submission limits are exhausted!",
            response["message"],
        )
        self.assertIn("remaining_time", response)

    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_get_remaining_submission_for_a_phase_with_prefetched_phase(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
    ):
        """Test that passing a pre-fetched challenge_phase avoids N+1 queries."""
        mock_user = MagicMock()
        mock_challenge_phase = MagicMock()
        mock_challenge_phase.max_submissions = 10
        mock_challenge_phase.max_submissions_per_month = 5
        mock_challenge_phase.max_submissions_per_day = 2
        mock_get_team_id.return_value = 123

        mock_qs = MagicMock()
        mock_qs.count.return_value = 0
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs

        response, status_code = get_remaining_submission_for_a_phase(
            mock_user, 1, 1, challenge_phase=mock_challenge_phase
        )

        self.assertEqual(status_code, 200)
        mock_get_challenge_phase_model.assert_not_called()
        self.assertIn("remaining_submissions_count", response)
        self.assertEqual(response["remaining_submissions_count"], 10)

    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_get_remaining_submission_for_a_phase_without_prefetched_phase(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
    ):
        """Test backward compatibility - when challenge_phase is not passed, it's fetched."""
        mock_user = MagicMock()
        mock_challenge_phase = MagicMock()
        mock_challenge_phase.max_submissions = 10
        mock_challenge_phase.max_submissions_per_month = 5
        mock_challenge_phase.max_submissions_per_day = 2
        mock_get_challenge_phase_model.return_value = mock_challenge_phase
        mock_get_team_id.return_value = 123

        mock_qs = MagicMock()
        mock_qs.count.return_value = 0
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs

        response, status_code = get_remaining_submission_for_a_phase(
            mock_user, 1, 1
        )

        self.assertEqual(status_code, 200)
        mock_get_challenge_phase_model.assert_called_once_with(1)
        self.assertIn("remaining_submissions_count", response)

    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_get_remaining_submission_with_prefetched_participant_team_pk(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
    ):
        """Test that passing participant_team_pk skips the DB lookup."""
        mock_user = MagicMock()
        mock_challenge_phase = MagicMock()
        mock_challenge_phase.max_submissions = 10
        mock_challenge_phase.max_submissions_per_month = 5
        mock_challenge_phase.max_submissions_per_day = 2

        mock_qs = MagicMock()
        mock_qs.count.return_value = 0
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs

        response, status_code = get_remaining_submission_for_a_phase(
            mock_user,
            1,
            1,
            challenge_phase=mock_challenge_phase,
            participant_team_pk=456,
        )

        self.assertEqual(status_code, 200)
        mock_get_team_id.assert_not_called()
        mock_get_challenge_phase_model.assert_not_called()
        self.assertIn("remaining_submissions_count", response)
        self.assertEqual(response["remaining_submissions_count"], 10)

    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_get_remaining_submission_without_participant_team_pk_falls_back(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
    ):
        """Test that omitting participant_team_pk still calls the lookup (backward compat)."""
        mock_user = MagicMock()
        mock_challenge_phase = MagicMock()
        mock_challenge_phase.max_submissions = 10
        mock_challenge_phase.max_submissions_per_month = 5
        mock_challenge_phase.max_submissions_per_day = 2
        mock_get_team_id.return_value = 789

        mock_qs = MagicMock()
        mock_qs.count.return_value = 0
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs

        response, status_code = get_remaining_submission_for_a_phase(
            mock_user, 1, 1, challenge_phase=mock_challenge_phase
        )

        self.assertEqual(status_code, 200)
        mock_get_team_id.assert_called_once_with(mock_user, 1)
        self.assertIn("remaining_submissions_count", response)

    @patch("jobs.utils.LeaderboardData")
    def test_calculate_distinct_sorted_leaderboard_data_missing_labels_key(
        self, mock_LeaderboardData
    ):
        mock_user = MagicMock()
        mock_challenge_obj = MagicMock()
        mock_challenge_phase_split = MagicMock()
        mock_leaderboard = MagicMock()

        mock_leaderboard.schema = {"default_order_by": "score"}
        mock_challenge_phase_split.leaderboard = mock_leaderboard
        mock_challenge_phase_split.is_leaderboard_order_descending = False
        mock_challenge_phase_split.challenge_phase.is_partial_submission_evaluation_enabled = False
        mock_challenge_phase_split.visibility = 1
        mock_challenge_phase_split.show_execution_time = False
        mock_challenge_phase_split.show_leaderboard_by_latest_submission = (
            False
        )
        mock_challenge_obj.creator.get_all_challenge_host_email.return_value = []
        mock_challenge_obj.banned_email_ids = []

        response, status_code = calculate_distinct_sorted_leaderboard_data(
            mock_user,
            mock_challenge_obj,
            mock_challenge_phase_split,
            True,
            "score",
        )

        self.assertEqual(status_code, 400)
        self.assertIn("labels key is missing", response["error"])

    @patch("challenges.models.LeaderboardData.objects.exclude")
    @patch("challenges.models.LeaderboardData.objects.filter")
    def test_calculate_distinct_sorted_leaderboard_data_order_by_in_labels(
        self, mock_filter, mock_exclude
    ):
        mock_user = MagicMock()
        mock_challenge_obj = MagicMock()
        mock_challenge_phase_split = MagicMock()
        mock_leaderboard_data = MagicMock()
        mock_filter.return_value = mock_leaderboard_data
        mock_leaderboard_data.filter.return_value = mock_leaderboard_data
        mock_leaderboard_data.order_by.return_value = mock_leaderboard_data
        mock_leaderboard_data.annotate.return_value = mock_leaderboard_data
        mock_leaderboard_data.values.return_value = []
        # When challenge_hosts_emails is [], exclude is not called

        mock_leaderboard = MagicMock()
        mock_leaderboard.schema = {
            "default_order_by": "score",
            "labels": ["score", "order_by"],
            "metadata": {"score": {"sort_ascending": False}},
        }
        mock_challenge_phase_split.leaderboard = mock_leaderboard
        mock_challenge_phase_split.is_leaderboard_order_descending = False
        mock_challenge_phase_split.challenge_phase.is_partial_submission_evaluation_enabled = False
        mock_challenge_phase_split.visibility = 1
        mock_challenge_phase_split.show_execution_time = False
        mock_challenge_phase_split.show_leaderboard_by_latest_submission = (
            False
        )
        mock_challenge_obj.creator.get_all_challenge_host_email.return_value = []
        mock_challenge_obj.banned_email_ids = []

        (
            leaderboard_data,
            status_code,
        ) = calculate_distinct_sorted_leaderboard_data(
            mock_user,
            mock_challenge_obj,
            mock_challenge_phase_split,
            True,
            "order_by",
        )
        self.assertEqual(status_code, 200)


class TestHandleSubmissionResume(unittest.TestCase):
    @mock.patch("jobs.utils.SubmissionSerializer")
    @mock.patch("jobs.utils.timezone.now")
    @mock.patch("jobs.utils.requests.get")
    def test_handle_submission_resume(
        self, mock_requests_get, mock_timezone_now, mock_SubmissionSerializer
    ):
        # Set up mock objects
        mock_submission = mock.Mock()
        mock_submission.evaluation_attempt = 123
        mock_submission.challenge_phase.challenge.is_docker_based = True
        mock_submission.challenge_phase.challenge.is_static_dataset_code_upload = False
        mock_submission.input_file.url = "http://example.com/input_file"
        mock_submission.pk = 1
        mock_submission.challenge_phase.pk = 2
        mock_submission.challenge_phase.challenge.pk = 3

        mock_serializer = mock_SubmissionSerializer.return_value
        mock_serializer.is_valid.return_value = True

        mock_response = mock.Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "submitted_image_uri": "http://example.com/image_uri"
        }
        mock_requests_get.return_value = mock_response

        mock_timezone_now.return_value = "mocked_time"

        # Call the function
        result = handle_submission_resume(mock_submission, "resumed")

        # Assert the results
        mock_SubmissionSerializer.assert_called_once_with(
            mock_submission, data={"status": "resumed"}, partial=True
        )
        self.assertTrue(mock_serializer.is_valid.called)
        self.assertEqual(mock_submission.rerun_resumed_at, "mocked_time")
        self.assertTrue(mock_serializer.save.called)
        mock_requests_get.assert_called_once_with(
            "http://example.com/input_file"
        )
        self.assertEqual(
            result,
            {
                "challenge_pk": 3,
                "phase_pk": 2,
                "submission_pk": 1,
                "evaluation_attempt": 123,
                "is_static_dataset_code_upload_submission": False,
                "submitted_image_uri": "http://example.com/image_uri",
            },
        )
        # Test the except block
        mock_requests_get.side_effect = Exception("Failed to get input_file")
        with self.assertLogs("jobs.utils", level="ERROR") as cm:
            message = handle_submission_resume(mock_submission, "resumed")
            self.assertIn("Failed to get input_file", cm.output[0])
            self.assertIsNone(message)

        # Test the line 276
        mock_submission.challenge_phase.challenge.is_static_dataset_code_upload = True
        mock_requests_get.side_effect = None
        mock_requests_get.return_value.status_code = 200
        mock_requests_get.return_value.json.return_value = {
            "submitted_image_uri": "some_uri"
        }

        message = handle_submission_resume(mock_submission, "resumed")
        self.assertTrue(message["is_static_dataset_code_upload_submission"])

    @mock.patch("jobs.utils.SubmissionSerializer")
    def test_resuming_a_static_submission_clears_its_predictions(
        self, mock_SubmissionSerializer
    ):
        """The resumed run uploads its own, and only a run's first upload
        is scored."""
        mock_serializer = mock_SubmissionSerializer.return_value
        mock_serializer.is_valid.return_value = True
        reset = {"job_time_limit": None, "job_deadline_at": None}
        for static, expected in (
            (
                True,
                dict(
                    reset,
                    submission_input_file=None,
                    scoring_publish_pending_since=None,
                ),
            ),
            (False, reset),
        ):
            with self.subTest(static=static):
                mock_serializer.save.reset_mock()
                submission = mock.Mock()
                challenge = submission.challenge_phase.challenge
                challenge.is_static_dataset_code_upload = static
                challenge.is_docker_based = False

                handle_submission_resume(submission, "resuming")

                mock_serializer.save.assert_called_once_with(**expected)

    @mock.patch("jobs.utils.SubmissionSerializer")
    @mock.patch("jobs.utils.timezone.now")
    @mock.patch("jobs.utils.requests.get")
    def test_handle_submission_rerun(
        self, mock_requests_get, mock_timezone_now, mock_SubmissionSerializer
    ):
        # Set up mock objects
        mock_submission = mock.Mock()
        mock_submission.challenge_phase.challenge.is_docker_based = True
        mock_submission.challenge_phase.challenge.is_static_dataset_code_upload = False
        mock_submission.input_file.url = "http://example.com/input_file"
        mock_submission.pk = 1
        mock_submission.challenge_phase.pk = 2
        mock_submission.challenge_phase.challenge.pk = 3

        # Mock the _meta attribute and local_fields
        mock_submission._meta.local_fields = []

        mock_serializer = mock_SubmissionSerializer.return_value
        mock_serializer.is_valid.return_value = True

        # Test the normal flow
        mock_requests_get.return_value.status_code = 200
        mock_requests_get.return_value.json.return_value = {
            "submitted_image_uri": "some_uri"
        }

        message = handle_submission_rerun(mock_submission, "resumed")
        # The re-run has no Job yet, so no deadline, and no predictions.
        self.assertIsNone(mock_submission.job_deadline_at)
        self.assertIsNone(mock_submission.submission_input_file)
        self.assertIsNone(mock_submission.scoring_publish_pending_since)
        self.assertEqual(message["challenge_pk"], 3)
        self.assertEqual(message["phase_pk"], 2)
        self.assertIsNone(
            message["submission_pk"]
        )  # Adjusted to check for None
        self.assertFalse(message["is_static_dataset_code_upload_submission"])
        self.assertEqual(message["submitted_image_uri"], "some_uri")

        # Test the except block
        mock_requests_get.side_effect = Exception("Failed to get input_file")
        with self.assertLogs("jobs.utils", level="ERROR") as cm:
            message = handle_submission_rerun(mock_submission, "resumed")
            self.assertIn("Failed to get input_file", cm.output[0])
            self.assertIsNone(message)

        # Test the line 234
        mock_submission.challenge_phase.challenge.is_static_dataset_code_upload = True
        mock_requests_get.side_effect = None
        mock_requests_get.return_value.status_code = 200
        mock_requests_get.return_value.json.return_value = {
            "submitted_image_uri": "some_uri"
        }

        message = handle_submission_rerun(mock_submission, "resumed")
        self.assertTrue(message["is_static_dataset_code_upload_submission"])


class TestGetLeaderboardDataModel(TestCase):
    @mock.patch("jobs.utils.LeaderboardData.objects.get")
    def test_get_leaderboard_data_model(self, mock_get):
        # Arrange
        mock_leaderboard_data = mock.Mock()
        mock_get.return_value = mock_leaderboard_data
        submission_pk = 1
        challenge_phase_split_pk = 2

        # Act
        result = get_leaderboard_data_model(
            submission_pk, challenge_phase_split_pk
        )

        # Assert
        mock_get.assert_called_once_with(
            submission=submission_pk,
            challenge_phase_split__pk=challenge_phase_split_pk,
            is_disabled=False,
        )
        self.assertEqual(result, mock_leaderboard_data)


class TestReorderSubmissionsComparator(TestCase):
    def setUp(self):
        self.user = Mock()
        self.challenge_obj = Mock()
        self.challenge_phase_split = Mock()
        self.leaderboard = Mock()
        self.challenge_phase_split.leaderboard = self.leaderboard
        self.leaderboard.schema = {
            "default_order_by": "score",
            "labels": ["score", "time"],
            "metadata": {"score": {"sort_ascending": False}},
        }
        self.challenge_obj.creator.get_all_challenge_host_email.return_value = [
            "host@example.com"
        ]
        self.challenge_obj.banned_email_ids = ["banned@example.com"]
        self.challenge_phase_split.challenge_phase.is_public = True
        # ChallengePhaseSplit.PUBLIC = 3
        self.challenge_phase_split.visibility = 3
        self.challenge_phase_split.show_execution_time = False
        self.challenge_phase_split.show_leaderboard_by_latest_submission = (
            False
        )
        self.challenge_phase_split.show_scores_on_leaderboard = True

    @patch("jobs.utils.User")
    @patch("jobs.utils.ParticipantTeam")
    @patch("challenges.models.LeaderboardData.objects")
    @patch("hosts.utils.is_user_a_staff_or_host")
    def test_banned_email_ids(
        self,
        mock_is_user_a_staff_or_host,
        mock_leaderboard_data_objects,
        mock_participant_team,
        mock_user_model,
    ):
        mock_is_user_a_staff_or_host.return_value = False
        mock_user_model.objects.filter.return_value.values_list.return_value = [
            1
        ]

        # Test data for leaderboard entries
        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 10,
                "result": {"score": 10, "time": 5},
            }
        ]

        # Set up chainable mock for:
        # .filter().exclude().filter().filter().order_by().annotate().values()
        mock_qs = MagicMock()
        mock_filter_result = MagicMock()
        mock_leaderboard_data_objects.filter.return_value = mock_filter_result
        mock_filter_result.exclude.return_value = mock_qs
        mock_qs.filter.return_value = mock_qs
        mock_qs.order_by.return_value = mock_qs
        mock_qs.annotate.return_value = mock_qs
        mock_qs.values.return_value = test_data

        # Mock the bulk prefetch approach - team has banned participant
        mock_team = Mock()
        mock_team.id = 1
        mock_participant = Mock()
        mock_participant.user.email = "banned@example.com"
        mock_team.participants.all.return_value = [mock_participant]
        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(result, [])

    @patch("jobs.utils.User")
    @patch("jobs.utils.ParticipantTeam")
    @patch("challenges.models.LeaderboardData.objects")
    @patch("hosts.utils.is_user_a_staff_or_host")
    def test_team_in_all_banned_participant_team(
        self,
        mock_is_user_a_staff_or_host,
        mock_leaderboard_data_objects,
        mock_participant_team,
        mock_user_model,
    ):
        mock_is_user_a_staff_or_host.return_value = False
        mock_user_model.objects.filter.return_value.values_list.return_value = [
            1
        ]

        # Test data for leaderboard entries
        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 10,
                "result": {"score": 10, "time": 5},
            }
        ]

        # Set up chainable mock for:
        # .filter().exclude().filter().filter().order_by().annotate().values()
        mock_qs = MagicMock()
        mock_filter_result = MagicMock()
        mock_leaderboard_data_objects.filter.return_value = mock_filter_result
        mock_filter_result.exclude.return_value = mock_qs
        mock_qs.filter.return_value = mock_qs
        mock_qs.order_by.return_value = mock_qs
        mock_qs.annotate.return_value = mock_qs
        mock_qs.values.return_value = test_data

        # Mock the bulk prefetch approach - team has banned participant
        mock_team = Mock()
        mock_team.id = 1
        mock_participant = Mock()
        mock_participant.user.email = "banned@example.com"
        mock_team.participants.all.return_value = [mock_participant]
        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(result, [])

    @patch("jobs.utils.User")
    @patch("jobs.utils.ParticipantTeam")
    @patch("challenges.models.LeaderboardData.objects")
    @patch("hosts.utils.is_user_a_staff_or_host")
    def test_bulk_prefetch_avoids_n_plus_one_queries(
        self,
        mock_is_user_a_staff_or_host,
        mock_leaderboard_data_objects,
        mock_participant_team,
        mock_user_model,
    ):
        """Test that participant teams are fetched in bulk to avoid N+1 queries."""
        mock_is_user_a_staff_or_host.return_value = False
        mock_user_model.objects.filter.return_value.values_list.return_value = [
            1
        ]

        # Test data for leaderboard entries
        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 10,
                "result": {"score": 10, "time": 5},
            },
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 8,
                "result": {"score": 8, "time": 6},
            },
            {
                "submission__participant_team": 2,
                "submission__participant_team__team_name": "Team2",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 9,
                "result": {"score": 9, "time": 4},
            },
        ]

        # Set up chainable mock for:
        # .filter().exclude().filter().filter().order_by().annotate().values()
        mock_qs = MagicMock()
        mock_filter_result = MagicMock()
        mock_leaderboard_data_objects.filter.return_value = mock_filter_result
        mock_filter_result.exclude.return_value = mock_qs
        mock_qs.filter.return_value = mock_qs
        mock_qs.order_by.return_value = mock_qs
        mock_qs.annotate.return_value = mock_qs
        mock_qs.values.return_value = test_data

        # Mock teams with non-banned emails
        mock_team1 = Mock()
        mock_team1.id = 1
        mock_participant1 = Mock()
        mock_participant1.user.email = "user1@example.com"
        mock_team1.participants.all.return_value = [mock_participant1]

        mock_team2 = Mock()
        mock_team2.id = 2
        mock_participant2 = Mock()
        mock_participant2.user.email = "user2@example.com"
        mock_team2.participants.all.return_value = [mock_participant2]

        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team1,
            mock_team2,
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        # Should have 2 distinct teams in result (Team1 and Team2)
        self.assertEqual(len(result), 2)

        # Verify bulk prefetch was called once with correct team IDs
        mock_participant_team.objects.filter.assert_called_once()
        call_kwargs = mock_participant_team.objects.filter.call_args
        self.assertIn("id__in", call_kwargs[1])
        self.assertEqual(set(call_kwargs[1]["id__in"]), {1, 2})

    @patch("jobs.utils.User")
    @patch("jobs.utils.ParticipantTeam")
    @patch("challenges.models.LeaderboardData.objects")
    @patch("hosts.utils.is_user_a_staff_or_host")
    def test_multiple_banned_participants_in_team(
        self,
        mock_is_user_a_staff_or_host,
        mock_leaderboard_data_objects,
        mock_participant_team,
        mock_user_model,
    ):
        """Test that teams with any banned participant are excluded."""
        mock_is_user_a_staff_or_host.return_value = False
        mock_user_model.objects.filter.return_value.values_list.return_value = [
            1
        ]

        # Test data for leaderboard entries
        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 10,
                "result": {"score": 10, "time": 5},
            },
            {
                "submission__participant_team": 2,
                "submission__participant_team__team_name": "Team2",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 9,
                "result": {"score": 9, "time": 4},
            },
        ]

        # Set up chainable mock for:
        # .filter().exclude().filter().filter().order_by().annotate().values()
        mock_qs = MagicMock()
        mock_filter_result = MagicMock()
        mock_leaderboard_data_objects.filter.return_value = mock_filter_result
        mock_filter_result.exclude.return_value = mock_qs
        mock_qs.filter.return_value = mock_qs
        mock_qs.order_by.return_value = mock_qs
        mock_qs.annotate.return_value = mock_qs
        mock_qs.values.return_value = test_data

        # Team 1 has one banned participant among multiple
        mock_team1 = Mock()
        mock_team1.id = 1
        mock_p1_1 = Mock()
        mock_p1_1.user.email = "user1@example.com"
        mock_p1_2 = Mock()
        mock_p1_2.user.email = "banned@example.com"  # This one is banned
        mock_team1.participants.all.return_value = [mock_p1_1, mock_p1_2]

        # Team 2 has no banned participants
        mock_team2 = Mock()
        mock_team2.id = 2
        mock_p2 = Mock()
        mock_p2.user.email = "user2@example.com"
        mock_team2.participants.all.return_value = [mock_p2]

        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team1,
            mock_team2,
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        # Only Team2 should be in result (Team1 has a banned participant)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["submission__participant_team"], 2)

    @patch("jobs.utils.User")
    @patch("jobs.utils.ParticipantTeam")
    @patch("challenges.models.LeaderboardData.objects")
    @patch("hosts.utils.is_user_a_staff_or_host")
    def test_empty_banned_email_ids_includes_all_teams(
        self,
        mock_is_user_a_staff_or_host,
        mock_leaderboard_data_objects,
        mock_participant_team,
        mock_user_model,
    ):
        """Test that empty banned_email_ids excludes no teams."""
        mock_is_user_a_staff_or_host.return_value = False
        mock_user_model.objects.filter.return_value.values_list.return_value = [
            1
        ]
        self.challenge_obj.banned_email_ids = []

        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 10,
                "result": {"score": 10, "time": 5},
            },
            {
                "submission__participant_team": 2,
                "submission__participant_team__team_name": "Team2",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 9,
                "result": {"score": 9, "time": 4},
            },
        ]

        self._create_mock_leaderboard_chain(
            mock_leaderboard_data_objects, test_data
        )

        mock_team1 = Mock()
        mock_team1.id = 1
        mock_p1 = Mock()
        mock_p1.user.email = "user1@example.com"
        mock_team1.participants.all.return_value = [mock_p1]

        mock_team2 = Mock()
        mock_team2.id = 2
        mock_p2 = Mock()
        mock_p2.user.email = "user2@example.com"
        mock_team2.participants.all.return_value = [mock_p2]

        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team1,
            mock_team2,
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(len(result), 2)

    @patch("jobs.utils.User")
    @patch("jobs.utils.ParticipantTeam")
    @patch("challenges.models.LeaderboardData.objects")
    @patch("hosts.utils.is_user_a_staff_or_host")
    def test_none_banned_email_ids_includes_all_teams(
        self,
        mock_is_user_a_staff_or_host,
        mock_leaderboard_data_objects,
        mock_participant_team,
        mock_user_model,
    ):
        """Test that None banned_email_ids excludes no teams (set conversion)."""
        mock_is_user_a_staff_or_host.return_value = False
        mock_user_model.objects.filter.return_value.values_list.return_value = [
            1
        ]
        self.challenge_obj.banned_email_ids = None

        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 10,
                "result": {"score": 10, "time": 5},
            },
        ]

        self._create_mock_leaderboard_chain(
            mock_leaderboard_data_objects, test_data
        )

        mock_team1 = Mock()
        mock_team1.id = 1
        mock_p1 = Mock()
        mock_p1.user.email = "user1@example.com"
        mock_team1.participants.all.return_value = [mock_p1]

        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team1,
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(len(result), 1)

        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 10,
                "result": {"score": 10, "time": 5},
            },
            {
                "submission__participant_team": 2,
                "submission__participant_team__team_name": "Team2",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 9,
                "result": {"score": 9, "time": 4},
            },
        ]

        self._create_mock_leaderboard_chain(
            mock_leaderboard_data_objects, test_data
        )

        mock_team1 = Mock()
        mock_team1.id = 1
        mock_p1 = Mock()
        mock_p1.user.email = "user1@example.com"
        mock_team1.participants.all.return_value = [mock_p1]

        mock_team2 = Mock()
        mock_team2.id = 2
        mock_p2 = Mock()
        mock_p2.user.email = "user2@example.com"
        mock_team2.participants.all.return_value = [mock_p2]

        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team1,
            mock_team2,
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(len(result), 2)

    @patch("jobs.utils.User")
    @patch("jobs.utils.ParticipantTeam")
    @patch("challenges.models.LeaderboardData.objects")
    @patch("hosts.utils.is_user_a_staff_or_host")
    def test_distinct_team_list_with_many_duplicates(
        self,
        mock_is_user_a_staff_or_host,
        mock_leaderboard_data_objects,
        mock_participant_team,
        mock_user_model,
    ):
        """Test set-based team_list gives correct distinct result with many entries."""
        mock_is_user_a_staff_or_host.return_value = False
        mock_user_model.objects.filter.return_value.values_list.return_value = [
            1
        ]

        # Many entries from same teams - Team1 appears 5x, Team2 appears 3x
        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": float(i),
                "result": {"score": str(i), "time": "0"},
            }
            for i in range(10, 5, -1)
        ] + [
            {
                "submission__participant_team": 2,
                "submission__participant_team__team_name": "Team2",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": float(i),
                "result": {"score": str(i), "time": "0"},
            }
            for i in range(9, 6, -1)
        ]

        self._create_mock_leaderboard_chain(
            mock_leaderboard_data_objects, test_data
        )

        mock_team1 = Mock()
        mock_team1.id = 1
        mock_p1 = Mock()
        mock_p1.user.email = "user1@example.com"
        mock_team1.participants.all.return_value = [mock_p1]

        mock_team2 = Mock()
        mock_team2.id = 2
        mock_p2 = Mock()
        mock_p2.user.email = "user2@example.com"
        mock_team2.participants.all.return_value = [mock_p2]

        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team1,
            mock_team2,
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        # Only 2 distinct teams (best entry per team)
        self.assertEqual(len(result), 2)
        self.assertEqual(
            result[0]["submission__participant_team__team_name"], "Team1"
        )
        self.assertEqual(
            result[1]["submission__participant_team__team_name"], "Team2"
        )

    @patch("jobs.utils.User")
    @patch("jobs.utils.ParticipantTeam")
    @patch("challenges.models.LeaderboardData.objects")
    @patch("hosts.utils.is_user_a_staff_or_host")
    def test_baseline_entries_always_included(
        self,
        mock_is_user_a_staff_or_host,
        mock_leaderboard_data_objects,
        mock_participant_team,
        mock_user_model,
    ):
        """Test baseline entries are always included regardless of team_list."""
        mock_is_user_a_staff_or_host.return_value = False
        mock_user_model.objects.filter.return_value.values_list.return_value = [
            1
        ]

        test_data = [
            {
                "submission__participant_team": 1,
                "submission__participant_team__team_name": "Team1",
                "submission__is_baseline": False,
                "error": None,
                "filtering_score": 10,
                "result": {"score": "10", "time": "0"},
            },
            {
                "submission__participant_team": 2,
                "submission__participant_team__team_name": "Baseline",
                "submission__is_baseline": True,
                "error": None,
                "filtering_score": 5,
                "result": {"score": "5", "time": "0"},
            },
            {
                "submission__participant_team": 2,
                "submission__participant_team__team_name": "Baseline",
                "submission__is_baseline": True,
                "error": None,
                "filtering_score": 3,
                "result": {"score": "3", "time": "0"},
            },
        ]

        self._create_mock_leaderboard_chain(
            mock_leaderboard_data_objects, test_data
        )

        mock_team1 = Mock()
        mock_team1.id = 1
        mock_p1 = Mock()
        mock_p1.user.email = "user1@example.com"
        mock_team1.participants.all.return_value = [mock_p1]

        mock_team2 = Mock()
        mock_team2.id = 2
        mock_p2 = Mock()
        mock_p2.user.email = "baseline@example.com"
        mock_team2.participants.all.return_value = [mock_p2]

        mock_participant_team.objects.filter.return_value.prefetch_related.return_value = [
            mock_team1,
            mock_team2,
        ]

        result, status_code = calculate_distinct_sorted_leaderboard_data(
            self.user,
            self.challenge_obj,
            self.challenge_phase_split,
            False,
            "score",
        )

        self.assertEqual(status_code, 200)
        # Team1 (1) + 2 baseline entries = 3
        self.assertEqual(len(result), 3)

    def _create_mock_leaderboard_chain(
        self, mock_leaderboard_data_objects, test_data
    ):
        """Helper to create mock chain for LeaderboardData queryset."""
        mock_qs = MagicMock()
        mock_filter_result = MagicMock()
        mock_leaderboard_data_objects.filter.return_value = mock_filter_result
        mock_filter_result.exclude.return_value = mock_qs
        mock_qs.filter.return_value = mock_qs
        mock_qs.order_by.return_value = mock_qs
        mock_qs.annotate.return_value = mock_qs
        mock_qs.values.return_value = test_data
        return mock_qs

    def test_all_comparisons(self):
        def dummy_comparator(a, b):
            return a - b

        KeyClass = reorder_submissions_comparator_to_key(dummy_comparator)
        key1 = KeyClass(5)
        key2 = KeyClass(5)
        key3 = KeyClass(4)
        key4 = KeyClass(6)

        # __eq__
        self.assertTrue(key1 == key2)
        self.assertFalse(key1 == key3)

        # __ne__
        self.assertFalse(key1 != key2)
        self.assertTrue(key1 != key3)

        # __lt__
        self.assertTrue(key1 < key2)
        self.assertFalse(key1 < key3)

        # __le__
        self.assertTrue(key1 <= key2)
        self.assertFalse(key1 <= key3)

        # __gt__
        self.assertFalse(key1 > key2)
        self.assertTrue(key4 > key1)

        # __ge__
        self.assertTrue(key1 >= key2)
        self.assertTrue(key4 >= key1)
        self.assertFalse(key3 >= key1)


class TestComputeRemainingLimits(unittest.TestCase):
    """Tests for _compute_remaining_limits which powers the batched view."""

    def _make_phase(self, max_total=100, max_month=50, max_day=10):
        phase = MagicMock()
        phase.max_submissions = max_total
        phase.max_submissions_per_month = max_month
        phase.max_submissions_per_day = max_day
        return phase

    def test_remaining_counts_when_under_all_limits(self):
        from django.utils import timezone

        now = timezone.now()
        phase = self._make_phase(max_total=100, max_month=50, max_day=10)
        result = _compute_remaining_limits(phase, 5, 3, 1, now)
        self.assertEqual(result["remaining_submissions_count"], 95)
        self.assertEqual(result["remaining_submissions_this_month_count"], 47)
        self.assertEqual(result["remaining_submissions_today_count"], 9)

    def test_max_total_limit_exhausted(self):
        from django.utils import timezone

        now = timezone.now()
        phase = self._make_phase(max_total=10, max_month=50, max_day=5)
        result = _compute_remaining_limits(phase, 10, 3, 1, now)
        self.assertTrue(result["submission_limit_exceeded"])
        self.assertIn("exhausted maximum submission limit", result["message"])

    def test_monthly_limit_exhausted(self):
        from django.utils import timezone

        now = timezone.now()
        phase = self._make_phase(max_total=100, max_month=5, max_day=10)
        result = _compute_remaining_limits(phase, 5, 5, 1, now)
        self.assertIn("this month's submission limit", result["message"])
        self.assertIn("remaining_time", result)

    def test_daily_limit_exhausted(self):
        from django.utils import timezone

        now = timezone.now()
        phase = self._make_phase(max_total=100, max_month=50, max_day=3)
        result = _compute_remaining_limits(phase, 5, 4, 3, now)
        self.assertIn("today's submission limit", result["message"])
        self.assertIn("remaining_time", result)

    def test_both_monthly_and_daily_exhausted(self):
        from django.utils import timezone

        now = timezone.now()
        phase = self._make_phase(max_total=100, max_month=5, max_day=3)
        result = _compute_remaining_limits(phase, 5, 5, 3, now)
        self.assertIn("Both daily and monthly", result["message"])

    def test_remaining_today_capped_by_month(self):
        """remaining_submissions_today_count should never exceed monthly remaining."""
        from django.utils import timezone

        now = timezone.now()
        phase = self._make_phase(max_total=100, max_month=5, max_day=10)
        result = _compute_remaining_limits(phase, 0, 3, 0, now)
        self.assertEqual(result["remaining_submissions_this_month_count"], 2)
        self.assertEqual(result["remaining_submissions_today_count"], 2)


class TestStartOfNextMonth(unittest.TestCase):
    # (now, the start of the next month)
    CASES = [
        # On the 1st of a 31-day month, 30 days later is the same month.
        (
            datetime(2027, 1, 1, 12, tzinfo=timezone.utc),
            datetime(2027, 2, 1, tzinfo=timezone.utc),
        ),
        # On the 30th or 31st before a short month, it is two months on.
        (
            datetime(2027, 1, 30, 12, tzinfo=timezone.utc),
            datetime(2027, 2, 1, tzinfo=timezone.utc),
        ),
        (
            datetime(2027, 1, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),
            datetime(2027, 2, 1, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 12, 15, 8, 30, 15, 500, tzinfo=timezone.utc),
            datetime(2027, 1, 1, tzinfo=timezone.utc),
        ),
        (
            datetime(2028, 2, 29, 12, tzinfo=timezone.utc),
            datetime(2028, 3, 1, tzinfo=timezone.utc),
        ),
    ]

    def test_is_midnight_on_the_first_of_the_next_month(self):
        for now, next_month in self.CASES:
            with self.subTest(now=now):
                self.assertEqual(start_of_next_month(now), next_month)

    def test_the_monthly_limit_counts_down_to_it(self):
        phase = MagicMock(
            max_submissions=100,
            max_submissions_per_month=5,
            max_submissions_per_day=10,
        )
        for now, next_month in self.CASES:
            with self.subTest(now=now):
                result = _compute_remaining_limits(phase, 5, 5, 1, now)
                self.assertEqual(result["remaining_time"], next_month - now)

    @patch("jobs.utils.timezone.now")
    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_the_monthly_limit_of_a_submission_counts_down_to_it(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
        mock_now,
    ):
        mock_get_challenge_phase_model.return_value = MagicMock(
            max_submissions=10,
            max_submissions_per_month=2,
            max_submissions_per_day=1,
        )
        mock_get_team_id.return_value = 123
        mock_qs = MagicMock()
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs
        mock_qs.count.side_effect = [1, 2, 0]
        mock_now.return_value = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)

        response, _ = get_remaining_submission_for_a_phase(MagicMock(), 1, 1)

        self.assertEqual(
            response["remaining_time"],
            datetime(2027, 2, 1, tzinfo=timezone.utc)
            - datetime(2027, 1, 1, 12, tzinfo=timezone.utc),
        )

    @patch("jobs.utils.timezone.now")
    @patch("jobs.utils.Submission")
    @patch("jobs.utils.get_participant_team_id_of_user_for_a_challenge")
    @patch("jobs.utils.get_challenge_phase_model")
    def test_a_request_that_crosses_into_a_new_month_keeps_the_month_it_counted(
        self,
        mock_get_challenge_phase_model,
        mock_get_team_id,
        mock_Submission,
        mock_now,
    ):
        mock_get_challenge_phase_model.return_value = MagicMock(
            max_submissions=10,
            max_submissions_per_month=2,
            max_submissions_per_day=1,
        )
        mock_get_team_id.return_value = 123
        mock_qs = MagicMock()
        mock_Submission.objects.filter.return_value.exclude.return_value = (
            mock_qs
        )
        mock_qs.filter.return_value = mock_qs
        mock_qs.count.side_effect = [1, 2, 0]
        # The clock passes midnight on February 1 while the counts run.
        readings = iter(
            [datetime(2027, 1, 31, 23, 59, 59, 900000, tzinfo=timezone.utc)]
        )
        mock_now.side_effect = lambda: next(
            readings,
            datetime(2027, 2, 1, 0, 0, 0, 100000, tzinfo=timezone.utc),
        )

        response, _ = get_remaining_submission_for_a_phase(MagicMock(), 1, 1)

        # January's limit, which was counted, ends in a tenth of a second.
        self.assertEqual(response["remaining_time"].total_seconds(), 0.1)


class TestResponseIfSubmissionsPaused(unittest.TestCase):
    @patch("jobs.utils.PendingWorkerRollout.blocks", return_value=False)
    def test_returns_none_when_not_paused(self, blocked):
        challenge = MagicMock(pk=1)
        challenge.is_submission_paused = False
        phase = MagicMock()
        phase.is_submission_paused = False
        self.assertIsNone(response_if_submissions_paused(challenge, phase))
        blocked.assert_called_once_with(challenge.pk)

    def test_challenge_paused_returns_406_body(self):
        challenge = MagicMock()
        challenge.is_submission_paused = True
        phase = MagicMock()
        phase.is_submission_paused = False
        resp = response_if_submissions_paused(challenge, phase)
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            resp.data["error"],
            "Submissions are currently paused for this challenge. Please try again later.",
        )

    def test_phase_paused_returns_406_body(self):
        challenge = MagicMock()
        challenge.is_submission_paused = False
        phase = MagicMock()
        phase.is_submission_paused = True
        resp = response_if_submissions_paused(challenge, phase)
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            resp.data["error"],
            "Submissions are currently paused for this challenge phase. Please try again later.",
        )

    def test_challenge_paused_wins_when_both_paused(self):
        challenge = MagicMock()
        challenge.is_submission_paused = True
        phase = MagicMock()
        phase.is_submission_paused = True
        resp = response_if_submissions_paused(challenge, phase)
        self.assertIn("challenge", resp.data["error"])


class Submission:
    SUBMITTED = "SUBMITTED"
    SUBMITTING = "SUBMITTING"
    RESUMING = "RESUMING"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    FAILED = "FAILED"
    COMPLETED = "COMPLETED"

    def __init__(self, status, submitted_at):
        self.status = status
        self.submitted_at = submitted_at


def reorder_submissions_comparator(submission_1, submission_2):
    submissions_in_progress_status = [
        Submission.SUBMITTED,
        Submission.SUBMITTING,
        Submission.RESUMING,
        Submission.QUEUED,
        Submission.RUNNING,
    ]
    if (
        submission_1.status in submissions_in_progress_status
        and submission_2.status in submissions_in_progress_status
    ):
        return (submission_1.submitted_at > submission_2.submitted_at) - (
            submission_1.submitted_at < submission_2.submitted_at
        )
    return (submission_1.submitted_at < submission_2.submitted_at) - (
        submission_1.submitted_at > submission_2.submitted_at
    )
