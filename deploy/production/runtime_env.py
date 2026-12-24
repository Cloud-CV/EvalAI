"""Turn the production secrets into the env files that compose.yml reads.

Reads the SecretString of db-web, django-signing and app from standard input,
separated by NUL bytes. Messages never include a value.
"""

import json
import os
import sys

DATABASE = {
    "host": "RDS_HOSTNAME",
    "port": "RDS_PORT",
    "dbname": "RDS_DB_NAME",
    "username": "RDS_USERNAME",
    "password": "RDS_PASSWORD",
}
# Django alone gets the recovery token: see check_worker_recovery.py.
RECOVERY = "WORKER_RECOVERY_AUTH_TOKEN"
REQUIRED = {"LAMBDA_AUTH_TOKEN", RECOVERY}
OPTIONAL = {
    "APPROVAL_WEBHOOK_URL",
    "SENDGRID_API_KEY",
    "SENTRY_URL",
    "SLACK_WEB_HOOK_URL",
}


class Unusable(Exception):
    """A problem that can be described without showing a value."""


def build(raw):
    """Return the lines of app.env and django.env."""
    parts = raw.decode("utf-8").split("\0")
    if len(parts) != 3:
        raise Unusable("expected three secrets")
    database, signing, app = (part.strip() for part in parts)
    database, app = json.loads(database), json.loads(app)
    if set(database) != set(DATABASE):
        raise Unusable("db-web has missing or unexpected fields")
    if not REQUIRED <= set(app) or set(app) - REQUIRED - OPTIONAL:
        raise Unusable("app has missing or unexpected fields")
    if None in [*database.values(), *app.values()]:
        raise Unusable("a field is null")
    if len(signing) < 50:
        raise Unusable("django-signing is too short")
    values = {name: database[field] for field, name in DATABASE.items()}
    values["SECRET_KEY"] = signing
    values.update(app)
    token = str(values.pop(RECOVERY))
    shared = str(app["LAMBDA_AUTH_TOKEN"]).strip()
    # Django refuses to start with these: see check_worker_recovery.py.
    if (
        not token.isascii()
        or any(char.isspace() for char in token)
        or not shared
        or token == shared
    ):
        raise Unusable("%s has spaces or is not separate" % RECOVERY)
    return lines(values), lines({RECOVERY: token})


def lines(values):
    result = []
    for name, value in sorted(values.items()):
        value = str(value)
        # Single quotes keep $ and # literal. A quote or backslash inside
        # them could end the value early.
        if not value or set(value) & set("'\\") or not value.isprintable():
            raise Unusable("%s is empty or cannot be quoted" % name)
        result.append("%s='%s'\n" % (name, value))
    return "".join(result)


def main(folder):
    try:
        contents = build(sys.stdin.buffer.read())
    except Unusable as error:
        sys.exit("Unusable production secrets: %s" % error)
    except (ValueError, TypeError, AttributeError) as error:
        # Python's own message can quote the document it failed on.
        sys.exit("Unusable production secrets: %s" % type(error).__name__)
    for name, content in zip(("app.env", "django.env"), contents):
        path = os.path.join(folder, name)
        with open(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as target:
            target.write(content)


if __name__ == "__main__":
    main(sys.argv[1])
