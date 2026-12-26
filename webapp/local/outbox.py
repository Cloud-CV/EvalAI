"""Read one development message from a Docker terminal. No public inbox route."""

import email
import os
import re
import sys
from email.policy import default
from pathlib import Path


def link_for(recipient, prefix):
    if os.environ.get("DJANGO_SETTINGS_MODULE") != "nextweb.local_settings":
        raise SystemExit("Only available in the isolated local app.")
    if not re.fullmatch(r"[a-zA-Z0-9._+-]+@example\.test", recipient):
        raise SystemExit("Use an address ending in @example.test")
    origin = os.environ.get("NEXTWEB_ORIGIN", "http://127.0.0.1:5173")
    if not re.fullmatch(r"http://127\.0\.0\.1:\d{4,5}", origin):
        raise SystemExit("Expected a local app origin")
    directory = Path("/var/lib/nextweb/mail")
    for file in sorted(
        directory.glob("*.log"),
        key=lambda item: item.stat().st_mtime_ns,
        reverse=True,
    ):
        message = email.message_from_bytes(file.read_bytes(), policy=default)
        if str(message["To"]).lower() != recipient.lower():
            continue
        body = message.get_body(preferencelist=("plain",))
        if body:
            for url in re.findall(
                re.escape(origin) + r"/[^\s<>]+", body.get_content()
            ):
                if url.removeprefix(origin).startswith(prefix):
                    return url
    raise SystemExit("No matching confirmation, recovery or invitation email.")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit("Usage: npm run local:mail -- name@example.test")
    print(link_for(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else "/"))
