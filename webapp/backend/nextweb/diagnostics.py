"""Use the original worker's policy again when reading historical logs."""

import io

from django.conf import settings

try:
    from evalai.worker_logs import WorkerLogRedactor
except ModuleNotFoundError as exc:
    if exc.name != "evalai.worker_logs":
        raise
    # The initial comparison revision does not include the log filter.
    WorkerLogRedactor = None

LOG_FIELDS = frozenset({"stdout_file", "stderr_file", "environment_log_file"})
MAX_LOG_BYTES = 4 * 1024 * 1024
WITHHELD = (
    "This diagnostic is unavailable because it could not be filtered safely."
)


def diagnostic(challenge, text):
    if not text:
        return text
    if WorkerLogRedactor is None or len(text) > MAX_LOG_BYTES or "\0" in text:
        return WITHHELD
    redact = WorkerLogRedactor(
        (
            settings.SECRET_KEY,
            settings.DATABASES["default"].get("PASSWORD"),
            challenge.aws_access_key_id,
            challenge.aws_secret_access_key,
        )
    )
    return redact(text)


def read_log(challenge, file):
    # Never stream unexamined chunks. Values can cross chunks or lines.
    with file.open("rb") as stream:
        payload = stream.read(MAX_LOG_BYTES + 1)
    if len(payload) > MAX_LOG_BYTES:
        return io.BytesIO(WITHHELD.encode())
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        return io.BytesIO(WITHHELD.encode())
    return io.BytesIO(diagnostic(challenge, text).encode())
