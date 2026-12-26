"""Run EvalAI's original API regression tests in a separate test container only."""

import os
from pathlib import Path

from nextweb import local_settings as modern
from nextweb.local_settings import *  # noqa: F403

from settings import common as original

if os.environ.get("NEXTWEB_CONTRACTS") != "1":
    raise RuntimeError("Expected a disposable API test container.")

# Use the original URL table to check the upstream Django contracts independently
# of the restricted browser routes, where some writes have intentionally changed.
NEXTWEB_LOCAL_EVALUATOR = False
REST_FRAMEWORK = {
    **modern.REST_FRAMEWORK,
    "DEFAULT_SCHEMA_CLASS": original.REST_FRAMEWORK["DEFAULT_SCHEMA_CLASS"],
}
SPECTACULAR_SETTINGS = original.DRF_SPECTACULAR_SETTINGS
ROOT_URLCONF = "evalai.urls"
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
    "throttling": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
MEDIAFILES_LOCATION = "media"
# Contract tests use the original app registry. The new browser app and its
# immediate credential revocation signal are exercised in nextweb.tests.
INSTALLED_APPS = [
    a for a in modern.INSTALLED_APPS if not a.startswith("nextweb.")
]
# The browser app is left out above, but its account emails are still in use.
TEMPLATES = [
    {
        **modern.TEMPLATES[0],
        "DIRS": [Path(modern.__file__).parent / "templates"],
    }
]
SLACK_WEB_HOOK_URL = "https://slack.example.invalid/webhook"
APPROVAL_WEBHOOK_URL = "https://approvals.example.invalid/webhook"
EVALAI_API_SERVER = original.EVALAI_API_SERVER
# Keep the original registry's test schema distinct from the browser app's schema.
DATABASES = {
    "default": {
        **modern.DATABASES["default"],
        "TEST": {
            "NAME": os.environ.get(
                "CONTRACTS_DATABASE", "test_original_contracts"
            )
        },
    }
}
