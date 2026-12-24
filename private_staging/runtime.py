"""Process-specific startup inputs for the private EC2 staging deployment."""

import json
import os
import re
import secrets
import stat
from pathlib import Path

RUNTIME = Path("/run/evalai/runtime")
PROCESSES = {
    "web": ("db-web", "django-signing", "jwt-signing"),
    "migrate": ("db-migrate",),
}
REGION = "us-east-1"
# Other AWS_* variables (including session, profile, endpoint and container
# provider overrides) must never reach the private web or migration process.
PUBLIC_AWS = {
    "AWS_DEFAULT_REGION",
    "AWS_EC2_METADATA_DISABLED",
}
FORBIDDEN = {
    "SECRET_KEY",
    "JWT_SIGNING_KEY",
    "DJANGO_SECRET_KEY",
    "AUTH_TOKEN",
    "LAMBDA_AUTH_TOKEN",
    "WORKER_RECOVERY_AUTH_TOKEN",
    "SENDGRID_API_KEY",
    "SENTRY_URL",
    "SENTRY_DSN",
    "STAGING_WORKER_RECOVERY_AUTH_TOKEN",
    "SLACK_WEB_HOOK_URL",
    "APPROVAL_WEBHOOK_URL",
    "EMAIL_HOST_PASSWORD",
    "EMAIL_HOST_USER",
    "DATABASE_URL",
    "BROKER_URL",
    "BOTO_CONFIG",
}


class IsolationError(Exception):
    """Only fixed, value-free diagnostic messages may leave this boundary."""


def validate_environment(env):
    process = env.get("EVALAI_PROCESS")
    if (
        env.get("ENVIRONMENT") != "staging"
        or env.get("DJANGO_SETTINGS_MODULE") != "private_staging.settings"
        or process not in PROCESSES
        or env.get("AWS_EC2_METADATA_DISABLED") != "true"
        or env.get("AWS_DEFAULT_REGION") != REGION
    ):
        raise IsolationError("Missing or inconsistent deployment identity.")
    for key in env:
        if (
            key in FORBIDDEN
            or key.startswith(("RDS_", "CELERY_", "EKS_AWS_", "SMTP_"))
            or (key.startswith("AWS_") and key not in PUBLIC_AWS)
        ):
            raise IsolationError("Legacy credential source is forbidden.")
    return process


def _private_value(path):
    # O_NONBLOCK prevents a substituted FIFO from hanging startup.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) not in (0o400, 0o440)
            or not 0 < info.st_size <= 65536
        ):
            raise IsolationError("Invalid runtime file.")
        return source.read(65537).decode("utf-8")


def validate_values(process, host, values):
    """Reject cross-environment, master and extraneous application credentials."""
    if process not in PROCESSES or set(values) != set(PROCESSES[process]):
        raise IsolationError("Incorrect secret set for this process.")
    try:
        db = json.loads(values["db-" + process])
    except (TypeError, ValueError, RecursionError):
        raise IsolationError("Invalid database record.") from None
    if (
        not isinstance(db, dict)
        or set(db) != {"host", "port", "dbname", "username", "password"}
        or not isinstance(host, str)
        or not re.fullmatch(
            r"[a-z][a-z0-9-]*\.[a-z0-9]+\.us-east-1\.rds\.amazonaws\.com", host
        )
        or db["host"] != host
        or db["username"] != f"evalai_staging_{process}"
        or db["port"] != 5432
        or not isinstance(db["dbname"], str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,63}", db["dbname"])
        or not isinstance(db["password"], str)
        or len(db["password"]) < 16
    ):
        raise IsolationError("Wrong database, login or credential format.")
    if process == "web":
        signing = (values["django-signing"], values["jwt-signing"])
        if (
            any(
                not isinstance(key, str)
                or not re.fullmatch(r"[!-~]{50,256}", key)
                for key in signing
            )
            or len(set(signing + (db["password"],))) != 3
        ):
            raise IsolationError("Independent web signing keys required.")
    else:
        # Django needs a local key to boot. Migrations cannot sign web tokens.
        signing = (secrets.token_urlsafe(48), secrets.token_urlsafe(48))
    return (db, *signing)


def read_service():
    """Read once during startup. A controlled replacement loads a new version."""
    try:
        process = validate_environment(os.environ)
        if RUNTIME.is_symlink() or RUNTIME.stat().st_mode & 0o027:
            raise IsolationError("Unsafe runtime directory.")
        names = PROCESSES[process]
        if {p.name for p in RUNTIME.iterdir()} != {*names, "identity"}:
            raise IsolationError("Missing or unexpected runtime file.")
        if _private_value(RUNTIME / "identity") != f"staging/{process}":
            raise IsolationError("Incorrect runtime mount.")
        values = {name: _private_value(RUNTIME / name) for name in names}
        return validate_values(
            process, os.environ.get("EVALAI_DB_HOST"), values
        )
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise IsolationError("Cannot read private runtime files.") from None
