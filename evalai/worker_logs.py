"""Defence in depth for worker diagnostics, including pre-upgrade logs."""

import os
import re
from urllib.parse import quote, quote_plus

REDACTED = "[REDACTED]"

# An environment dump may be one event per line, a Python dict, JSON, or
# embedded in a traceback. Do not depend on the old value still being in use.
_ASSIGNMENT = re.compile(
    r"""(?<!\w)[A-Z_][A-Z0-9_]*\s*=(?!=)|["'][A-Z_][A-Z0-9_]*["']\s*:"""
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
    r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40}(?![A-Za-z0-9+/])|"
    r"eyJ[\w-]+\.[\w-]+\.[\w-]+"
)


class WorkerLogRedactor:
    """Mask known values and suppress lines resembling credential dumps."""

    def __init__(self, extra_values=()):
        values = [
            value
            for name, value in os.environ.items()
            if _SENSITIVE.search(name) or name.endswith(("_TOKEN", "_KEY"))
        ]
        forms = {
            form
            for value in [*values, *extra_values]
            if isinstance(value, str) and len(value) >= 4
            for form in (value, quote(value, safe=""), quote_plus(value))
        }
        # A short value might also be a prefix of another credential.
        self._values = sorted(forms, key=len, reverse=True)

    def __call__(self, text):
        if not text:
            return text
        # A literal value may contain line breaks, notably a private key.
        for value in self._values:
            text = text.replace(value, REDACTED)
        return "".join(
            REDACTED + ("\n" if line.endswith("\n") else "")
            if _ASSIGNMENT.search(line)
            or _SENSITIVE.search(line)
            or _CREDENTIAL.search(line)
            else line
            for line in text.splitlines(keepends=True)
        )
