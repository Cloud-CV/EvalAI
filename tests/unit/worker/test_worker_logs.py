"""Regression coverage for old CloudWatch events and new worker diagnostics."""

import io
from urllib.parse import quote, quote_plus

import pytest

from evalai.worker_logs import REDACTED, WorkerLogRedactor
from scripts.workers.submission_worker import MultiOut


@pytest.mark.parametrize(
    "message",
    [
        "AWS_SECRET_ACCESS_KEY=expired",
        "export UNRECOGNIZED_VARIABLE = no-longer-in-use",
        "environ({'OTHER_SETTING': 'value', 'LANG': 'C.UTF-8'})",
        '{"UNRECOGNIZED_VARIABLE": "no-longer-in-use"}',
        "error: https://bucket.invalid/key?X-Amz-Signature=expired",
        "failure sending sqs://username:expired@",
        "Authorization: Bearer expired",
        "eyJmYWtl.fake.signature",
        "key " + "AKIA" + "X" * 16,
        "key " + "ASIA" + "X" * 16,
        "key " + "abcdEFGH/+" * 4,
    ],
)
def test_historical_diagnostics_are_filtered_without_knowing_the_old_value(
    message,
):
    redact = WorkerLogRedactor()
    assert (
        redact(f"loading\n{message}\nscoring")
        == f"loading\n{REDACTED}\nscoring"
    )


def test_bare_and_url_encoded_values_are_filtered(monkeypatch):
    value = "synthetic/worker +setting"
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", value)
    redact = WorkerLogRedactor(("synthetic", "host-provided-value"))
    for form in (
        value,
        quote(value, safe=""),
        quote_plus(value),
        "host-provided-value",
    ):
        assert redact(f"failed with {form}") == f"failed with {REDACTED}"
    assert redact("ImportError: missing dataset\nscore = 0.83\n") == (
        "ImportError: missing dataset\nscore = 0.83\n"
    )


def test_console_and_file_receive_only_filtered_output(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "synthetic-setting")
    stream, artifact = io.StringIO(), io.StringIO()
    MultiOut(stream, artifact).write("failed using synthetic-setting\n")
    assert (
        stream.getvalue()
        == artifact.getvalue()
        == f"failed using {REDACTED}\n"
    )
