"""Defence in depth for worker diagnostics, including pre-upgrade logs."""

import logging
import os
import re
import sys
import traceback
from urllib.parse import quote, quote_plus

REDACTED = "[REDACTED]"
MAX_LOG_BYTES = 1024 * 1024
_TRUNCATED = b"\n[log truncated]\n"

# An environment dump may be one event per line, a Python dict, JSON, or
# embedded in a traceback. Do not depend on the old value still being in use.
_ASSIGNMENT = re.compile(
    r"""(?<!\w)[A-Z_][A-Z0-9_]*\s*=(?!=)|["'][A-Z_][A-Z0-9_]*["']\s*:"""
    r"|^\s*(?:export\s+)?[a-zA-Z_]\w*=(?!=)|\benviron\(\{"
)
_SENSITIVE = re.compile(
    r"secret|password|passwd|access[_-]?key|api[_-]?key|private[_-]?key|"
    r"(?:auth|session|security|api|access)[_-]?token|token\s*[:=]|credentials?|"
    r"bearer\s|authorization|x-amz-|webhook|sentry_(?:url|dsn)|"
    r"(?:sqs|https?|postgres(?:ql)?)://[^/\s]+@",
    re.IGNORECASE,
)
_CREDENTIAL = re.compile(
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40}(?![A-Za-z0-9+/])"
)


def _limit_lines(text, limit):
    """Keep complete lines only. A partial line could split a credential."""
    data = text[: limit + 1].encode("utf-8", errors="replace")
    if len(data) <= limit:
        return text
    if limit < len(_TRUNCATED):
        return ""
    prefix = data[: limit - len(_TRUNCATED)].rpartition(b"\n")[0]
    return (prefix + _TRUNCATED).decode("utf-8")


class WorkerLogRedactor:
    """Mask known values and suppress lines resembling credential dumps."""

    def __init__(self, extra_values=()):
        # A setting can be printed without its name, or embedded in a URL.
        # Future configuration must be covered without updating a name list.
        forms = {
            form
            for value in [*os.environ.values(), *extra_values]
            if isinstance(value, str) and value.strip()
            for form in (
                value,
                quote(value, safe="", errors="replace"),
                quote_plus(value, errors="replace"),
                # The container runtime may deliver each line separately.
                *value.splitlines(),
            )
            if form.strip()
        }
        # Short strings need token boundaries. Ubiquitous single-digit
        # flags match on their own line or in a dump, not in submission IDs.
        self._values = sorted(
            (s for s in forms if len(s) >= 4), key=len, reverse=True
        )
        self._flags = {s for s in forms if len(s) == 1 and s.isdecimal()}
        short = "|".join(
            re.escape(s)
            for s in sorted(forms, key=len, reverse=True)
            if len(s) < 4 and s not in self._flags
        )
        self._short = (
            re.compile(r"(?<![\w.])(?:" + short + r")(?![\w.])")
            if short
            else None
        )

    def __call__(self, text):
        if not text:
            return text
        # A literal value may contain line breaks, notably a private key.
        for value in self._values:
            text = text.replace(value, REDACTED)
        if self._short:
            text = self._short.sub(REDACTED, text)
        return "".join(
            REDACTED + ("\n" if line.endswith("\n") else "")
            if line.strip() in self._flags
            or _ASSIGNMENT.search(line)
            or _SENSITIVE.search(line)
            or _CREDENTIAL.search(line)
            # Avoid rescanning a long token for every possible JWT prefix.
            or ("eyJ" in line and line.count(".") >= 2)
            else line
            for line in text.splitlines(keepends=True)
        )

    def diagnostic(self, text, limit=MAX_LOG_BYTES):
        """Bound work on long tracebacks and account for expanding masks."""
        return _limit_lines(self(_limit_lines(text, limit)), limit)


def configure_worker_logging():
    """Protect all loggers in a worker process, including library exceptions.

    Called only by worker entry points. Importing worker modules from Django
    must never change the API server's logging configuration.
    """
    redact = WorkerLogRedactor()
    factory = logging.getLogRecordFactory()

    def filtered_record(*args, **kwargs):
        record = factory(*args, **kwargs)
        record.msg = redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = redact(
                logging.Formatter().formatException(record.exc_info)
            )
            record.exc_info = None
        record.stack_info = redact(record.stack_info)
        return record

    def filtered_exception(*exc_info):
        sys.stderr.write(
            redact("".join(traceback.format_exception(*exc_info)))
        )

    logging.setLogRecordFactory(filtered_record)
    sys.excepthook = filtered_exception


if __name__ == "__main__":
    # Bootstrap tools write directly to the shell's file descriptors.
    redact_line = WorkerLogRedactor()
    for line in sys.stdin.buffer:
        sys.stdout.write(redact_line(line.decode("utf-8", errors="replace")))
