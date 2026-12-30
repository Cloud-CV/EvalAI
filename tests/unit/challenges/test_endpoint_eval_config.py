import unittest

from challenges.endpoint_eval_config import (
    DEFAULT_ENDPOINT_EVAL_CONFIG,
    validate_allowed_host_pattern,
    validate_endpoint_eval_config,
    validate_endpoint_evaluation_mode,
)


class EndpointEvalConfigTests(unittest.TestCase):
    def test_defaults_filled_when_config_is_none(self):
        result = validate_endpoint_eval_config(
            None, is_endpoint_evaluation=True
        )
        self.assertEqual(result, DEFAULT_ENDPOINT_EVAL_CONFIG)
        self.assertIsNot(
            result["allowed_hosts"],
            DEFAULT_ENDPOINT_EVAL_CONFIG["allowed_hosts"],
        )

    def test_partial_config_merges_defaults_and_normalizes(self):
        result = validate_endpoint_eval_config(
            {
                "concurrency": 8,
                "temperature": 1,
                "require_api_key": True,
                "allowed_hosts": [
                    "API.Example.COM",
                    "api.example.com",
                    "*.Models.Example.org",
                ],
            },
            is_endpoint_evaluation=True,
        )
        self.assertEqual(result["protocol"], "openai_chat_completions")
        self.assertEqual(result["concurrency"], 8)
        self.assertEqual(result["temperature"], 1.0)
        self.assertIsInstance(result["temperature"], float)
        self.assertTrue(result["require_api_key"])
        self.assertEqual(
            result["allowed_hosts"],
            ["api.example.com", "*.models.example.org"],
        )

    def test_disabled_mode_allows_none_or_empty_dict(self):
        self.assertIsNone(
            validate_endpoint_eval_config(None, is_endpoint_evaluation=False)
        )
        self.assertIsNone(
            validate_endpoint_eval_config({}, is_endpoint_evaluation=False)
        )

    def test_disabled_mode_rejects_non_empty_config(self):
        with self.assertRaises(ValueError):
            validate_endpoint_eval_config(
                {"concurrency": 2}, is_endpoint_evaluation=False
            )
        with self.assertRaises(ValueError):
            validate_endpoint_eval_config("bad", is_endpoint_evaluation=False)

    def test_rejects_non_dict_and_unknown_keys(self):
        for bad in ("string", [], 123, {"unknown_key": 1}):
            with self.subTest(config=bad):
                with self.assertRaises(ValueError):
                    validate_endpoint_eval_config(
                        bad, is_endpoint_evaluation=True
                    )

    def test_rejects_non_string_unknown_keys_with_value_error(self):
        for bad in ({1: "bad"}, {1: "bad", "extra": True}):
            with self.subTest(config=bad):
                with self.assertRaisesRegex(
                    ValueError, "Unknown endpoint_eval_config keys"
                ):
                    validate_endpoint_eval_config(
                        bad, is_endpoint_evaluation=True
                    )

    def test_rejects_huge_integers_and_non_finite_floats(self):
        for bad in (
            {"temperature": 10**400},
            {"temperature": -(10**400)},
            {"temperature": float("nan")},
            {"temperature": float("inf")},
            {"temperature": float("-inf")},
        ):
            with self.subTest(config=bad):
                with self.assertRaises(ValueError):
                    validate_endpoint_eval_config(
                        bad, is_endpoint_evaluation=True
                    )

    def test_rejects_invalid_protocol(self):
        with self.assertRaises(ValueError):
            validate_endpoint_eval_config(
                {"protocol": "grpc"}, is_endpoint_evaluation=True
            )

    def test_rejects_out_of_range_and_bool_numeric_values(self):
        cases = (
            {"concurrency": 0},
            {"concurrency": 17},
            {"concurrency": True},
            {"request_timeout_s": 4},
            {"request_timeout_s": 181},
            {"max_retries": -1},
            {"max_retries": 6},
            {"max_retries": False},
            {"max_tokens": 0},
            {"max_tokens": 32769},
            {"max_prompts": 0},
            {"max_prompts": 10001},
            {"temperature": -0.1},
            {"temperature": 2.1},
            {"temperature": True},
            {"require_api_key": "yes"},
            {"allowed_hosts": "api.example.com"},
        )
        for config in cases:
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    validate_endpoint_eval_config(
                        config, is_endpoint_evaluation=True
                    )

    def test_allowed_host_patterns(self):
        self.assertEqual(
            validate_allowed_host_pattern("API.Example.COM"),
            "api.example.com",
        )
        self.assertEqual(
            validate_allowed_host_pattern("*.Inference.Example.COM"),
            "*.inference.example.com",
        )
        for bad in (
            "",
            None,
            "https://api.example.com",
            "api.example.com:443",
            "api.example.com/v1",
            "api example.com",
            "localhost",
            "127.0.0.1",
            "93.184.216.34",
            "::1",
            "*",
            "*.com",
            "*.*.example.com",
            "foo.*.example.com",
            "api\\example.com",
        ):
            with self.subTest(pattern=bad):
                with self.assertRaises(ValueError):
                    validate_allowed_host_pattern(bad)

    def test_mode_mutual_exclusivity(self):
        validate_endpoint_evaluation_mode(False, is_docker_based=True)
        validate_endpoint_evaluation_mode(True)
        for flag in (
            "remote_evaluation",
            "is_docker_based",
            "is_static_dataset_code_upload",
        ):
            with self.subTest(flag=flag):
                with self.assertRaises(ValueError):
                    validate_endpoint_evaluation_mode(True, **{flag: True})

    def test_parse_submission_meta_attributes_shapes(self):
        from challenges.utils import parse_submission_meta_attributes

        self.assertEqual(
            parse_submission_meta_attributes({"submission_metadata": None}),
            {},
        )
        self.assertEqual(
            parse_submission_meta_attributes(
                {
                    "submission_metadata": [
                        {"name": "lr", "type": "text", "value": "1e-4"},
                        {
                            "name": "tags",
                            "type": "checkbox",
                            "values": ["a", "b"],
                        },
                    ]
                }
            ),
            {"lr": "1e-4", "tags": ["a", "b"]},
        )
        self.assertEqual(
            parse_submission_meta_attributes(
                {"submission_metadata": {"endpoint_eval": {"failed": 0}}}
            ),
            {},
        )
        self.assertEqual(
            parse_submission_meta_attributes(
                {
                    "submission_metadata": {
                        "attributes": [
                            {"name": "lr", "type": "text", "value": "3e-4"},
                        ],
                        "endpoint_eval": {"failed": 0},
                    }
                }
            ),
            {"lr": "3e-4"},
        )
