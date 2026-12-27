import contextvars
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from jobs.endpoint_safety import EndpointTarget

from scripts.workers.endpoint_runner import (
    _MAX_RESPONSE_BYTES,
    load_prompt_manifest,
    run_endpoint_rollout,
)


def _mock_response(status, body, headers=None):
    response = MagicMock()
    response.status = status
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
    response.data = raw
    response.stream.return_value = [raw] if raw else []
    response.headers = headers or {}
    return response


class EndpointRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.manifest = os.path.join(self.tmpdir.name, "prompts.jsonl")
        self.output = os.path.join(self.tmpdir.name, "predictions.jsonl")
        self.config = {
            "protocol": "openai_chat_completions",
            "concurrency": 2,
            "request_timeout_s": 30,
            "max_retries": 2,
            "max_tokens": 256,
            "temperature": 0.0,
            "max_prompts": 10,
            "allowed_hosts": [],
            "require_api_key": False,
        }
        self.target = EndpointTarget(
            host="api.example.org",
            port=443,
            address="93.184.216.34",
            path="/v1/chat/completions",
        )

    def _write_manifest(self, lines):
        with open(self.manifest, "w", encoding="utf-8") as handle:
            for line in lines:
                handle.write(line + "\n")

    def test_load_prompt_manifest_strips_reference_and_normalizes(self):
        self._write_manifest(
            [
                json.dumps(
                    {
                        "id": "q1",
                        "messages": [
                            {
                                "role": "user",
                                "content": "Capital of Ukraine?",
                                "secret_note": "drop-me",
                            }
                        ],
                        "reference": "Kyiv",
                        "gold": "Kyiv",
                    }
                ),
                "",
                json.dumps(
                    {
                        "id": "q2",
                        "prompt": "2 + 2?",
                        "answer": "4",
                    }
                ),
            ]
        )
        prompts = load_prompt_manifest(self.manifest, max_prompts=5)
        self.assertEqual(len(prompts), 2)
        self.assertEqual(
            prompts[0],
            {
                "id": "q1",
                "messages": [
                    {"role": "user", "content": "Capital of Ukraine?"}
                ],
            },
        )
        self.assertEqual(
            prompts[1],
            {
                "id": "q2",
                "messages": [{"role": "user", "content": "2 + 2?"}],
            },
        )

    def test_load_prompt_manifest_rejects_empty_or_oversized(self):
        self._write_manifest([""])
        with self.assertRaises(ValueError):
            load_prompt_manifest(self.manifest, max_prompts=5)

        self._write_manifest(
            [
                json.dumps({"id": "1", "prompt": "a"}),
                json.dumps({"id": "2", "prompt": "b"}),
            ]
        )
        with self.assertRaises(ValueError):
            load_prompt_manifest(self.manifest, max_prompts=1)

    @patch("scripts.workers.endpoint_runner.open_pinned_https_pool")
    @patch("scripts.workers.endpoint_runner.resolve_endpoint_target")
    def test_rollout_strips_reference_sets_headers_and_aggregates_telemetry(
        self, mock_resolve, mock_open_pool
    ):
        mock_resolve.return_value = self.target
        pool = MagicMock()
        mock_open_pool.return_value.__enter__.return_value = pool

        self._write_manifest(
            [
                json.dumps(
                    {
                        "id": "q1",
                        "messages": [{"role": "user", "content": "hi"}],
                        "reference": "NEVER_SEND_THIS",
                    }
                ),
                json.dumps(
                    {
                        "id": "q2",
                        "prompt": "bye",
                        "answer": "NEVER_SEND_EITHER",
                    }
                ),
            ]
        )

        pool.urlopen.side_effect = [
            _mock_response(
                200,
                {
                    "choices": [
                        {
                            "message": {"content": "hello"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            ),
            _mock_response(
                200,
                {
                    "choices": [
                        {
                            "message": {"content": "goodbye"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 4},
                },
            ),
        ]

        telemetry = run_endpoint_rollout(
            "https://api.example.org/v1",
            "gpt-test",
            self.manifest,
            self.output,
            self.config,
            api_key="sk-secret-key",
        )
        self.assertEqual(telemetry["total_requests"], 2)
        self.assertEqual(telemetry["succeeded_requests"], 2)
        self.assertEqual(telemetry["failed_requests"], 0)
        self.assertEqual(telemetry["prompt_tokens"], 18)
        self.assertEqual(telemetry["completion_tokens"], 9)
        self.assertEqual(telemetry["model"], "gpt-test")

        for call in pool.urlopen.call_args_list:
            self.assertEqual(call.args[0], "POST")
            self.assertEqual(call.args[1], "/v1/chat/completions")
            self.assertEqual(call.kwargs["headers"]["Host"], "api.example.org")
            self.assertEqual(
                call.kwargs["headers"]["Authorization"],
                "Bearer sk-secret-key",
            )
            self.assertFalse(call.kwargs["retries"])
            self.assertFalse(call.kwargs["redirect"])
            body_text = call.kwargs["body"].decode("utf-8")
            self.assertNotIn("NEVER_SEND_THIS", body_text)
            self.assertNotIn("NEVER_SEND_EITHER", body_text)

        with open(self.output, "r", encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle]
        self.assertEqual([row["id"] for row in rows], ["q1", "q2"])
        self.assertTrue(all(row["ok"] for row in rows))

    @patch("scripts.workers.endpoint_runner.open_pinned_https_pool")
    @patch("scripts.workers.endpoint_runner.resolve_endpoint_target")
    def test_retries_429_and_503_but_not_401_and_redacts_errors(
        self, mock_resolve, mock_open_pool
    ):
        mock_resolve.return_value = self.target
        pool = MagicMock()
        mock_open_pool.return_value.__enter__.return_value = pool
        sleeps = []

        self._write_manifest([json.dumps({"id": "q1", "prompt": "hi"})])
        pool.urlopen.side_effect = [
            _mock_response(429, {}, headers={"Retry-After": "1"}),
            _mock_response(503, {}),
            _mock_response(
                200,
                {
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                },
            ),
        ]
        telemetry = run_endpoint_rollout(
            "https://api.example.org/v1",
            "gpt-test",
            self.manifest,
            self.output,
            self.config,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(telemetry["succeeded_requests"], 1)
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(sleeps[0], 1.0)

        # 401 must not be retried.
        pool.urlopen.reset_mock()
        pool.urlopen.side_effect = [_mock_response(401, {})]
        telemetry_401 = run_endpoint_rollout(
            "https://api.example.org/v1",
            "gpt-test",
            self.manifest,
            self.output,
            self.config,
            api_key="sk-must-be-redacted",
            sleep_fn=sleeps.append,
        )
        self.assertEqual(pool.urlopen.call_count, 1)
        self.assertEqual(telemetry_401["failed_requests"], 1)

        # Exceptions embedding the API key must be redacted in predictions.jsonl.
        pool.urlopen.reset_mock()
        pool.urlopen.side_effect = OSError(
            "connection reset with sk-must-be-redacted"
        )
        self.config["max_retries"] = 0
        run_endpoint_rollout(
            "https://api.example.org/v1",
            "gpt-test",
            self.manifest,
            self.output,
            self.config,
            api_key="sk-must-be-redacted",
            sleep_fn=sleeps.append,
        )
        with open(self.output, "r", encoding="utf-8") as handle:
            row = json.loads(handle.readline())
        self.assertFalse(row["ok"])
        self.assertNotIn("sk-must-be-redacted", row["error"])

    @patch("scripts.workers.endpoint_runner.open_pinned_https_pool")
    @patch("scripts.workers.endpoint_runner.resolve_endpoint_target")
    def test_verify_owner_loss_aborts_rollout(
        self, mock_resolve, mock_open_pool
    ):
        mock_resolve.return_value = self.target
        self._write_manifest([json.dumps({"id": "q1", "prompt": "hi"})])

        def lost():
            raise RuntimeError("Ownership lost")

        with self.assertRaisesRegex(RuntimeError, "Ownership lost"):
            run_endpoint_rollout(
                "https://api.example.org/v1",
                "gpt-test",
                self.manifest,
                self.output,
                self.config,
                verify_owner=lost,
            )
        mock_open_pool.assert_not_called()

    @patch("scripts.workers.endpoint_runner.open_pinned_https_pool")
    @patch("scripts.workers.endpoint_runner.resolve_endpoint_target")
    def test_contextvars_propagated_to_executor_thread(
        self, mock_resolve, mock_open_pool
    ):
        owner_var = contextvars.ContextVar("owner", default=None)
        mock_resolve.return_value = self.target
        pool = MagicMock()
        mock_open_pool.return_value.__enter__.return_value = pool
        pool.urlopen.return_value = _mock_response(
            200,
            {"choices": [{"message": {"content": "ok"}}], "usage": {}},
        )
        self._write_manifest([json.dumps({"id": "q1", "prompt": "hi"})])
        seen = []

        token = owner_var.set("lease-123")
        try:
            run_endpoint_rollout(
                "https://api.example.org/v1",
                "gpt-test",
                self.manifest,
                self.output,
                self.config,
                verify_owner=lambda: seen.append(owner_var.get()),
            )
        finally:
            owner_var.reset(token)

        self.assertEqual(seen, ["lease-123"])

    @patch("scripts.workers.endpoint_runner.open_pinned_https_pool")
    @patch("scripts.workers.endpoint_runner.resolve_endpoint_target")
    def test_oversized_response_and_malformed_json_fail_without_retry(
        self, mock_resolve, mock_open_pool
    ):
        mock_resolve.return_value = self.target
        pool = MagicMock()
        mock_open_pool.return_value.__enter__.return_value = pool
        self._write_manifest([json.dumps({"id": "q1", "prompt": "hi"})])

        oversized = _mock_response(200, b"x" * (_MAX_RESPONSE_BYTES + 1))
        pool.urlopen.side_effect = [oversized]
        run_endpoint_rollout(
            "https://api.example.org/v1",
            "gpt-test",
            self.manifest,
            self.output,
            self.config,
        )
        self.assertEqual(pool.urlopen.call_count, 1)
        with open(self.output, "r", encoding="utf-8") as handle:
            row = json.loads(handle.readline())
        self.assertFalse(row["ok"])
        self.assertIn("size limit", row["error"])

        for bad_body in (
            b"[1, 2]",
            json.dumps(
                {"choices": [{"message": {"content": "ok"}}], "usage": "bad"}
            ).encode("utf-8"),
        ):
            with self.subTest(body=bad_body):
                pool.urlopen.reset_mock()
                pool.urlopen.side_effect = [_mock_response(200, bad_body)]
                run_endpoint_rollout(
                    "https://api.example.org/v1",
                    "gpt-test",
                    self.manifest,
                    self.output,
                    self.config,
                )
                self.assertEqual(pool.urlopen.call_count, 1)
                with open(self.output, "r", encoding="utf-8") as handle:
                    row = json.loads(handle.readline())
                self.assertFalse(row["ok"])

    @patch("scripts.workers.endpoint_runner.open_pinned_https_pool")
    @patch("scripts.workers.endpoint_runner.resolve_endpoint_target")
    def test_redacts_api_key_in_successful_response_content(
        self, mock_resolve, mock_open_pool
    ):
        mock_resolve.return_value = self.target
        pool = MagicMock()
        mock_open_pool.return_value.__enter__.return_value = pool
        self._write_manifest([json.dumps({"id": "q1", "prompt": "hi"})])
        key = "sk-echoed-secret-999"
        pool.urlopen.return_value = _mock_response(
            200,
            {
                "choices": [
                    {
                        "message": {"content": "password reset and " + key},
                        "finish_reason": key,
                    }
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 4},
            },
        )
        run_endpoint_rollout(
            "https://api.example.org/v1",
            "gpt-test",
            self.manifest,
            self.output,
            self.config,
            api_key=key,
        )
        with open(self.output, "r", encoding="utf-8") as handle:
            row = json.loads(handle.readline())
        self.assertTrue(row["ok"])
        self.assertEqual(row["output"], "password reset and [REDACTED]")
        self.assertEqual(row["finish_reason"], "[REDACTED]")
