"""Settings for the private staging login service and migration planner."""

from django.core.exceptions import ImproperlyConfigured

from settings.common import *  # noqa: F403  # pylint: disable=wildcard-import,unused-wildcard-import

from .runtime import IsolationError, read_service

try:
    _db, SECRET_KEY, _jwt_key = read_service()
except IsolationError as error:
    raise ImproperlyConfigured(str(error)) from None

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql_psycopg2",
        "NAME": _db["dbname"],
        "USER": _db["username"],
        "PASSWORD": _db["password"],
        "HOST": _db["host"],
        "PORT": _db["port"],
        "OPTIONS": {
            "sslmode": "verify-full",
            "sslrootcert": "/run/evalai/rds-ca.pem",
        },
    }
}
SIMPLE_JWT = {**SIMPLE_JWT, "SIGNING_KEY": _jwt_key}  # noqa: F405
del _db, _jwt_key

DEBUG = False
ENABLE_WORKER_RESTART_SIGNALS = False
# Keep admin migration dependencies without importing the admin modules
# that build worker launch settings from the current database credentials.
INSTALLED_APPS = [
    "django.contrib.admin.apps.SimpleAdminConfig"
    if app == "django.contrib.admin"
    else app
    for app in INSTALLED_APPS  # noqa: F405
]
ROOT_URLCONF = "private_staging.urls"
ALLOWED_HOSTS = ["staging.evalai.test"]
PRIVATE_AUTHORITY = ALLOWED_HOSTS[0] + ":8443"
EVALAI_API_SERVER = "https://" + PRIVATE_AUTHORITY
DJANGO_SERVER = HOSTNAME = ALLOWED_HOSTS[0]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
CORS_ORIGIN_WHITELIST = ()
CORS_ORIGIN_ALLOW_ALL = False
DATA_UPLOAD_MAX_MEMORY_SIZE = 4096
DATA_UPLOAD_MAX_NUMBER_FIELDS = 5

# Authenticate only the private session. Never accept API credentials here.
REST_FRAMEWORK = {**REST_FRAMEWORK, "DEFAULT_AUTHENTICATION_CLASSES": ()}  # noqa: F405
SESSION_COOKIE_NAME = "__Host-evalai-staging"
SESSION_COOKIE_SECURE = SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_PATH = CSRF_COOKIE_PATH = "/"
SESSION_COOKIE_DOMAIN = CSRF_COOKIE_DOMAIN = None
SESSION_COOKIE_SAMESITE = CSRF_COOKIE_SAMESITE = "Strict"
CSRF_COOKIE_NAME = SESSION_COOKIE_NAME + "-csrf"
CSRF_COOKIE_SECURE = CSRF_COOKIE_HTTPONLY = True
CSRF_TRUSTED_ORIGINS = []
SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_COOKIE_AGE = 900
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.memcached.MemcachedCache",
        "LOCATION": "memcached:11211",
        "KEY_PREFIX": "evalai-staging-private-v1",
    }
}

# No external delivery, workers, or storage clients on this service.
EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
DEFAULT_FROM_EMAIL = "staging@eval.ai"
AWS_ACCOUNT_ID = AWS_ACCESS_KEY_ID = AWS_SECRET_ACCESS_KEY = None
SLACK_WEB_HOOK_URL = APPROVAL_WEBHOOK_URL = ""
CELERY_BROKER_URL = "memory://"
CELERY_BROKER_TRANSPORT_OPTIONS = {}
CELERY_BEAT_SCHEDULE = {}
DEFAULT_FILE_STORAGE = "private_staging.storage.MediaStorage"
SUBMISSION_FILE_STORAGE = "private_staging.storage.SubmissionStorage"
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"level": "WARNING", "handlers": ["console"]},
}
