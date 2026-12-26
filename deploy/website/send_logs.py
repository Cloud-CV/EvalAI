"""Send what the website's containers print to CloudWatch, once a minute.

start-server.sh runs this on the server, outside the containers:

    send_logs.py <log group> <server's ID>

The system journal keeps the lines, and this only remembers how far it got. So
a problem with CloudWatch delays the logs, and never touches the website.
"""

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

# Names in the journal: compose.yml gives each container its own, and
# start-server.sh writes as "server".
PREFIX = "evalai-website-"
SOURCES = ("server", "nodejs-1", "django-1", "celery-1", "memcached-1")

# What CloudWatch accepts in one request, with room to spare: 1 MiB, counting 26
# bytes more for each line, 10,000 lines, and 24 hours from first to last.
MOST_BYTES = 900_000
MOST_LINES = 5_000
LONGEST_LINE = 30_000
LONGEST_SPAN = 20 * 3600 * 1000

# One-time codes in links, and passwords or tokens in addresses and messages. A
# link can be encoded inside another one, so a slash can be %2F. Visitors choose
# much of a line, so no pattern may get slow on a long one.
ENCODED = re.compile(r"%(?:25)*([0-9A-F]{2})", re.IGNORECASE)
SLASH = r"(?:/|%2F)"
PART = r"(?:(?!%(?:2F|3F|23|26))[^/?#&\s\"'<>])+"
SECRETS = [
    (re.compile(pattern, re.IGNORECASE), replacement)
    for pattern, replacement in (
        (rf"(confirm-email{SLASH}){PART}", r"\1[hidden]"),
        (rf"(reset{SLASH}confirm{SLASH}){PART}{SLASH}{PART}", r"\1[hidden]"),
        (rf"(reset{SLASH}key{SLASH}){PART}", r"\1[hidden]"),
        (rf"(accept-invitation{SLASH}){PART}", r"\1[hidden]"),
        (rf"(?<![\w.:-])[\w.:-]+({SLASH}accept-invitation)", r"[hidden]\1"),
        (
            r"((?:[?&]|%(?:3F|26))[\w-]{0,40}"
            r"(?:token|password|secret|signature|credential|accesskeyid)"
            r"[\w-]{0,40}"
            r"(?:=|%3D))[^&#\s\"'<>]+",
            r"\1[hidden]",
        ),
        (r"\b((?:Bearer|Token)\s+)[\w.:~+/=%-]{16,}", r"\1[hidden]"),
    )
]


def encoded_once(match):
    """%63 and %2563 are both c. %252F is %2F."""
    letter = chr(int(match[1], 16))
    return letter if re.match(r"[A-Za-z0-9_.~-]", letter) else "%" + match[1]


def without_secrets(text):
    text = ENCODED.sub(encoded_once, text)
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    return text


def read_journal(cursor):
    """Every line after the cursor, as (cursor, milliseconds, text)."""
    command = ["journalctl", "--quiet", "--all", "--output=json"]
    command += ["--output-fields=MESSAGE,SYSLOG_IDENTIFIER"]
    command += [f"--identifier={PREFIX}{source}" for source in SOURCES]
    command += [f"--after-cursor={cursor}"] if cursor else ["--boot"]
    now = int(time.time() * 1000)
    with subprocess.Popen(command, stdout=subprocess.PIPE) as journal:
        for row in journal.stdout:
            entry = json.loads(row)
            text = entry.get("MESSAGE") or ""
            if isinstance(text, list):
                # The journal's way to write what is not valid text.
                text = bytes(text).decode("utf-8", "replace")
            source = entry["SYSLOG_IDENTIFIER"][len(PREFIX) :]
            # nerdctl leaves the line break on.
            text = without_secrets(text.rstrip("\r\n"))[:LONGEST_LINE]
            text = f"{source.partition('-')[0]} {text}"
            # CloudWatch refuses lines from the future. The server's clock can have
            # been wrong when this one was written.
            at = min(int(entry["__REALTIME_TIMESTAMP"]) // 1000, now)
            yield entry["__CURSOR"], at, text
    if journal.returncode:
        raise subprocess.CalledProcessError(journal.returncode, command)


def in_batches(lines):
    """Groups of lines that CloudWatch accepts, each with its last cursor."""
    batch, size, last, first, latest = [], 0, None, 0, 0
    for cursor, at, text in lines:
        more = len(text.encode()) + 26
        if batch and (
            len(batch) == MOST_LINES
            or size + more > MOST_BYTES
            # Not in order when the server's clock was corrected.
            or max(latest, at) - min(first, at) > LONGEST_SPAN
        ):
            yield last, batch
            batch, size = [], 0
        first, latest = (
            (min(first, at), max(latest, at)) if batch else (at, at)
        )
        batch.append({"timestamp": at, "message": text})
        size += more
        last = cursor
    if batch:
        yield last, batch


def aws(*arguments, **options):
    return subprocess.run(
        ["aws", "logs", *arguments],
        capture_output=True,
        text=True,
        timeout=90,
        **options,
    )


def send_new_lines(group, stream, place):
    """Send everything since the last time. Remember each part that arrived."""
    names = ("--log-group-name", group, "--log-stream-name", stream)
    cursor = place.read_text() if place.exists() else None
    for last, batch in in_batches(read_journal(cursor)):
        if cursor is None:
            made = aws("create-log-stream", *names)
            if made.returncode and "AlreadyExists" not in made.stderr:
                raise RuntimeError(made.stderr.strip())
        batch.sort(key=lambda line: line["timestamp"])
        sent = aws(
            "put-log-events",
            *names,
            "--log-events",
            "file:///dev/stdin",
            input=json.dumps(batch),
        )
        if sent.returncode:
            raise RuntimeError(sent.stderr.strip())
        # CloudWatch can take a batch and still refuse some of its lines.
        refused = json.loads(sent.stdout or "{}").get("rejectedLogEventsInfo")
        if refused and "tooNewLogEventStartIndex" in refused:
            raise RuntimeError("the server's clock is wrong")
        if refused:
            # Two weeks old, so trying again would not help.
            print(f"Logs too old for CloudWatch: {refused}", flush=True)
        cursor = last
        new = place.with_suffix(".new")
        new.write_text(cursor)
        new.replace(place)


def main(group, stream):
    place = Path(os.environ["STATE_DIRECTORY"]) / "cursor"
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    problem = None
    while True:
        # A server that goes away sends its last lines first.
        last_round = stopping.wait(60)
        try:
            send_new_lines(group, stream, place)
            problem = None
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            # Once, because this also goes to the console, which keeps little.
            if str(error) != problem:
                problem = str(error)
                print(f"Logs not sent, will try again: {problem}", flush=True)
        if last_round:
            return


if __name__ == "__main__":
    main(*sys.argv[1:])
