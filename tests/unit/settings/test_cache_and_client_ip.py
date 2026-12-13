import importlib
import os
from contextlib import contextmanager
from unittest import mock

from django.test import SimpleTestCase


class TestProductionCacheAndClientIP(SimpleTestCase):
    """
    The cache holds every rate limit's counts and the code-upload worker
    alert's once-per-interval marker. The deployed env files set
    MEMCACHED_LOCATION to "None", so the cache could not be reached and all
    of those silently did nothing.
    """

    @contextmanager
    def _environment(self, **overrides):
        # settings.prod refuses to import without a real SECRET_KEY.
        environment = {"SECRET_KEY": "a-unique-secret-key-used-only-by-tests"}
        environment.update(overrides)
        with mock.patch.dict(os.environ, environment, clear=False):
            if "MEMCACHED_LOCATION" not in overrides:
                os.environ.pop("MEMCACHED_LOCATION", None)
            yield

    def _rebuild(self, *module_names):
        # `from .common import *` does not re-execute common, so common is
        # rebuilt first; see test_storage_domain.py.
        import settings.common

        importlib.reload(settings.common)
        module = None
        for name in module_names:
            module = importlib.reload(importlib.import_module(name))
        return module

    def _reload_prod(self, **overrides):
        with self._environment(**overrides):
            return self._rebuild("settings.prod")

    def _reload_staging(self, **overrides):
        with self._environment(**overrides):
            return self._rebuild("settings.prod", "settings.staging")

    def tearDown(self):
        # The reloads mutate module state that outlives the test.
        self._reload_prod()
        self._reload_staging()

    def test_uses_the_compose_memcached_service_when_no_location_is_set(self):
        for value in (None, "", "None", " None "):
            with self.subTest(value=value):
                overrides = (
                    {} if value is None else {"MEMCACHED_LOCATION": value}
                )
                prod = self._reload_prod(**overrides)

                self.assertEqual(
                    prod.CACHES["default"]["LOCATION"], "memcached:11211"
                )

    def test_keeps_a_location_that_is_set(self):
        prod = self._reload_prod(MEMCACHED_LOCATION="cache.internal:11211")

        self.assertEqual(
            prod.CACHES["default"]["LOCATION"], "cache.internal:11211"
        )

    def test_client_ip_is_the_address_the_load_balancer_saw(self):
        # Load balancer, then nginx: the client's address is the second
        # entry from the end of X-Forwarded-For.
        self.assertEqual(self._reload_prod().REST_FRAMEWORK["NUM_PROXIES"], 2)
        self.assertEqual(
            self._reload_staging().REST_FRAMEWORK["NUM_PROXIES"], 2
        )

    def test_dev_and_test_keep_reading_the_address_directly(self):
        import settings.common

        common = importlib.reload(settings.common)

        self.assertNotIn("NUM_PROXIES", common.REST_FRAMEWORK)
