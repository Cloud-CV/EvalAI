"""Settings that let production run on servers without permanent AWS keys."""

import importlib
import os
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import yaml
from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[3]
OPTIONAL = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "RDS_SSL_ROOT_CERT",
    "TRUSTED_PROXY_COUNT",
)


class _ReloadsSettings(SimpleTestCase):
    @contextmanager
    def _environment(self, **overrides):
        # settings.prod refuses to import without a real SECRET_KEY.
        environment = {"SECRET_KEY": "a-unique-secret-key-used-only-by-tests"}
        environment.update(overrides)
        with mock.patch.dict(os.environ, environment, clear=False):
            for name in OPTIONAL:
                if name not in overrides:
                    os.environ.pop(name, None)
            yield

    def _reload_prod(self, **overrides):
        # `from .common import *` does not re-execute common, so common is
        # rebuilt first; see test_storage_domain.py. A first import also runs
        # prod, which adds to common's lists, so common is rebuilt after it too.
        with self._environment(**overrides):
            common = importlib.reload(
                importlib.import_module("settings.common")
            )
            prod = importlib.import_module("settings.prod")
            importlib.reload(common)
            return importlib.reload(prod)

    def _reload_staging(self, **overrides):
        # Staging copies what settings.prod holds at the time.
        self._reload_prod(**overrides)
        with self._environment(**overrides):
            return importlib.reload(
                importlib.import_module("settings.staging")
            )

    def tearDown(self):
        # The reloads mutate module state that outlives the test.
        self._reload_staging()
        importlib.reload(importlib.import_module("settings.common"))


class TestProductionServerSettings(_ReloadsSettings):
    def test_without_keys_every_client_uses_the_server_role(self):
        for keys in (
            {},
            {"AWS_ACCESS_KEY_ID": "", "AWS_SECRET_ACCESS_KEY": ""},
        ):
            with self.subTest(keys=keys):
                prod = self._reload_prod(**keys)

                self.assertIsNone(prod.AWS_ACCESS_KEY_ID)
                self.assertIsNone(prod.AWS_SECRET_ACCESS_KEY)
                self.assertEqual(prod.CELERY_BROKER_URL, "sqs://")

    def test_keys_still_work_where_they_are_set(self):
        prod = self._reload_prod(
            AWS_ACCESS_KEY_ID="id", AWS_SECRET_ACCESS_KEY="secret"
        )

        self.assertEqual(prod.AWS_ACCESS_KEY_ID, "id")
        self.assertEqual(prod.CELERY_BROKER_URL, "sqs://id:secret@")

    def test_the_database_must_prove_its_identity(self):
        prod = self._reload_prod(RDS_SSL_ROOT_CERT="/run/evalai/rds-ca.pem")

        self.assertEqual(
            prod.DATABASES["default"]["OPTIONS"],
            {
                "sslmode": "verify-full",
                "sslrootcert": "/run/evalai/rds-ca.pem",
            },
        )
        self.assertNotIn("OPTIONS", self._reload_prod().DATABASES["default"])

    def test_proxy_count_follows_the_environment(self):
        for value, expected in (("3", 3), ("", 2)):
            with self.subTest(value=value):
                prod = self._reload_prod(TRUSTED_PROXY_COUNT=value)
                self.assertEqual(prod.REST_FRAMEWORK["NUM_PROXIES"], expected)


class TestStagingMatchesProduction(_ReloadsSettings):
    """What works on staging must be what production will run."""

    NAMES = (
        (
            "staging-evalai.cloudcv.org evalai-staging.cloudcv.org",
            "evalapi.cloudcv.org evalai.cloudcv.org",
        ),
        ("staging.eval.ai", "eval.ai"),
        ("STAGING_", "PRODUCTION_"),
        ("staging", "production"),
    )

    def test_files_differ_only_in_names(self):
        for path in (
            "docker-compose-{}.yml",
            "docker/prod/nodejs/nginx_{}.conf",
        ):
            with self.subTest(path=path):
                staging = (ROOT / path.format("staging")).read_text()
                for name, production_name in self.NAMES:
                    staging = staging.replace(name, production_name)
                self.assertEqual(
                    staging, (ROOT / path.format("production")).read_text()
                )

    def test_website_passes_the_background_task_mode_to_django(self):
        compose = yaml.safe_load(
            (ROOT / "deploy/website/compose.yml").read_text()
        )
        self.assertEqual(
            compose["services"]["django"]["environment"]["BACKGROUND_TASKS"],
            "${BACKGROUND_TASKS:?}",
        )

    def test_settings_differ_only_in_names(self):
        compose = yaml.safe_load(
            (ROOT / "deploy/website/compose.yml").read_text()
        )
        shared = {
            name: value
            for name, value in compose["x-app"]["environment"].items()
            if "$" not in value
        }

        def values(module):
            return {
                name: getattr(module, name)
                for name in dir(module)
                if name.isupper() and name[0] != "_"
            }

        prod = values(self._reload_prod(ENVIRONMENT="production", **shared))
        staging = values(self._reload_staging(ENVIRONMENT="staging", **shared))
        self.assertEqual(set(prod), set(staging))
        self.assertLessEqual(
            {name for name in prod if staging[name] != prod[name]},
            {
                "ALLOWED_HOSTS",
                "AWS_SES_MESSAGE_TAGS",
                "CORS_ORIGIN_WHITELIST",
                "ENVIRONMENT",
                # Staging has little traffic, so Sentry sees all of it.
                "SENTRY_TRACES_SAMPLE_RATE",
            },
        )


class TestProductionContainers(SimpleTestCase):
    def setUp(self):
        self.services = yaml.safe_load(
            (ROOT / "docker-compose-production.yml").read_text()
        )["services"]

    def test_only_the_web_server_is_reachable_from_outside(self):
        published = {
            name: service["ports"]
            for name, service in self.services.items()
            if "ports" in service
        }
        self.assertEqual(published, {"nodejs": ["8080:8080"]})

    def test_django_and_celery_verify_the_database(self):
        for name in ("django", "celery"):
            with self.subTest(service=name):
                service = self.services[name]
                self.assertEqual(
                    [mount["target"] for mount in service["volumes"]],
                    [service["environment"]["RDS_SSL_ROOT_CERT"]],
                )

    def test_nginx_holds_no_certificate(self):
        config = (
            ROOT / "docker/prod/nodejs/nginx_production.conf"
        ).read_text()
        self.assertNotIn("ssl", config)
        self.assertNotIn("443", config)
