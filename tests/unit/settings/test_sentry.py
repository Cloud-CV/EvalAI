import copy
import importlib
import json
import os
import sys
from unittest import mock

from django.test import SimpleTestCase


def _run_prod_settings():
    """Run settings.prod once: import it, or reload it if it is imported."""
    if "settings.prod" in sys.modules:
        importlib.reload(sys.modules["settings.prod"])
    else:
        importlib.import_module("settings.prod")


class TestSentrySettings(SimpleTestCase):
    """settings.prod starts Sentry for production, staging and the workers."""

    def _init_options(self, **environment):
        # settings.prod refuses to import without a real SECRET_KEY.
        environment.setdefault(
            "SECRET_KEY", "a-unique-secret-key-used-only-by-tests"
        )
        removed = {"ENVIRONMENT", "SENTRY_RELEASE", "EVALAI_GIT_REVISION"}
        removed -= set(environment)
        with mock.patch.dict(os.environ, environment), mock.patch(
            "sentry_sdk.init"
        ) as init:
            for name in removed:
                os.environ.pop(name, None)
            import settings.common

            importlib.reload(settings.common)
            _run_prod_settings()
        init.assert_called_once()
        return init.call_args.kwargs

    def tearDown(self):
        # The reloads mutate module state that outlives the test.
        import settings.common

        with mock.patch.dict(
            os.environ,
            {"SECRET_KEY": "a-unique-secret-key-used-only-by-tests"},
        ), mock.patch("sentry_sdk.init"):
            importlib.reload(settings.common)
            _run_prod_settings()

    def test_production_traces_a_tenth_of_requests(self):
        options = self._init_options(ENVIRONMENT="production")

        self.assertEqual(options["traces_sample_rate"], 0.1)
        self.assertEqual(options["profiles_sample_rate"], 1.0)
        self.assertEqual(options["environment"], "production")

    def test_a_worker_without_an_environment_traces_a_tenth(self):
        self.assertEqual(self._init_options()["traces_sample_rate"], 0.1)

    def test_staging_traces_every_request(self):
        options = self._init_options(ENVIRONMENT="staging")

        self.assertEqual(options["traces_sample_rate"], 1.0)

    def test_release_is_the_commit_the_image_was_built_from(self):
        options = self._init_options(EVALAI_GIT_REVISION="486ad919abc")

        self.assertEqual(options["release"], "486ad919abc")

    def test_sentry_release_wins_over_the_image_commit(self):
        options = self._init_options(
            SENTRY_RELEASE="evalai@1.2.3", EVALAI_GIT_REVISION="486ad919abc"
        )

        self.assertEqual(options["release"], "evalai@1.2.3")

    def test_an_unknown_commit_leaves_the_release_to_the_sdk(self):
        for value in ("unknown", "", "  "):
            with self.subTest(value=value):
                options = self._init_options(EVALAI_GIT_REVISION=value)

                self.assertIsNone(options["release"])

    def test_a_verification_key_or_reset_token_in_a_url_is_filtered(self):
        """Errors and traces keep the URL, but not the secret in it."""
        options = self._init_options(ENVIRONMENT="production")
        verify = "/api/auth/registration/account-confirm-email/"
        reset = "/auth/api/password/reset/confirm/"
        event = {
            "request": {
                "url": "https://eval.ai" + verify + "Mw:1tKx:fakekey/"
            },
            "breadcrumbs": {
                "values": [
                    {"message": "Not Found: " + verify + "Mw:1tKx:fakekey/"},
                    {
                        "data": {
                            "url": "https://eval.ai"
                            + reset
                            + "Nzg/cz8l-faketoken"
                        }
                    },
                ]
            },
        }
        for hook in ("before_send", "before_send_transaction"):
            with self.subTest(hook=hook):
                sent = options[hook](copy.deepcopy(event), {})

                text = json.dumps(sent)
                for secret in ("Mw:1tKx:fakekey", "Nzg", "cz8l-faketoken"):
                    self.assertNotIn(secret, text)
                self.assertEqual(
                    sent["request"]["url"],
                    "https://eval.ai" + verify + "[Filtered]/",
                )
                self.assertEqual(
                    sent["breadcrumbs"]["values"][1]["data"]["url"],
                    "https://eval.ai" + reset + "[Filtered]/[Filtered]",
                )

    def test_a_verification_key_is_filtered_from_stack_frame_variables(self):
        """A database error while verifying leaves the key in local
        variables: allauth's own, its key.lower() lookup and Django's view
        arguments."""
        options = self._init_options(ENVIRONMENT="production")
        key = "Mw:1tKx:fakekey"
        frames = [
            {"function": "from_key", "vars": {"key": key, "cls": "<class>"}},
            {"function": "get_object", "vars": {"key": key.lower()}},
            {
                "function": "_get_response",
                "vars": {"callback_kwargs": {"key": key}},
            },
        ]
        event = {
            "request": {
                "url": "https://eval.ai/api/auth/registration/"
                "account-confirm-email/" + key + "/"
            },
            "exception": {"values": [{"stacktrace": {"frames": frames}}]},
        }

        sent = options["before_send"](copy.deepcopy(event), {})

        self.assertNotIn("fakekey", json.dumps(sent))
        sent_frames = sent["exception"]["values"][0]["stacktrace"]["frames"]
        self.assertEqual(
            sent_frames[0]["vars"], {"key": "[Filtered]", "cls": "<class>"}
        )

    def test_allauths_own_links_are_filtered_with_their_frame_variables(self):
        """allauth's routes are mounted under /api/allauth/accounts/ and take
        a verification key, or a user ID and reset token, too."""
        options = self._init_options(ENVIRONMENT="production")
        cases = [
            (
                "confirm-email/Mw:1tKx:fakekey/",
                "confirm-email/[Filtered]/",
                {"key": "Mw:1tKx:fakekey"},
            ),
            (
                "password/reset/key/2s-cz8l-faketoken/",
                "password/reset/key/[Filtered]/",
                {"uidb36": "2s", "key": "cz8l-faketoken"},
            ),
        ]
        for path, filtered_path, frame_vars in cases:
            with self.subTest(path=path):
                url = "https://eval.ai/api/allauth/accounts/"
                event = {
                    "request": {"url": url + path},
                    "exception": {
                        "values": [
                            {
                                "stacktrace": {
                                    "frames": [{"vars": dict(frame_vars)}]
                                }
                            }
                        ]
                    },
                }

                sent = options["before_send"](event, {})

                self.assertNotIn("fakekey", json.dumps(sent))
                self.assertNotIn("faketoken", json.dumps(sent))
                self.assertEqual(sent["request"]["url"], url + filtered_path)

    def test_a_route_name_with_encoded_letters_is_filtered(self):
        options = self._init_options(ENVIRONMENT="production")
        for url, filtered in [
            (
                "https://eval.ai/api/auth/registration/%61ccount-confirm-email/"
                "Mw:1tKx:fakekey/",
                "https://eval.ai/api/auth/registration/%61ccount-confirm-email/"
                "[Filtered]/",
            ),
            (
                "https://eval.ai/auth/api/password/reset/%63onfirm/Nzg/"
                "cz8l-faketoken",
                "https://eval.ai/auth/api/password/reset/%63onfirm/[Filtered]/"
                "[Filtered]",
            ),
        ]:
            with self.subTest(url=url):
                sent = options["before_send"](
                    {
                        "breadcrumbs": {
                            "values": [{"message": "Not Found: " + url}]
                        }
                    },
                    {},
                )

                self.assertEqual(
                    sent["breadcrumbs"]["values"][0]["message"],
                    "Not Found: " + filtered,
                )

    def test_a_variable_named_key_is_kept_where_no_url_has_a_secret(self):
        options = self._init_options(ENVIRONMENT="production")
        event = {
            "request": {"url": "https://eval.ai/api/jobs/submission/1"},
            "exception": {
                "values": [
                    {"stacktrace": {"frames": [{"vars": {"key": "score"}}]}}
                ]
            },
        }

        sent = options["before_send"](event, {})

        frame = sent["exception"]["values"][0]["stacktrace"]["frames"][0]
        self.assertEqual(frame["vars"], {"key": "score"})

    def test_a_secret_in_a_url_encoded_inside_another_is_filtered(self):
        options = self._init_options(ENVIRONMENT="production")
        url = (
            "https://example.com/?next=%2Fapi%2Fauth%2Fregistration"
            "%2Faccount-confirm-email%2FMw%3A1tKx%3Afakekey%2F&lang=en"
        )

        sent = options["before_send"]({"request": {"url": url}}, {})

        self.assertEqual(
            sent["request"]["url"],
            "https://example.com/?next=%2Fapi%2Fauth%2Fregistration"
            "%2Faccount-confirm-email%2F[Filtered]%2F&lang=en",
        )

    def test_download_grants_are_removed_from_urls_and_query_strings(self):
        options = self._init_options(ENVIRONMENT="production")
        for hook in ("before_send", "before_send_transaction"):
            event = {
                "request": {
                    "url": "https://example.com/submission_files/log/?ticket=temporary-log-ticket",
                    "query_string": "ticket=temporary-log-ticket",
                },
                "breadcrumbs": {
                    "values": [
                        {
                            "url": "https://example.com/file?AWSAccessKeyId=example-identity&Signature=test%2Bsignature"
                        }
                    ]
                },
            }
            sent = json.dumps(options[hook](event, {}))
            self.assertNotIn("temporary-log-ticket", sent)
            self.assertNotIn("example-identity", sent)
            self.assertNotIn("test%2Bsignature", sent)

    def test_other_urls_are_sent_as_they_are(self):
        options = self._init_options(ENVIRONMENT="production")
        urls = [
            "https://eval.ai/api/jobs/challenge_phase_split/4953/leaderboard/",
            # The reset form posts its token in the body, not the URL.
            "https://eval.ai/api/auth/password/reset/confirm/",
        ]
        for url in urls:
            with self.subTest(url=url):
                sent = options["before_send"]({"request": {"url": url}}, {})

                self.assertEqual(sent["request"]["url"], url)
