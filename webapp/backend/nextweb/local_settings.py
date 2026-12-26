"""Isolated development settings. Never import from production."""

import os
from copy import deepcopy
from pathlib import Path

from settings import common
from settings.common import *  # noqa: F403

from .upgrade import adapt

DEBUG = False
SECRET_KEY = os.environ["SECRET_KEY"]
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "django", "testserver"]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": "db",
        "USER": os.environ["POSTGRES_USER"],
        "PASSWORD": Path(os.environ["POSTGRES_PASSWORD_FILE"])
        .read_text()
        .strip()
        if os.getenv("POSTGRES_PASSWORD_FILE")
        else os.environ["POSTGRES_PASSWORD"],
        "NAME": "evalai_migration",
        "PORT": 5432,
    }
}
EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
EMAIL_FILE_PATH = "/var/lib/nextweb/mail"
CORS_ORIGIN_ALLOW_ALL = False
SESSION_COOKIE_NAME = "evalai_local_admin"
CSRF_COOKIE_NAME = "evalai_local_csrf"
SESSION_COOKIE_SAMESITE = "Strict"
CSRF_COOKIE_SAMESITE = "Strict"
LOGGING = deepcopy(common.LOGGING)
LOGGING["handlers"]["logfile"]["filename"] = "/var/lib/nextweb/django.log"
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "throttling": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}
# A local browser suite shares one IP. Keep auth-specific limits in place.
REST_FRAMEWORK = deepcopy(common.REST_FRAMEWORK)
REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"].update(
    anon="1800/min", user="1200/min"
)
SLACK_WEB_HOOK_URL = ""
APPROVAL_WEBHOOK_URL = ""
# Route the existing jobs.sender queue to ElasticMQ and skip real cloud scaling.
TEST = True
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
NEXTWEB_LOCAL_EVALUATOR = True
NEXTWEB_STAFF_ORIGIN = os.environ.get(
    "NEXTWEB_STAFF_ORIGIN", "http://127.0.0.1:8011"
)
NEXTWEB_ORIGIN = os.environ.get("NEXTWEB_ORIGIN", "http://127.0.0.1:5173")
ACCOUNT_ADAPTER = "nextweb.local_mail.LocalAccountAdapter"
CORS_ALLOW_ALL_ORIGINS = False
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
    },
}
adapt(globals())
