import json
import os
from unittest.mock import MagicMock, patch

import botocore
import pytest
from base.utils import get_or_create_sqs_queue
from challenges.models import Challenge
from jobs.sender import publish_submission_message


@pytest.fixture
def message():
    return {
        "challenge_pk": 1,
        "phase_pk": 1,
        "submission_pk": 1,
        "submitted_image_uri": "http://example.com/image",
        "is_static_dataset_code_upload_submission": False,
    }


@patch("jobs.sender.Challenge.objects.get")
@patch("jobs.sender.logger")
def test_publish_submission_message_challenge_does_not_exist(
    mock_logger, mock_challenge_get, message
):
    # Simulate Challenge.DoesNotExist exception
    mock_challenge_get.side_effect = Challenge.DoesNotExist

    response = publish_submission_message(message)

    # Assert logger.exception is called with the correct message
    mock_logger.exception.assert_called_once_with(
        "Challenge does not exist for the given id {}".format(
            message["challenge_pk"]
        )
    )
    # Assert the function returns None
    assert response is None


@patch("jobs.sender.get_or_create_sqs_queue")
@patch("jobs.sender.get_submission_model")
@patch("jobs.sender.send_slack_notification")
@patch("jobs.sender.Challenge.objects.get")
def test_publish_submission_message_success(
    mock_challenge_get,
    mock_send_slack_notification,
    mock_get_submission_model,
    mock_get_or_create_sqs_queue,
    message,
):
    # Mock Challenge object
    mock_challenge = MagicMock()
    mock_challenge.queue = "test-queue"
    mock_challenge.slack_webhook_url = "http://slack-webhook-url"
    mock_challenge.remote_evaluation = False
    mock_challenge.title = "Test Challenge"
    mock_challenge_get.return_value = mock_challenge

    # Mock SQS queue
    mock_queue = MagicMock()
    mock_queue.send_message.return_value = {"MessageId": "12345"}
    mock_get_or_create_sqs_queue.return_value = mock_queue

    # Mock Submission object
    mock_submission = MagicMock()
    mock_submission.pk = message["submission_pk"]
    mock_submission.participant_team.team_name = "Test Team"
    mock_submission.challenge_phase.name = "Test Phase"
    mock_get_submission_model.return_value = mock_submission

    response = publish_submission_message(message)

    # Assert send_slack_notification is called with the correct parameters
    expected_slack_message = {
        "text": "A *new submission* has been uploaded to Test Challenge",
        "fields": [
            {"title": "Challenge Phase", "value": "Test Phase", "short": True},
            {
                "title": "Participant Team Name",
                "value": "Test Team",
                "short": True,
            },
            {
                "title": "Submission Id",
                "value": message["submission_pk"],
                "short": True,
            },
        ],
    }
    mock_send_slack_notification.assert_called_once_with(
        mock_challenge.slack_webhook_url, expected_slack_message
    )

    # Assert the function returns the SQS response
    assert response == {"MessageId": "12345"}


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
def test_get_or_create_sqs_queue_use_host_sqs(
    mock_settings, mock_boto3_resource
):
    mock_settings.DEBUG = False
    mock_settings.TEST = False

    mock_challenge = MagicMock()
    mock_challenge.use_host_sqs = True
    mock_challenge.queue_aws_region = "us-west-2"
    mock_challenge.aws_secret_access_key = "secret"
    mock_challenge.aws_access_key_id = "key"

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    queue_name = "test-queue"
    queue = get_or_create_sqs_queue(queue_name, mock_challenge)

    mock_boto3_resource.assert_called_once_with(
        "sqs",
        region_name=mock_challenge.queue_aws_region,
        aws_secret_access_key=mock_challenge.aws_secret_access_key,
        aws_access_key_id=mock_challenge.aws_access_key_id,
    )
    assert queue == mock_sqs.get_queue_by_name.return_value


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
def test_get_or_create_sqs_queue_challenge_use_host_sqs(
    mock_settings, mock_boto3_resource
):
    # Test case where challenge.use_host_sqs is True
    mock_settings.DEBUG = False
    mock_settings.TEST = False

    mock_challenge = MagicMock()
    mock_challenge.use_host_sqs = True
    mock_challenge.queue_aws_region = "us-east-1"
    mock_challenge.aws_access_key_id = "foobar_key"
    mock_challenge.aws_secret_access_key = "foobar_secret"

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    queue_name = "test-queue"
    queue = get_or_create_sqs_queue(queue_name, mock_challenge)

    mock_boto3_resource.assert_called_once_with(
        "sqs",
        region_name="us-east-1",
        aws_access_key_id="foobar_key",
        aws_secret_access_key="foobar_secret",
    )
    assert queue == mock_sqs.get_queue_by_name.return_value


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
def test_get_or_create_sqs_queue_no_challenge(
    mock_settings, mock_boto3_resource
):
    # Test case where challenge is None
    mock_settings.DEBUG = False
    mock_settings.TEST = False

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    queue_name = "test-queue"
    queue = get_or_create_sqs_queue(queue_name)

    mock_boto3_resource.assert_called_once_with(
        "sqs",
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY"),
    )
    assert queue == mock_sqs.get_queue_by_name.return_value


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
def test_get_or_create_sqs_queue_non_existent_queue(
    mock_settings, mock_boto3_resource
):
    # Test case where the queue does not exist, and it gets created
    mock_settings.DEBUG = False
    mock_settings.TEST = False

    mock_challenge = MagicMock()
    mock_challenge.use_host_sqs = False
    mock_challenge.sqs_retention_period = "1209600"

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    mock_sqs.get_queue_by_name.side_effect = botocore.exceptions.ClientError(
        {"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue"}},
        "GetQueueUrl",
    )

    mock_created_queue = MagicMock()
    mock_sqs.create_queue.return_value = mock_created_queue

    queue_name = "test-queue"
    queue = get_or_create_sqs_queue(queue_name, mock_challenge)

    mock_sqs.create_queue.assert_called_once_with(
        QueueName=queue_name,
        Attributes={
            "MessageRetentionPeriod": mock_challenge.sqs_retention_period
        },
    )
    assert queue == mock_created_queue


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
def test_get_or_create_sqs_queue_debug_or_test(
    mock_settings, mock_boto3_resource
):
    # Test case where settings.DEBUG or settings.TEST is True
    mock_settings.DEBUG = True
    mock_settings.TEST = False

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    queue_name = "test-queue"
    queue = get_or_create_sqs_queue(queue_name)

    mock_boto3_resource.assert_called_once_with(
        "sqs",
        endpoint_url=os.environ.get("AWS_SQS_ENDPOINT", "http://sqs:9324"),
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "x"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "x"),
    )
    # 'queue_name' is not modified in the test, so assert the original value was passed correctly
    assert queue_name != "evalai_submission_queue"
    assert queue  # Ensure queue was returned


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
def test_get_or_create_sqs_queue_empty_queue_name(
    mock_settings, mock_boto3_resource
):
    # Test case where queue_name is empty
    mock_settings.DEBUG = False
    mock_settings.TEST = False

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    queue_name = ""
    queue = get_or_create_sqs_queue(queue_name)

    mock_sqs.get_queue_by_name.assert_called_once_with(
        QueueName="evalai_submission_queue"
    )
    assert queue  # Ensure queue was returned


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
@patch("base.utils.logger")
def test_get_or_create_sqs_queue_logs_exception_for_other_client_error(
    mock_logger, mock_settings, mock_boto3_resource
):
    mock_settings.DEBUG = False
    mock_settings.TEST = False

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    mock_sqs.get_queue_by_name.side_effect = botocore.exceptions.ClientError(
        {"Error": {"Code": "SomeOtherError"}}, "GetQueueUrl"
    )

    mock_created_queue = MagicMock()
    mock_sqs.create_queue.return_value = mock_created_queue

    queue_name = "test-queue"
    queue = get_or_create_sqs_queue(queue_name)

    mock_logger.exception.assert_called_once_with(
        "Cannot get queue: %s", "test-queue"
    )
    assert queue == mock_created_queue


@patch("jobs.sender.get_or_create_sqs_queue")
@patch("jobs.sender.get_submission_model")
@patch("jobs.sender.Challenge.objects.get")
def test_publish_submission_message_fifo_sends_group_and_dedup_id(
    mock_challenge_get,
    mock_get_submission_model,
    mock_get_or_create_sqs_queue,
    message,
):
    mock_challenge = MagicMock()
    mock_challenge.queue = "test-queue.fifo"
    mock_challenge.slack_webhook_url = ""
    mock_challenge_get.return_value = mock_challenge

    mock_submission = MagicMock()
    mock_submission.participant_team_id = 42
    mock_submission.challenge_phase_id = message["phase_pk"]
    mock_get_submission_model.return_value = mock_submission

    mock_queue = MagicMock()
    mock_queue.send_message.return_value = {"MessageId": "12345"}
    mock_get_or_create_sqs_queue.return_value = mock_queue

    publish_submission_message(message)

    call_kwargs = mock_queue.send_message.call_args[1]
    # phase_pk-team_pk from the Submission row: order within a team,
    # parallel across teams.
    assert call_kwargs["MessageGroupId"] == "{}-{}".format(
        mock_submission.challenge_phase_id,
        mock_submission.participant_team_id,
    )
    dedup_id = call_kwargs["MessageDeduplicationId"]
    assert dedup_id.startswith("{}-".format(message["submission_pk"]))
    assert len(dedup_id) > len(str(message["submission_pk"])) + 1


@patch("jobs.sender.get_or_create_sqs_queue")
@patch("jobs.sender.get_submission_model")
@patch("jobs.sender.Challenge.objects.get")
def test_publish_submission_message_fifo_dedup_id_unique_on_reenqueue(
    mock_challenge_get,
    mock_get_submission_model,
    mock_get_or_create_sqs_queue,
    message,
):
    """Resume/republish must not reuse MessageDeduplicationId.

    SQS FIFO drops sends that reuse a MessageDeduplicationId within the
    5-minute deduplication window, which would leave resumed submissions
    stuck without evaluation.
    """
    mock_challenge = MagicMock()
    mock_challenge.queue = "test-queue.fifo"
    mock_challenge.slack_webhook_url = ""
    mock_challenge_get.return_value = mock_challenge

    mock_submission = MagicMock()
    mock_submission.participant_team_id = 42
    mock_submission.challenge_phase_id = message["phase_pk"]
    mock_get_submission_model.return_value = mock_submission

    mock_queue = MagicMock()
    mock_queue.send_message.return_value = {"MessageId": "12345"}
    mock_get_or_create_sqs_queue.return_value = mock_queue

    publish_submission_message(message)
    publish_submission_message(message)

    first_dedup = mock_queue.send_message.call_args_list[0][1][
        "MessageDeduplicationId"
    ]
    second_dedup = mock_queue.send_message.call_args_list[1][1][
        "MessageDeduplicationId"
    ]
    assert first_dedup != second_dedup
    assert first_dedup.startswith("{}-".format(message["submission_pk"]))
    assert second_dedup.startswith("{}-".format(message["submission_pk"]))


@patch("jobs.sender.get_or_create_sqs_queue")
@patch("jobs.sender.get_submission_model")
@patch("jobs.sender.Challenge.objects.get")
def test_publish_submission_message_fifo_group_id_same_team_same_phase(
    mock_challenge_get,
    mock_get_submission_model,
    mock_get_or_create_sqs_queue,
    message,
):
    """Same team + phase share a MessageGroupId (ordered within the team)."""
    mock_challenge = MagicMock()
    mock_challenge.queue = "test-queue.fifo"
    mock_challenge.slack_webhook_url = ""
    mock_challenge_get.return_value = mock_challenge

    mock_submission = MagicMock()
    mock_submission.participant_team_id = 7
    mock_submission.challenge_phase_id = message["phase_pk"]
    mock_get_submission_model.return_value = mock_submission

    mock_queue = MagicMock()
    mock_queue.send_message.return_value = {"MessageId": "12345"}
    mock_get_or_create_sqs_queue.return_value = mock_queue

    first = dict(message)
    first["submission_pk"] = 101
    second = dict(message)
    second["submission_pk"] = 202
    assert first["phase_pk"] == second["phase_pk"]

    publish_submission_message(first)
    publish_submission_message(second)

    first_group = mock_queue.send_message.call_args_list[0][1][
        "MessageGroupId"
    ]
    second_group = mock_queue.send_message.call_args_list[1][1][
        "MessageGroupId"
    ]
    assert first_group == "1-7"
    assert second_group == "1-7"


@patch("jobs.sender.get_or_create_sqs_queue")
@patch("jobs.sender.get_submission_model")
@patch("jobs.sender.Challenge.objects.get")
def test_publish_submission_message_fifo_group_id_differs_by_team(
    mock_challenge_get,
    mock_get_submission_model,
    mock_get_or_create_sqs_queue,
    message,
):
    """Different teams in the same phase get distinct MessageGroupIds.

    SQS FIFO delivers at most one in-flight message per MessageGroupId.
    Per-team groups let ECS workers evaluate different teams in parallel.
    """
    mock_challenge = MagicMock()
    mock_challenge.queue = "test-queue.fifo"
    mock_challenge.slack_webhook_url = ""
    mock_challenge_get.return_value = mock_challenge

    team_a = MagicMock()
    team_a.participant_team_id = 7
    team_a.challenge_phase_id = message["phase_pk"]
    team_b = MagicMock()
    team_b.participant_team_id = 8
    team_b.challenge_phase_id = message["phase_pk"]
    mock_get_submission_model.side_effect = [team_a, team_b]

    mock_queue = MagicMock()
    mock_queue.send_message.return_value = {"MessageId": "12345"}
    mock_get_or_create_sqs_queue.return_value = mock_queue

    first = dict(message)
    first["submission_pk"] = 101
    second = dict(message)
    second["submission_pk"] = 202
    assert first["phase_pk"] == second["phase_pk"]

    publish_submission_message(first)
    publish_submission_message(second)

    first_group = mock_queue.send_message.call_args_list[0][1][
        "MessageGroupId"
    ]
    second_group = mock_queue.send_message.call_args_list[1][1][
        "MessageGroupId"
    ]
    assert first_group == "1-7"
    assert second_group == "1-8"
    assert first_group != second_group


@patch("jobs.sender.get_or_create_sqs_queue")
@patch("jobs.sender.get_submission_model")
@patch("jobs.sender.Challenge.objects.get")
def test_publish_submission_message_fifo_group_id_differs_by_phase(
    mock_challenge_get,
    mock_get_submission_model,
    mock_get_or_create_sqs_queue,
    message,
):
    """Same team in different phases gets distinct MessageGroupIds."""
    mock_challenge = MagicMock()
    mock_challenge.queue = "test-queue.fifo"
    mock_challenge.slack_webhook_url = ""
    mock_challenge_get.return_value = mock_challenge

    phase_10 = MagicMock()
    phase_10.participant_team_id = 7
    phase_10.challenge_phase_id = 10
    phase_20 = MagicMock()
    phase_20.participant_team_id = 7
    phase_20.challenge_phase_id = 20
    mock_get_submission_model.side_effect = [phase_10, phase_20]

    mock_queue = MagicMock()
    mock_queue.send_message.return_value = {"MessageId": "12345"}
    mock_get_or_create_sqs_queue.return_value = mock_queue

    first = dict(message)
    first["phase_pk"] = 10
    second = dict(message)
    second["phase_pk"] = 20

    publish_submission_message(first)
    publish_submission_message(second)

    first_group = mock_queue.send_message.call_args_list[0][1][
        "MessageGroupId"
    ]
    second_group = mock_queue.send_message.call_args_list[1][1][
        "MessageGroupId"
    ]
    assert first_group == "10-7"
    assert second_group == "20-7"
    assert first_group != second_group


@patch("jobs.sender.get_or_create_sqs_queue")
@patch("jobs.sender.get_submission_model")
@patch("jobs.sender.Challenge.objects.get")
def test_publish_submission_message_fifo_group_id_ignores_message_phase_pk(
    mock_challenge_get,
    mock_get_submission_model,
    mock_get_or_create_sqs_queue,
    message,
):
    """MessageGroupId must come from the Submission row, not message body.

    A forged/mismatched phase_pk in the SQS body must not regroup another
    team's submission under the caller's phase.
    """
    mock_challenge = MagicMock()
    mock_challenge.queue = "test-queue.fifo"
    mock_challenge.slack_webhook_url = ""
    mock_challenge_get.return_value = mock_challenge

    mock_submission = MagicMock()
    mock_submission.participant_team_id = 7
    mock_submission.challenge_phase_id = 99
    mock_get_submission_model.return_value = mock_submission

    mock_queue = MagicMock()
    mock_queue.send_message.return_value = {"MessageId": "12345"}
    mock_get_or_create_sqs_queue.return_value = mock_queue

    forged = dict(message)
    forged["phase_pk"] = 1  # does not match submission.challenge_phase_id

    publish_submission_message(forged)

    call_kwargs = mock_queue.send_message.call_args[1]
    assert call_kwargs["MessageGroupId"] == "99-7"


@patch("jobs.sender.get_or_create_sqs_queue")
@patch("jobs.sender.Challenge.objects.get")
def test_publish_submission_message_standard_no_fifo_params(
    mock_challenge_get,
    mock_get_or_create_sqs_queue,
    message,
):
    mock_challenge = MagicMock()
    mock_challenge.queue = "test-queue"
    mock_challenge.slack_webhook_url = ""
    mock_challenge_get.return_value = mock_challenge

    mock_queue = MagicMock()
    mock_queue.send_message.return_value = {"MessageId": "12345"}
    mock_get_or_create_sqs_queue.return_value = mock_queue

    publish_submission_message(message)

    call_kwargs = mock_queue.send_message.call_args[1]
    assert "MessageGroupId" not in call_kwargs
    assert "MessageDeduplicationId" not in call_kwargs
    assert json.loads(call_kwargs["MessageBody"])["evaluation_attempt"] == 0
    publish_submission_message(dict(message, evaluation_attempt=123))
    retried = mock_queue.send_message.call_args[1]
    assert json.loads(retried["MessageBody"])["evaluation_attempt"] == 123


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
def test_get_or_create_sqs_queue_fifo_sets_fifo_attribute(
    mock_settings, mock_boto3_resource
):
    mock_settings.DEBUG = False
    mock_settings.TEST = False

    mock_challenge = MagicMock()
    mock_challenge.use_host_sqs = False
    mock_challenge.sqs_retention_period = "345600"

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    mock_sqs.get_queue_by_name.side_effect = botocore.exceptions.ClientError(
        {"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue"}},
        "GetQueueUrl",
    )

    mock_created_queue = MagicMock()
    mock_sqs.create_queue.return_value = mock_created_queue

    queue = get_or_create_sqs_queue("test-queue.fifo", mock_challenge)

    create_call_kwargs = mock_sqs.create_queue.call_args[1]
    assert create_call_kwargs["Attributes"]["FifoQueue"] == "true"
    assert queue == mock_created_queue


@patch("base.utils.boto3.resource")
@patch("base.utils.settings")
def test_get_or_create_sqs_queue_fifo_debug_mode(
    mock_settings, mock_boto3_resource
):
    mock_settings.DEBUG = True
    mock_settings.TEST = False

    mock_sqs = MagicMock()
    mock_boto3_resource.return_value = mock_sqs

    get_or_create_sqs_queue("test-queue.fifo")

    mock_sqs.get_queue_by_name.assert_called_once_with(
        QueueName="evalai_submission_queue.fifo"
    )
