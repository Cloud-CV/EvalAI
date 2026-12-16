import importlib
import os
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase


class TestChallengeWorkerLogRetention(SimpleTestCase):
    """
    New challenge worker log groups get this retention period. Production
    keeps logs longer than staging and dev, and a value CloudWatch does not
    accept must fail at startup rather than on every challenge.
    """

    def _reload_common(self, **overrides):
        with mock.patch.dict(os.environ, overrides, clear=False):
            if "CHALLENGE_WORKER_LOG_RETENTION_DAYS" not in overrides:
                os.environ.pop("CHALLENGE_WORKER_LOG_RETENTION_DAYS", None)
            import settings.common

            return importlib.reload(settings.common)

    def tearDown(self):
        # The reload mutates module state that outlives the test, so put the
        # module back the way the ambient environment builds it.
        import settings.common

        importlib.reload(settings.common)

    def test_production_keeps_logs_for_90_days(self):
        common = self._reload_common(ENVIRONMENT="production")
        self.assertEqual(common.CHALLENGE_WORKER_LOG_RETENTION_DAYS, 90)

    def test_other_environments_keep_logs_for_30_days(self):
        for environment in ("staging", "dev"):
            with self.subTest(environment=environment):
                common = self._reload_common(ENVIRONMENT=environment)
                self.assertEqual(
                    common.CHALLENGE_WORKER_LOG_RETENTION_DAYS, 30
                )

    def test_environment_variable_overrides_the_default(self):
        common = self._reload_common(
            ENVIRONMENT="production", CHALLENGE_WORKER_LOG_RETENTION_DAYS="365"
        )
        self.assertEqual(common.CHALLENGE_WORKER_LOG_RETENTION_DAYS, 365)

    def test_a_period_cloudwatch_does_not_accept_is_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            self._reload_common(CHALLENGE_WORKER_LOG_RETENTION_DAYS="45")
