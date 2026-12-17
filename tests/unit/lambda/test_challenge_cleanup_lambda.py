import importlib.util
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

ENV_VARS = {
    "AWS_REGION": "us-east-1",
    "ECS_CLUSTER": "evalai-prod-cluster",
    "ENVIRONMENT": "production",
    "EVALAI_API_SERVER": "https://eval.ai",
    "LAMBDA_AUTH_TOKEN": "test-token",
    "EVENTBRIDGE_SCHEDULER_ROLE_ARN": "arn:aws:iam::123:role/scheduler",
    "CHALLENGE_CLEANUP_LAMBDA_ARN": (
        "arn:aws:lambda:us-east-1:123:function:cleanup"
    ),
}


def _import_lambda_module():
    spec = importlib.util.spec_from_file_location(
        "challenge_cleanup_lambda",
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "..",
            "scripts",
            "lambda",
            "challenge_cleanup_lambda.py",
        ),
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestChallengeCleanupLambda(unittest.TestCase):
    def setUp(self):
        self.env_patcher = patch.dict(os.environ, ENV_VARS)
        self.env_patcher.start()
        self.module = _import_lambda_module()

    def tearDown(self):
        self.env_patcher.stop()

    @patch("boto3.client")
    @patch("challenge_cleanup_lambda.request_worker_cleanup")
    @patch(
        "challenge_cleanup_lambda.get_pending_submission_count", return_value=0
    )
    def test_cleanup_delegates_the_locked_decision(self, pending, submit, aws):
        for state in ("queued", "renewed", "skipped"):
            submit.return_value = {"status": state}
            result = self.module.handler(
                {"challenge_pk": 42, "queue_name": "example"}, None
            )
            self.assertEqual(result["statusCode"], 200)
        self.assertEqual(submit.call_count, 3)
        submit.assert_called_with(42)
        aws.assert_not_called()

    @patch("boto3.client")
    @patch("challenge_cleanup_lambda.request_worker_cleanup")
    @patch(
        "challenge_cleanup_lambda.get_pending_submission_count", return_value=0
    )
    def test_handoff_failure_reschedules_without_provider_details(
        self, pending, submit, aws
    ):
        submit.side_effect = [RuntimeError("Private provider response"), {}]
        with self.assertLogs(level="WARNING") as logs:
            for _ in range(2):
                result = self.module.handler(
                    {"challenge_pk": 42, "queue_name": "example"}, None
                )
                self.assertEqual(result["statusCode"], 200)
        self.assertNotIn("Private provider response", str(logs.output))
        self.assertEqual(aws.return_value.create_schedule.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in aws.call_args_list],
            ["scheduler", "scheduler"],
        )

    @patch("challenge_cleanup_lambda.reschedule_cleanup", return_value=False)
    @patch(
        "challenge_cleanup_lambda.request_worker_cleanup",
        side_effect=RuntimeError("private"),
    )
    @patch(
        "challenge_cleanup_lambda.get_pending_submission_count", return_value=0
    )
    def test_double_failure_is_retryable(self, pending, submit, retry):
        with self.assertRaises(RuntimeError) as error:
            self.module.handler(
                {"challenge_pk": 42, "queue_name": "example"}, None
            )
        self.assertNotIn("private", str(error.exception))
        retry.assert_called_once()

    @patch("boto3.client")
    @patch("challenge_cleanup_lambda.request_worker_cleanup")
    @patch("challenge_cleanup_lambda.get_pending_submission_count")
    def test_pending_submissions_skip_cleanup_and_db_clear(
        self, mock_pending, mock_clear_state, mock_boto_client
    ):
        mock_pending.return_value = 3
        mock_scheduler = MagicMock()
        mock_boto_client.return_value = mock_scheduler

        response = self.module.handler(
            {"challenge_pk": 42, "queue_name": "chal-queue"}, None
        )

        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertIn("pending", body["message"])
        mock_clear_state.assert_not_called()
        mock_scheduler.create_schedule.assert_called_once()

    @patch("boto3.client")
    def test_reschedule_cleanup_uses_unique_schedule_name(
        self, mock_boto_client
    ):
        """
        ActionAfterCompletion=DELETE only removes the invoking schedule
        after the Lambda finishes. create_schedule with the fixed base
        name therefore conflicts; retries must use a distinct name.
        """
        mock_scheduler = MagicMock()
        mock_boto_client.return_value = mock_scheduler

        ok = self.module.reschedule_cleanup(42, "chal-queue")

        self.assertTrue(ok)
        mock_scheduler.create_schedule.assert_called_once()
        kwargs = mock_scheduler.create_schedule.call_args.kwargs
        schedule_name = kwargs["Name"]
        base_name = "evalai-cleanup-challenge-production-42"
        self.assertNotEqual(schedule_name, base_name)
        self.assertTrue(schedule_name.startswith(base_name + "-r"))
        self.assertLessEqual(len(schedule_name), 64)
        self.assertEqual(kwargs["ActionAfterCompletion"], "DELETE")
        self.assertIn("chal-queue", kwargs["Target"]["Input"])

    @patch("boto3.client")
    @patch("challenge_cleanup_lambda.request_worker_cleanup")
    @patch("challenge_cleanup_lambda.get_pending_submission_count")
    def test_pending_check_failure_reschedules_with_unique_name(
        self, mock_pending, mock_clear_state, mock_boto_client
    ):
        mock_pending.side_effect = RuntimeError("API down")
        mock_scheduler = MagicMock()
        mock_boto_client.return_value = mock_scheduler

        response = self.module.handler(
            {"challenge_pk": 42, "queue_name": "chal-queue"}, None
        )

        self.assertEqual(response["statusCode"], 200)
        mock_clear_state.assert_not_called()
        kwargs = mock_scheduler.create_schedule.call_args.kwargs
        self.assertNotEqual(
            kwargs["Name"],
            "evalai-cleanup-challenge-production-42",
        )

    @patch("challenge_cleanup_lambda.urlopen")
    def test_request_worker_cleanup_posts_to_api(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {"status": "queued"}
        ).encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_response.__exit__.return_value = False
        mock_urlopen.return_value = mock_response

        payload = self.module.request_worker_cleanup(7)

        self.assertEqual(payload["status"], "queued")
        self.assertIn(
            "/v2/challenge/7/clear_worker_state/",
            mock_urlopen.call_args[0][0].full_url,
        )
        request = mock_urlopen.call_args[0][0]
        self.assertEqual(request.get_method(), "POST")
        self.assertIn("/clear_worker_state/", request.full_url)
        self.assertEqual(
            request.get_header("Authorization"), "Bearer test-token"
        )

    @patch("challenge_cleanup_lambda.urlopen")
    def test_request_worker_cleanup_surfaces_http_error(self, mock_urlopen):
        mock_urlopen.side_effect = HTTPError(
            url="https://eval.ai/api/...",
            code=500,
            msg="server error",
            hdrs=None,
            fp=MagicMock(read=MagicMock(return_value=b"boom")),
        )

        with self.assertRaises(RuntimeError) as ctx:
            self.module.request_worker_cleanup(7)

        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertNotIn("boom", str(ctx.exception))

    @patch("challenge_cleanup_lambda.get_pending_submission_count")
    def test_invalid_cleanup_payload_stops_before_the_api(self, pending):
        for value in (0, "", "unknown", None, False):
            result = self.module.handler(
                {"challenge_pk": value, "queue_name": "example"}, None
            )
            self.assertEqual(result["statusCode"], 400)
        pending.assert_not_called()

    @patch("boto3.client")
    @patch(
        "challenge_cleanup_lambda.get_pending_submission_count", return_value=1
    )
    def test_unavailable_scheduler_surfaces_a_retryable_failure(
        self, pending, client
    ):
        client.return_value.create_schedule.side_effect = RuntimeError(
            "private scheduler response"
        )
        with self.assertLogs(level="WARNING") as logs, self.assertRaises(
            RuntimeError
        ):
            self.module.handler(
                {"challenge_pk": "42", "queue_name": "example"}, None
            )
        self.assertNotIn("private scheduler response", str(logs.output))
        pending.assert_called_once_with(42)

    @patch("challenge_cleanup_lambda.urlopen")
    def test_connection_error_does_not_return_transport_details(
        self, open_url
    ):
        from urllib.error import URLError

        open_url.side_effect = URLError("private upstream response")
        with self.assertRaises(RuntimeError) as error:
            self.module.request_worker_cleanup(7)
        self.assertNotIn("private upstream response", str(error.exception))
