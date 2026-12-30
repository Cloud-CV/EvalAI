from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from jobs.models import Submission
from jobs.tasks import (
    download_file_and_publish_submission_message,
    tag_submission_artifact_retention_tags,
)


@patch("jobs.tasks.get_participant_team_id_of_user_for_a_challenge")
@patch("jobs.tasks.ParticipantTeam.objects.get")
@patch("jobs.tasks.User.objects.get")
@patch("jobs.tasks.ChallengePhase.objects.get")
@patch("jobs.tasks.get_file_from_url")
@patch("jobs.tasks.SubmissionSerializer")
@patch("jobs.scoring_outbox.publish_submission_message")
@patch("jobs.tasks.lock_challenge_mode")
@patch("jobs.tasks.attach_artifact_retention_tags")
@pytest.mark.django_db
def test_download_file_and_publish_submission_message_success(
    attach_tags,
    mock_lock_challenge_mode,
    mock_publish,
    mock_serializer,
    mock_get_file_from_url,
    mock_challenge_phase_get,
    mock_user_get,
    mock_participant_team_get,
    mock_get_participant_team_id,
):
    mock_user = MagicMock()
    mock_user_get.return_value = mock_user

    mock_challenge_phase = MagicMock()
    mock_challenge_phase.challenge.pk = 1
    mock_challenge_phase.pk = 2
    mock_challenge_phase.challenge.is_endpoint_evaluation = False
    mock_challenge_phase.challenge.is_submission_paused = False
    mock_challenge_phase.is_submission_paused = False
    mock_challenge_phase_get.return_value = mock_challenge_phase

    mock_get_participant_team_id.return_value = 3
    mock_participant_team = MagicMock()
    mock_participant_team_get.return_value = mock_participant_team

    upload = SimpleUploadedFile("file.txt", b"example")
    mock_get_file_from_url.return_value = upload

    mock_serializer_instance = MagicMock()
    mock_serializer_instance.is_valid.return_value = True
    mock_serializer_instance.save.return_value = (
        mock_serializer_instance.instance
    )
    mock_serializer_instance.instance.pk = 123
    mock_serializer_instance.instance.challenge_phase.challenge_id = 1
    mock_serializer_instance.instance.input_file.name = (
        "submission_files/foo/bar.txt"
    )
    mock_serializer.return_value = mock_serializer_instance

    request_data = {
        "file_url": "http://test/file.txt",
        "method_name": "test",
        "method_description": "desc",
        "project_url": "http://project",
        "publication_url": "http://pub",
    }

    download_file_and_publish_submission_message(
        request_data, user_pk=1, request_method="POST", challenge_phase_id=2
    )

    mock_serializer.assert_called()
    attach_tags.assert_called_once_with(
        mock_serializer_instance.instance,
        mock_serializer_instance.instance.input_file,
    )
    mock_serializer_instance.save.assert_called_once_with(input_file="")
    assert mock_serializer_instance.instance.input_file is upload
    mock_publish.assert_called()
    assert upload.closed
    assert mock_serializer.call_args.kwargs["data"]["input_file"] is upload


@patch("jobs.s3_retention.tag_submission_artifacts_for_retention")
@patch("jobs.tasks.Submission.objects")
def test_tag_submission_artifact_retention_tags_calls_retention_helper(
    mock_submission_objects, mock_tag_fn
):
    mock_submission = MagicMock()
    qs = MagicMock()
    mock_submission_objects.select_related.return_value = qs
    qs.get.return_value = mock_submission

    tag_submission_artifact_retention_tags(42, ["media/path/file.bin"])

    mock_submission_objects.select_related.assert_called_once_with(
        "challenge_phase",
        "challenge_phase__challenge",
    )
    qs.get.assert_called_once_with(pk=42)
    mock_tag_fn.assert_called_once_with(
        mock_submission,
        ["media/path/file.bin"],
    )


@patch("jobs.s3_retention.tag_submission_artifacts_for_retention")
@patch("jobs.tasks.Submission.objects")
def test_tag_submission_artifact_retention_tags_handles_missing_submission(
    mock_submission_objects,
    mock_tag_fn,
):
    qs = MagicMock()
    mock_submission_objects.select_related.return_value = qs
    qs.get.side_effect = Submission.DoesNotExist()

    tag_submission_artifact_retention_tags(999999, ["x"])

    mock_tag_fn.assert_not_called()


@patch("jobs.tasks.get_participant_team_id_of_user_for_a_challenge")
@patch("jobs.tasks.ParticipantTeam.objects.get")
@patch("jobs.tasks.User.objects.get")
@patch("jobs.tasks.ChallengePhase.objects.get")
@patch("jobs.tasks.get_file_from_url")
@patch("jobs.tasks.logger")
def test_download_file_and_publish_submission_message_exception(
    mock_logger,
    mock_get_file_from_url,
    mock_challenge_phase_get,
    mock_user_get,
    mock_participant_team_get,
    mock_get_participant_team_id,
):
    mock_user = MagicMock()
    mock_user_get.return_value = mock_user

    mock_challenge_phase = MagicMock()
    mock_challenge_phase.challenge.pk = 1
    mock_challenge_phase.pk = 2
    mock_challenge_phase.challenge.is_endpoint_evaluation = False
    mock_challenge_phase.challenge.is_submission_paused = False
    mock_challenge_phase.is_submission_paused = False
    mock_challenge_phase_get.return_value = mock_challenge_phase

    mock_get_participant_team_id.return_value = 3
    mock_participant_team = MagicMock()
    mock_participant_team_get.return_value = mock_participant_team

    mock_get_file_from_url.side_effect = ValueError("sensitive-url-fixture")

    request_data = {
        "file_url": "http://test/file.txt",
        "method_name": "test",
        "method_description": "desc",
        "project_url": "http://project",
        "publication_url": "http://pub",
    }

    download_file_and_publish_submission_message(
        request_data, user_pk=1, request_method="POST", challenge_phase_id=2
    )

    mock_logger.error.assert_called_once()
    assert "sensitive-url-fixture" not in str(mock_logger.mock_calls)
    mock_logger.exception.assert_not_called()


@patch("jobs.tasks.get_participant_team_id_of_user_for_a_challenge")
@patch("jobs.tasks.ParticipantTeam.objects.get")
@patch("jobs.tasks.User.objects.get")
@patch("jobs.tasks.ChallengePhase.objects.get")
@patch("jobs.tasks.get_file_from_url")
@patch("jobs.tasks.logger")
@patch("jobs.tasks.lock_challenge_mode")
@patch("jobs.tasks.SubmissionSerializer")
@pytest.mark.django_db
def test_worker_closes_download_after_a_failed_save(
    mock_serializer,
    mock_lock_challenge_mode,
    mock_logger,
    mock_get_file_from_url,
    mock_challenge_phase_get,
    mock_user_get,
    mock_participant_team_get,
    mock_get_participant_team_id,
):
    mock_user = MagicMock()
    mock_user_get.return_value = mock_user

    mock_challenge_phase = MagicMock()
    mock_challenge_phase.challenge.pk = 1
    mock_challenge_phase.pk = 2
    mock_challenge_phase.challenge.is_endpoint_evaluation = False
    mock_challenge_phase.challenge.is_submission_paused = False
    mock_challenge_phase.is_submission_paused = False
    mock_challenge_phase_get.return_value = mock_challenge_phase

    mock_get_participant_team_id.return_value = 3
    mock_participant_team = MagicMock()
    mock_participant_team_get.return_value = mock_participant_team

    upload = SimpleUploadedFile("file.txt", b"example")
    mock_get_file_from_url.return_value = upload
    mock_serializer.return_value.save.side_effect = IOError("save failed")

    request_data = {
        "file_url": "http://test/file.txt",
        "method_name": "test",
        "method_description": "desc",
        "project_url": "http://project",
        "publication_url": "http://pub",
    }

    download_file_and_publish_submission_message(
        request_data, user_pk=1, request_method="POST", challenge_phase_id=2
    )

    mock_serializer.return_value.save.assert_called_once()
    assert upload.closed
    mock_logger.error.assert_called_once()


@patch("jobs.tasks.User.objects.get")
@patch("jobs.tasks.ChallengePhase.objects.get")
@patch("jobs.tasks.get_participant_team_id_of_user_for_a_challenge")
@patch("jobs.tasks.ParticipantTeam.objects.get")
@patch("jobs.scoring_outbox.publish_submission_message")
@patch("jobs.tasks.logger")
def test_download_file_and_publish_submission_message_skipped_when_challenge_paused(
    mock_logger,
    mock_publish,
    mock_participant_team_get,
    mock_get_participant_team_id,
    mock_challenge_phase_get,
    mock_user_get,
):
    mock_user_get.return_value = MagicMock()
    mock_challenge_phase = MagicMock()
    mock_challenge_phase.challenge.pk = 42
    mock_challenge_phase.pk = 99
    mock_challenge_phase.challenge.is_endpoint_evaluation = False
    mock_challenge_phase.challenge.is_submission_paused = True
    mock_challenge_phase.is_submission_paused = False
    mock_challenge_phase_get.return_value = mock_challenge_phase

    request_data = {
        "file_url": "http://test/file.txt",
        "method_name": "test",
        "method_description": "desc",
        "project_url": "http://project",
        "publication_url": "http://pub",
    }

    download_file_and_publish_submission_message(
        request_data, user_pk=1, request_method="POST", challenge_phase_id=99
    )

    mock_logger.warning.assert_called_once()
    mock_publish.assert_not_called()
    mock_get_participant_team_id.assert_not_called()
    mock_participant_team_get.assert_not_called()


@patch("jobs.tasks.User.objects.get")
@patch("jobs.tasks.ChallengePhase.objects.get")
@patch("jobs.tasks.get_participant_team_id_of_user_for_a_challenge")
@patch("jobs.tasks.ParticipantTeam.objects.get")
@patch("jobs.scoring_outbox.publish_submission_message")
@patch("jobs.tasks.logger")
def test_download_file_and_publish_submission_message_skipped_when_phase_paused(
    mock_logger,
    mock_publish,
    mock_participant_team_get,
    mock_get_participant_team_id,
    mock_challenge_phase_get,
    mock_user_get,
):
    mock_user_get.return_value = MagicMock()
    mock_challenge_phase = MagicMock()
    mock_challenge_phase.challenge.pk = 42
    mock_challenge_phase.pk = 99
    mock_challenge_phase.challenge.is_endpoint_evaluation = False
    mock_challenge_phase.challenge.is_submission_paused = False
    mock_challenge_phase.is_submission_paused = True
    mock_challenge_phase_get.return_value = mock_challenge_phase

    request_data = {
        "file_url": "http://test/file.txt",
        "method_name": "test",
        "method_description": "desc",
        "project_url": "http://project",
        "publication_url": "http://pub",
    }

    download_file_and_publish_submission_message(
        request_data, user_pk=1, request_method="POST", challenge_phase_id=99
    )

    mock_logger.warning.assert_called_once()
    mock_publish.assert_not_called()
    mock_get_participant_team_id.assert_not_called()
    mock_participant_team_get.assert_not_called()


@patch("jobs.tasks.User.objects.get")
@patch("jobs.tasks.ChallengePhase.objects.get")
@patch("jobs.tasks.get_participant_team_id_of_user_for_a_challenge")
@patch("jobs.tasks.ParticipantTeam.objects.filter")
@patch("jobs.tasks._record_cancelled_url_submission")
@patch("jobs.scoring_outbox.publish_submission_message")
@patch("jobs.tasks.logger")
def test_download_file_and_publish_submission_message_cancels_when_endpoint_eval_enabled(
    mock_logger,
    mock_publish,
    mock_record_cancelled,
    mock_team_filter,
    mock_get_participant_team_id,
    mock_challenge_phase_get,
    mock_user_get,
):
    mock_user = MagicMock()
    mock_user_get.return_value = mock_user
    mock_challenge_phase = MagicMock()
    mock_challenge_phase.challenge.pk = 42
    mock_challenge_phase.pk = 99
    mock_challenge_phase.challenge.is_endpoint_evaluation = True
    mock_challenge_phase_get.return_value = mock_challenge_phase

    mock_get_participant_team_id.return_value = 3
    mock_team = MagicMock()
    mock_team_filter.return_value.first.return_value = mock_team

    request_data = {
        "file_url": "http://test/file.txt",
        "method_name": "test",
        "method_description": "desc",
        "project_url": "http://project",
        "publication_url": "http://pub",
    }

    download_file_and_publish_submission_message(
        request_data, user_pk=1, request_method="POST", challenge_phase_id=99
    )

    mock_logger.warning.assert_called_once()
    mock_record_cancelled.assert_called_once_with(
        mock_team, mock_challenge_phase, mock_user, request_data
    )
    mock_publish.assert_not_called()


@patch("jobs.tasks.get_participant_team_id_of_user_for_a_challenge")
@patch("jobs.tasks.ParticipantTeam.objects.get")
@patch("jobs.tasks.User.objects.get")
@patch("jobs.tasks.ChallengePhase.objects.get")
@patch("jobs.tasks.get_file_from_url")
@patch("jobs.tasks.SubmissionSerializer")
@patch("jobs.tasks.lock_challenge_mode")
@patch("jobs.tasks._record_cancelled_url_submission")
@patch("jobs.scoring_outbox.publish_submission_message")
@patch("jobs.tasks.logger")
@pytest.mark.django_db
def test_download_file_and_publish_submission_message_cancels_when_mode_changes_during_download(
    mock_logger,
    mock_publish,
    mock_record_cancelled,
    mock_lock_challenge_mode,
    mock_serializer,
    mock_get_file_from_url,
    mock_challenge_phase_get,
    mock_user_get,
    mock_participant_team_get,
    mock_get_participant_team_id,
):
    from rest_framework.exceptions import NotAcceptable

    mock_user = MagicMock()
    mock_user_get.return_value = mock_user
    mock_challenge_phase = MagicMock()
    mock_challenge_phase.challenge.pk = 1
    mock_challenge_phase.challenge_id = 1
    mock_challenge_phase.pk = 2
    mock_challenge_phase.challenge.is_endpoint_evaluation = False
    mock_challenge_phase.challenge.is_submission_paused = False
    mock_challenge_phase.is_submission_paused = False
    mock_challenge_phase_get.return_value = mock_challenge_phase

    mock_get_participant_team_id.return_value = 3
    mock_team = MagicMock()
    mock_participant_team_get.return_value = mock_team

    upload = SimpleUploadedFile("file.txt", b"example")
    mock_get_file_from_url.return_value = upload
    mock_serializer.return_value.is_valid.return_value = True
    mock_lock_challenge_mode.side_effect = NotAcceptable()

    request_data = {
        "file_url": "http://test/file.txt",
        "method_name": "test",
        "method_description": "desc",
        "project_url": "http://project",
        "publication_url": "http://pub",
    }

    download_file_and_publish_submission_message(
        request_data, user_pk=1, request_method="POST", challenge_phase_id=2
    )

    mock_logger.warning.assert_called_once()
    mock_record_cancelled.assert_called_once_with(
        mock_team, mock_challenge_phase, mock_user, request_data
    )
    mock_publish.assert_not_called()
    assert upload.closed
