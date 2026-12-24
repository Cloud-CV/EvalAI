from .prod import *  # noqa: F403  # pylint: disable=wildcard-import,unused-wildcard-import

# Sentry (including before_send write-error filter) is configured in prod.
# Environment is set via ENVIRONMENT (e.g. docker_staging.env: ENVIRONMENT=staging).
# uWSGI broken-pipe options are in docker/prod/django/uwsgi.ini (shared
# with prod).

ALLOWED_HOSTS = ["staging.eval.ai"]

CORS_ORIGIN_ALLOW_ALL = False

CORS_ORIGIN_WHITELIST = (
    "https://evalai.s3.amazonaws.com",
    "https://staging-evalai.s3.amazonaws.com",
    "https://staging.eval.ai",
)

AWS_SES_MESSAGE_TAGS = {"environment": "staging"}
