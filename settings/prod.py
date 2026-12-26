import os
import re
from urllib.parse import unquote

import sentry_sdk
from django.core.exceptions import ImproperlyConfigured
from sentry_sdk.integrations.django import DjangoIntegration

from .common import *  # noqa: F403  # pylint: disable=wildcard-import,unused-wildcard-import

_INSECURE_SECRET_KEYS = {"", "random_secret_key", "some-secret-key"}
if (
    not SECRET_KEY  # noqa: F405
    or str(SECRET_KEY).strip() in _INSECURE_SECRET_KEYS  # noqa: F405
):
    raise ImproperlyConfigured(
        "SECRET_KEY must be set to a unique value in production."
    )


def _sentry_before_send(event, hint):
    """Drop noise before it becomes a Sentry issue.

    1. OSError write/broken-pipe errors - harmless client disconnects.
    2. Log records emitted by challenge evaluation scripts. The submission
       worker imports and runs host-uploaded scripts in-process under the
       ``challenge_data.challenge_<id>`` logger namespace, so any
       ``logger.error(...)`` a challenge host leaves in their code would
       otherwise surface as a high-priority EvalAI issue we cannot fix.
       Genuine evaluate() failures still reach Sentry via the worker's own
       ``logger.exception(...)`` wrappers and the ``evaluation_module_error``
       field on the Challenge.
    """
    if str(event.get("logger", "")).startswith("challenge_data"):
        return None

    exc_info = hint.get("exc_info")
    if exc_info:
        exc_type, exc_value = exc_info[0], exc_info[1]
        if exc_type is OSError:
            message = str(exc_value).lower()
            if "write error" in message or "broken pipe" in message:
                return None
    return _without_url_secrets(event)


def _sentry_before_send_transaction(event, hint):
    return _without_url_secrets(event)


# The parts of a URL that hold a secret: the key in an email verification
# link, and the user ID and token in a password reset link. Sentry's own
# scrubbing filters fields by name, not parts of a URL. A URL can also appear
# encoded inside another one, so a slash can be %2F (or %252F).
_URL_SLASH = r"(?:/|%(?:25)?2F)"
_URL_PART = r"(?:(?!%(?:25)?(?:2F|3F|23|26))[^/?#&\s\"'<>])+"


def _route(path):
    """A route's path as a pattern that also matches each character
    percent-encoded (%61 for "a"): Django decodes them before routing, but
    a URL in a breadcrumb or message keeps them."""
    return "".join(
        _URL_SLASH
        if c == "/"
        else "(?:%s|%%(?:25)?%02x)" % (re.escape(c), ord(c))
        for c in path
    )


# The app's verification link (account-confirm-email/<key>) and allauth's
# (accounts/confirm-email/<key>).
_VERIFICATION_URL = re.compile(
    "(" + _route("confirm-email/") + ")(" + _URL_PART + ")", re.IGNORECASE
)
# The app's reset link (password/reset/confirm/<uid>/<token>).
_RESET_URL = re.compile(
    "(" + _route("password/reset/confirm/") + ")"
    "(" + _URL_PART + ")(" + _URL_SLASH + ")(" + _URL_PART + ")",
    re.IGNORECASE,
)
# allauth's reset link (password/reset/key/<uid>-<token>).
_RESET_KEY_URL = re.compile(
    "(" + _route("password/reset/key/") + ")(" + _URL_PART + ")", re.IGNORECASE
)
# Sentry may include a complete URL, a standalone query string or a copy of
# the same temporary download grant in an exception's local variables.
_DOWNLOAD_GRANT = re.compile(
    r"(?:^|[?&]|%(?:25)?(?:3F|26))"
    r"(?:Signature|AWSAccessKeyId|X-Amz-(?:Signature|Credential|Security-Token))"
    r"(?:=|%(?:25)?3D)([^&#\s\"'<>]+)",
    re.IGNORECASE,
)
# Keys and tokens are longer; a shorter match, such as the "dist" of a
# relative template URL, is not filtered wherever else it appears.
_MIN_SECRET_LENGTH = 8


def _without_url_secrets(event):
    """Filter the secrets of verification and reset URLs out of a Sentry
    event. They are filtered in the URLs themselves, such as the request's
    URL and Django's "Not Found" log lines, and wherever the same key or
    token appears on its own, such as a stack frame's local variables:
    allauth looks the key up as `key`, and again as `key.lower()`."""
    found = set()

    def collect(text):
        found.update(m.group(1) for m in _DOWNLOAD_GRANT.finditer(text))
        found.update(m.group(2) for m in _VERIFICATION_URL.finditer(text))
        found.update(m.group(4) for m in _RESET_URL.finditer(text))
        for m in _RESET_KEY_URL.finditer(text):
            # allauth's view gets the token on its own, as `key`.
            found.update((m.group(2), m.group(2).partition("-")[2]))
        return text

    _map_strings(event, collect)
    secrets = set()
    for secret in found:
        for form in (secret, unquote(secret), unquote(unquote(secret))):
            secrets.update((form, form.lower()))
    secrets = sorted(
        (s for s in secrets if len(s) >= _MIN_SECRET_LENGTH),
        key=len,
        reverse=True,
    )

    def filter_secrets(text):
        text = _VERIFICATION_URL.sub(r"\1[Filtered]", text)
        text = _RESET_URL.sub(r"\1[Filtered]\3[Filtered]", text)
        text = _RESET_KEY_URL.sub(r"\1[Filtered]", text)
        for secret in secrets:
            text = text.replace(secret, "[Filtered]")
        return text

    return _map_strings(event, filter_secrets)


def _map_strings(value, function, depth=0):
    """Replace every string in a Sentry event with function(string)."""
    if isinstance(value, str):
        return function(value)
    if depth < 20:
        if isinstance(value, dict):
            for key in value:
                value[key] = _map_strings(value[key], function, depth + 1)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                value[index] = _map_strings(item, function, depth + 1)
    return value


DEBUG = False

ALLOWED_HOSTS = ["eval.ai"]

# Database
# https://docs.djangoproject.com/en/1.10.2/ref/settings/#databases

CORS_ORIGIN_ALLOW_ALL = False

CORS_ORIGIN_WHITELIST = (
    "https://evalai.s3.amazonaws.com",
    "https://eval.ai",
    "http://beta.eval.ai:9999",
)

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql_psycopg2",
        "NAME": os.environ.get("RDS_DB_NAME"),
        "USER": os.environ.get("RDS_USERNAME"),
        "PASSWORD": os.environ.get("RDS_PASSWORD"),
        "HOST": os.environ.get("RDS_HOSTNAME"),
        "PORT": os.environ.get("RDS_PORT"),
    }
}

# With the RDS certificate bundle, only a server that proves it is the
# database gets the password. Without it, libpq encrypts the connection when
# the server offers to, but does not check who it is talking to.
_rds_root_cert = os.environ.get("RDS_SSL_ROOT_CERT", "").strip()
if _rds_root_cert:
    DATABASES["default"]["OPTIONS"] = {
        "sslmode": "verify-full",
        "sslrootcert": _rds_root_cert,
    }

INSTALLED_APPS += ("storages",)  # noqa

AWS_STORAGE_BUCKET_NAME = os.environ.get("AWS_STORAGE_BUCKET_NAME")
# Production servers have no permanent AWS keys. None makes boto3 look for
# credentials itself, and it finds the temporary ones of the server's IAM role.
# An empty value in an env file must count as unset, or it is sent as a key.
AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID") or None
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY") or None
if not (AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY):
    # common.py puts the keys in this URL. kombu also uses boto3's own lookup
    # when the URL has none.
    CELERY_BROKER_URL = "sqs://"
AWS_SES_REGION_NAME = os.environ.get("AWS_SES_REGION_NAME")
AWS_SES_REGION_ENDPOINT = os.environ.get("AWS_SES_REGION_ENDPOINT")
AWS_SES_CONFIGURATION_SET = os.environ.get("AWS_SES_CONFIGURATION_SET")
AWS_SES_MESSAGE_TAGS = {"environment": "production"}

# Amazon S3 Configurations
# django-storages builds every media and static URL from this, so setting it
# to a CloudFront domain moves all asset traffic onto the CDN without
# touching the stored file paths. Leaving it unset keeps the bucket as the
# origin, which makes rolling the CDN back a config change rather than a
# deploy.
# An empty value counts as unset: clearing the variable in an env file is
# written `AWS_S3_CUSTOM_DOMAIN=`, which is an empty string rather than an
# absent key, and that is exactly how the CDN gets rolled back. Taking it
# literally would build "https:///static/" and break every asset.
AWS_S3_CUSTOM_DOMAIN = (
    os.environ.get("AWS_S3_CUSTOM_DOMAIN", "").strip()
    or "%s.s3.amazonaws.com" % AWS_STORAGE_BUCKET_NAME
)

# Temporary credentials need the current signing method, which is tied to a
# region. django-storages would otherwise sign download links the old way.
AWS_S3_REGION_NAME = AWS_REGION  # noqa: F405
AWS_S3_SIGNATURE_VERSION = "s3v4"

# static files configuration on S3
STATICFILES_LOCATION = "static"
STATICFILES_STORAGE = "settings.custom_storages.StaticStorage"
STATIC_URL = "https://%s/%s/" % (AWS_S3_CUSTOM_DOMAIN, STATICFILES_LOCATION)

# Media files configuration on S3
# Derived from the same domain as STATIC_URL so the two cannot drift apart
# and serve half the assets from the CDN and half straight from S3.
MEDIAFILES_LOCATION = "media"
MEDIA_URL = "https://%s/%s/" % (AWS_S3_CUSTOM_DOMAIN, MEDIAFILES_LOCATION)
DEFAULT_FILE_STORAGE = "settings.custom_storages.MediaStorage"
SUBMISSION_FILE_STORAGE = "settings.custom_storages.SubmissionStorage"

# Setup Email Backend related settings
EMAIL_BACKEND = "django_ses.SESBackend"
EMAIL_HOST = os.environ.get("EMAIL_HOST")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD")
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER")
EMAIL_PORT = os.environ.get("EMAIL_PORT")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS")

# Hide API Docs on production environment
REST_FRAMEWORK_DOCS = {"HIDE_DOCS": True}

# The memcached service that docker-compose-production.yml and
# docker-compose-staging.yml run beside django and celery. The deployed env
# files set MEMCACHED_LOCATION to "None", which python-memcached took as a
# host it could not reach, failing silently: the cache held nothing, so the
# rate limits and alerts built on it never took effect.
DEFAULT_MEMCACHED_LOCATION = "memcached:11211"
_memcached_location = os.environ.get("MEMCACHED_LOCATION", "").strip()
if _memcached_location in ("", "None"):
    _memcached_location = DEFAULT_MEMCACHED_LOCATION
CACHES["default"]["LOCATION"] = _memcached_location  # noqa: F405

# Requests reach Django through the load balancer and then nginx, and each
# appends to X-Forwarded-For. Use the address the load balancer saw, so a
# client cannot choose its own identity for the per-IP rate limits by
# sending an X-Forwarded-For header of its own.
# Behind CloudFront there are three. The number must match every path a client
# can take: too low and visitors share CloudFront's address, too high and a
# client that reaches the load balancer directly can choose its own again.
REST_FRAMEWORK = {
    **REST_FRAMEWORK,  # noqa: F405
    "NUM_PROXIES": int(os.environ.get("TRUSTED_PROXY_COUNT") or 2),
}


def _sentry_release():
    """Return the commit being run, so each Sentry event names its deploy.

    SENTRY_RELEASE wins if set. Otherwise use the commit every image is
    built with (EVALAI_GIT_REVISION, see the Dockerfiles), which the SDK
    does not read by itself.
    """
    for name in ("SENTRY_RELEASE", "EVALAI_GIT_REVISION"):
        value = os.environ.get(name, "").strip()
        if value and value != "unknown":
            return value
    return None


# Trace a tenth of requests and Celery tasks everywhere but staging, which
# has little traffic and is where a change is checked first. Production
# traced every request, sending Sentry one near-identical trace per request;
# a tenth still shows the slow endpoints and their N+1 queries.
SENTRY_TRACES_SAMPLE_RATE = (
    1.0 if os.environ.get("ENVIRONMENT") == "staging" else 0.1
)

# Initialize Sentry SDK
sentry_sdk.init(
    dsn=os.environ.get("SENTRY_URL"),
    integrations=[DjangoIntegration()],
    before_send=_sentry_before_send,
    before_send_transaction=_sentry_before_send_transaction,
    traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
    # Relative to traces_sample_rate: profile every traced request.
    profiles_sample_rate=1.0,
    send_default_pii=True,
    environment=os.environ.get("ENVIRONMENT"),
    release=_sentry_release(),
)

# https://docs.djangoproject.com/en/1.10/ref/settings/#secure-proxy-ssl-header
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

LOGGING["root"] = {  # noqa
    "level": "INFO",
    "handlers": ["console", "logfile"],
}
# deploy/website sets this, because it keeps what the containers print. Without it,
# the console handler is silent while DEBUG is off. Scoring workers print their own.
if os.environ.get("PRINT_MESSAGES") == "true":
    LOGGING["handlers"]["console"]["filters"] = []  # noqa

CELERY_WORKER_MAX_TASKS_PER_CHILD = 200
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_SOFT_TIME_LIMIT = 50 * 60  # 50 minutes
CELERY_TASK_TIME_LIMIT = 60 * 60  # 60 minutes
