import importlib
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
