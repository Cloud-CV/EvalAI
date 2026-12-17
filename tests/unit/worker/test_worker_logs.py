"""Regression coverage for old CloudWatch events and new worker diagnostics."""

import io
import logging
import subprocess
import sys
from pathlib import Path
from unittest import TestCase
from urllib.parse import quote, quote_plus

import pytest

from evalai.worker_logs import REDACTED, WorkerLogRedactor
from scripts.workers import code_upload_submission_worker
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
    ids=lambda _: "diagnostic",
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


def test_unknown_setting_values_and_short_values_are_filtered(monkeypatch):
    value = "synthetic region/+data"
    monkeypatch.setenv("unlistedSetting", value)
    monkeypatch.setenv("NEW_OPTION", "xq")
    monkeypatch.setenv("WORKER_LIMIT", "1")
    redact = WorkerLogRedactor()
    for form in (value, quote(value, safe=""), quote_plus(value), "xq"):
        assert redact(f"failed using {form}") == f"failed using {REDACTED}"
    assert redact("unlistedSetting=previous") == REDACTED
    assert redact("examplexquery") == "examplexquery"
    assert redact("1\nsubmission 1") == f"{REDACTED}\nsubmission 1"


def test_worker_logging_filters_arguments_exceptions_and_crashes(
    monkeypatch, caplog, capsys
):
    from evalai.worker_logs import configure_worker_logging

    value = "synthetic-deployment-name"
    monkeypatch.setenv("DEPLOYMENT", value)
    factory = logging.getLogRecordFactory()
    hook = sys.excepthook
    try:
        configure_worker_logging()
        try:
            raise ValueError("failed for " + value)
        except ValueError:
            logging.getLogger("worker.test").exception("loading %s", value)
            sys.excepthook(*sys.exc_info())
    finally:
        logging.setLogRecordFactory(factory)
        sys.excepthook = hook
    stderr = capsys.readouterr().err
    for output in (caplog.text, stderr):
        assert value not in output
        assert "ValueError: failed for [REDACTED]" in output
    assert "loading [REDACTED]" in caplog.text


def test_worker_configuration_errors_do_not_echo_values(monkeypatch):
    name = "NEW_OPTION"
    monkeypatch.setenv(name, "synthetic-invalid-config")
    with TestCase().assertLogs(code_upload_submission_worker.logger) as logs:
        assert (
            code_upload_submission_worker._get_bool_env(name, False) is False
        )
        assert (
            code_upload_submission_worker._get_non_negative_int_env(name, 5)
            == 5
        )
    assert len(logs.output) == 2
    for line in logs.output:
        assert "synthetic-invalid-config" not in line
        assert "falling back" in line


def test_code_upload_bootstrap_filters_both_streams(monkeypatch):
    folder = Path(code_upload_submission_worker.__file__).parent
    script = folder / "code_upload_worker_utils" / "install_dependencies.sh"
    # Execute only the stream setup. Never run the installer in a unit test.
    setup = next(
        line
        for line in script.read_text().splitlines()
        if line.startswith("exec ")
    )
    monkeypatch.setenv("NEW_OPTION", "synthetic-first\nsynthetic-second")
    result = subprocess.run(
        [
            "bash",
            "-c",
            setup
            + '\necho "starting"\necho "$NEW_OPTION"\necho "$NEW_OPTION" >&2',
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert result.stdout == "starting\n" + (REDACTED + "\n") * 4
    assert not result.stderr
