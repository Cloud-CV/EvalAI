"""Exercise real imports, native stdout/stderr and children with fake values."""

import os
import socket
import subprocess
import sys
import tempfile
from contextlib import closing
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from scripts.workers import (
    evaluator_pip,
    remote_submission_worker,
    submission_worker,
)
from scripts.workers.evaluator import ChallengeEvaluator

CANARY = "synthetic-worker-canary"
PRIVATE_SETTINGS = {
    "UNLISTED_SETTING",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_SHARED_CREDENTIALS_FILE",
    "SECRET_KEY",
    "RDS_PASSWORD",
    "EMAIL_HOST_PASSWORD",
    "AUTH_TOKEN",
    "PYTHONPATH",
}
MODULE = """
import os
import subprocess
import sys

at_import = list(os.environ)
runs = 0

def evaluate(annotation, submission, phase, submission_metadata):
    global runs
    runs += 1
    child = subprocess.check_output([
        sys.executable, "-c",
        "import os; print('UNLISTED_SETTING' in os.environ)",
    ])
    return {
        "imported_with_env": at_import,
        "evaluated_with_env": list(os.environ),
        "child_with_env": child.strip() == b"True",
        "django": "django.conf" in sys.modules,
        "runs": runs,
        "metadata": submission_metadata,
        "uid": os.geteuid(),
    }
"""


@pytest.fixture(autouse=True)
def no_host_evaluator_config(tmp_path, monkeypatch):
    monkeypatch.setattr(
        evaluator_pip, "EVALUATOR_PIP_CONFIG", tmp_path / "evaluator-pip.conf"
    )


@pytest.mark.parametrize(
    "worker", [submission_worker, remote_submission_worker]
)
def test_challenge_does_not_inherit_worker_environment(worker):
    challenge_id = 81881
    with tempfile.TemporaryDirectory() as tmp:
        compute = Path(tmp) / "compute"
        package = compute / "challenge_data" / f"challenge_{challenge_id}"
        package.mkdir(parents=True)
        (package.parent / "__init__.py").touch()

        def install_package(*args):
            (package / "__init__.py").write_text(MODULE)

        scripts = {}
        challenge = SimpleNamespace(
            id=challenge_id,
            evaluation_script=SimpleNamespace(url="test.zip"),
            save=Mock(),
        )
        if worker is remote_submission_worker:
            challenge = {"id": challenge_id, "evaluation_script": "test.zip"}
        with patch.dict(
            os.environ, dict.fromkeys(PRIVATE_SETTINGS, CANARY)
        ), patch.multiple(
            worker,
            BASE_TEMP_DIR=tmp,
            COMPUTE_DIRECTORY_PATH=str(compute),
            CHALLENGE_DATA_DIR=str(package),
            PHASE_DATA_BASE_DIR=str(package / "phase_data"),
            PHASE_ANNOTATION_FILE_NAME_MAP={},
            EVALUATION_SCRIPTS=scripts,
            download_and_extract_zip_file=install_package,
        ):
            worker.extract_challenge_data(challenge, [])
            with closing(scripts[challenge_id]) as evaluator:
                for run in (1, 2):
                    result = evaluator.evaluate(
                        "annotation",
                        "submission",
                        "phase",
                        submission_metadata={"id": 12},
                    )
                    assert PRIVATE_SETTINGS.isdisjoint(
                        result["imported_with_env"]
                    )
                    assert PRIVATE_SETTINGS.isdisjoint(
                        result["evaluated_with_env"]
                    )
                    assert not result["child_with_env"]
                    assert not result["django"]
                    assert result["runs"] == run
                    assert result["metadata"] == {"id": 12}
                    if os.geteuid() == 0:
                        assert result["uid"] != 0
                assert all(
                    os.environ[name] == CANARY for name in PRIVATE_SETTINGS
                )


@pytest.fixture
def worker_dir():
    with tempfile.TemporaryDirectory() as root:
        compute = Path(root) / "compute"
        compute.mkdir()
        yield compute


def test_pip_build_hook_runs_with_clean_environment_and_constraints(
    worker_dir,
):
    # An offline PEP 517 build hook runs before a challenge is ever imported.
    # End the build with a diagnostic so nothing is installed into the worker.
    (worker_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "sample_backend"\n'
        'backend-path = ["."]\n'
    )
    (worker_dir / "sample_backend.py").write_text(
        """
import os
def build_wheel(*args, **kwargs):
    if "UNLISTED_SETTING" in os.environ or "AWS_SECRET_ACCESS_KEY" in os.environ:
        raise RuntimeError("inherited coordinator settings")
    assert os.environ["PIP_CONSTRAINT"].endswith("pins.txt")
    assert os.environ["PIP_BUILD_CONSTRAINT"] == os.environ["PIP_CONSTRAINT"]
    assert os.environ["PIP_CONFIG_FILE"] == os.devnull
    assert os.environ.get("PIP_NO_INDEX") == "1"
    assert "PIP_INDEX_URL" not in os.environ
    print("RDS_PASSWORD=old-build-value", flush=True)
    raise RuntimeError("ran clean build hook")
"""
    )
    requirements = worker_dir / "requirements.txt"
    requirements.write_text(f"--no-index\n{worker_dir}\n")
    constraints = worker_dir / "pins.txt"
    constraints.touch()
    with patch.dict(
        os.environ,
        {
            "UNLISTED_SETTING": CANARY,
            "AWS_SECRET_ACCESS_KEY": CANARY,
            "PIP_NO_INDEX": "true",
            "PIP_INDEX_URL": "https://synthetic.example.invalid/simple",
        },
    ), pytest.raises(subprocess.CalledProcessError) as error:
        ChallengeEvaluator(
            str(worker_dir.parent),
            "unused",
            str(requirements),
            str(constraints),
        )
    assert b"ran clean build hook" in error.value.output
    assert b"old-build-value" not in error.value.output
    assert b"[REDACTED]" in error.value.output
    assert b"inherited coordinator settings" not in error.value.output
    assert "-c" in error.value.cmd
    assert "-r" in error.value.cmd


def test_import_and_evaluation_logs_are_filtered_at_file_descriptor_level(
    worker_dir, capsys
):
    (worker_dir / "scorer.py").write_text(
        r"""
import os, sys, subprocess
print("model loaded")
print(os.environ["HOME"])
print(os.environ["PATH"], file=sys.stderr)
os.write(1, b"AWS_SECRET_ACCESS_KEY=")
os.write(1, b"fake-old-value\n")
def evaluate(phase, submission_metadata):
    print("scoring")
    os.write(2, b"RDS_PASSWORD=fake-old-value\n")
    subprocess.run([sys.executable, "-c", "print('OTHER_VAR=fake-old-value')"])
    if phase == "fail":
        raise ValueError("EMAIL_HOST_PASSWORD=fake-old-value")
    return {"result": [{"test": {"score": 1.5}}]}
"""
    )
    with closing(
        ChallengeEvaluator(str(worker_dir.parent), "scorer")
    ) as evaluator:
        home = evaluator._options["env"]["HOME"]
        with pytest.raises(RuntimeError) as error:
            evaluator.evaluate(
                "fail",
                submission_metadata={},
                stdout=sys.stdout,
                stderr=sys.stderr,
            )
        assert "fake-old-value" not in str(error.value)
        assert "[REDACTED]" in str(error.value)
        result = evaluator.evaluate("test", submission_metadata={})
        assert result == {"result": [{"test": {"score": 1.5}}]}
    stdout, stderr = capsys.readouterr()
    assert "model loaded" in stdout
    assert home not in stdout + stderr
    assert "scoring" in stdout
    assert "fake-old-value" not in stdout + stderr
    assert "[REDACTED]" in stdout
    assert "[REDACTED]" in stderr


def test_import_failure_does_not_leak_a_worker_secret(worker_dir):
    (worker_dir / "broken.py").write_text(f'raise ValueError("{CANARY}")\n')
    with patch.dict(os.environ, {"AUTH_TOKEN": CANARY}), pytest.raises(
        RuntimeError
    ) as error:
        ChallengeEvaluator(str(worker_dir.parent), "broken")
    assert "ValueError" in str(error.value)
    assert "[REDACTED]" in str(error.value)
    assert CANARY not in str(error.value)


@pytest.mark.parametrize("fail_restart", [False, True])
def test_crashed_evaluator_is_replaced_without_replaying_submission(
    worker_dir, fail_restart
):
    (worker_dir / "unstable.py").write_text(
        """
import os
from pathlib import Path
def evaluate(phase, submission_metadata):
    with Path("history").open("a") as history:
        history.write(phase)
    if phase == "crash":
        os._exit(1)
    assert "UNLISTED_SETTING" not in os.environ
    return Path("history").read_text()
"""
    )
    with patch.dict(os.environ, {"UNLISTED_SETTING": CANARY}), closing(
        ChallengeEvaluator(str(worker_dir.parent), "unstable")
    ) as evaluator:
        with pytest.raises(ConnectionError):
            evaluator.evaluate("crash", submission_metadata={})
        if fail_restart:
            with patch(
                "scripts.workers.evaluator.subprocess.Popen",
                side_effect=OSError("temporary startup failure"),
            ), pytest.raises(OSError, match="temporary startup failure"):
                evaluator.evaluate("not-run", submission_metadata={})
        assert evaluator.evaluate("ok", submission_metadata={}) == "crashok"


@pytest.mark.parametrize("write_failure", [False, True])
def test_lost_ownership_stops_active_scorer_before_reuse(
    worker_dir, write_failure
):
    marker = None
    output = Mock()
    stopped_at_write = []

    def write_diagnostic(text):
        stopped_at_write.append(child.poll() is not None)
        if write_failure:
            raise OSError("diagnostic unavailable")

    output.write.side_effect = write_diagnostic
    (worker_dir / "claimed.py").write_text(
        """
from pathlib import Path
import time

def evaluate(marker, submission_metadata):
    if marker:
        print("scoring", flush=True)
        Path(marker).touch()
        time.sleep(10)
    return "done"
"""
    )
    with closing(
        ChallengeEvaluator(
            str(worker_dir.parent),
            "claimed",
            is_current=lambda: marker is None or not marker.exists(),
        )
    ) as evaluator:
        child = evaluator._process
        marker = Path(evaluator._options["cwd"]) / "scoring"
        with pytest.raises(ConnectionError, match="ownership"):
            evaluator.evaluate(
                str(marker), submission_metadata={}, stdout=output
            )
        output.write.assert_called_once()
        assert stopped_at_write == [True]
        assert child.poll() is not None
        marker.unlink()
        assert evaluator.evaluate("", submission_metadata={}) == "done"


def test_oversized_logs_are_cut_at_complete_lines(worker_dir, capsys):
    (worker_dir / "loud.py").write_text(
        'print("safe line")\nprint("RDS_PASSWORD=" + "x" * 2000000)\n'
    )
    with patch("scripts.workers.evaluator._LOG_LIMIT", 100), closing(
        ChallengeEvaluator(str(worker_dir.parent), "loud")
    ):
        assert capsys.readouterr().out == "safe line\n[log truncated]\n"


def test_log_limit_covers_expanding_masks_and_exceptions(worker_dir, capsys):
    (worker_dir / "verbose.py").write_text(
        """
print("normal line")
print("abcd " * 25)
def evaluate(submission_metadata):
    raise ValueError("abcd " * 400)
"""
    )
    with patch.dict(os.environ, {"DEPLOYMENT": "abcd"}), patch(
        "scripts.workers.evaluator._LOG_LIMIT", 160
    ), closing(
        ChallengeEvaluator(str(worker_dir.parent), "verbose")
    ) as runner:
        with pytest.raises(RuntimeError) as error:
            runner.evaluate(submission_metadata={})
    output = capsys.readouterr().out
    assert "normal line" in output
    for logged in (output, str(error.value)):
        assert len(logged.encode()) <= 160
        assert "abcd" not in logged
        assert "[log truncated]" in logged


def test_no_output_destination_discards_scoring_logs(worker_dir, capsys):
    (worker_dir / "quiet.py").write_text(
        """
import sys
def evaluate(submission_metadata):
    print("disabled output")
    print("disabled warning", file=sys.stderr)
    return {}
"""
    )
    with closing(
        ChallengeEvaluator(str(worker_dir.parent), "quiet")
    ) as evaluator:
        assert evaluator.evaluate(submission_metadata={}) == {}
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("enabled", [False, True])
def test_late_child_writes_cannot_reach_another_submission(
    worker_dir, enabled
):
    (worker_dir / "delayed.py").write_text(
        """
import subprocess, sys
def evaluate(phase, submission_metadata):
    global child
    if phase == "first":
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; input(); print('earlier', file=sys.stderr); print('earlier')"],
            stdin=subprocess.PIPE,
        )
    else:
        child.communicate(input=b"done\\n", timeout=5)
        print("current")
    return phase
"""
    )
    earlier = StringIO() if enabled else None
    current = StringIO()
    with closing(
        ChallengeEvaluator(str(worker_dir.parent), "delayed")
    ) as runner:
        runner.evaluate(
            "first", submission_metadata={}, stdout=earlier, stderr=earlier
        )
        runner.evaluate(
            "second", submission_metadata={}, stdout=current, stderr=current
        )
    assert current.getvalue() == "current\n"


def test_runner_exit_does_not_wait_for_descendant(worker_dir):
    (worker_dir / "exits.py").write_text(
        """
import os, time
from pathlib import Path
def evaluate(phase, submission_metadata):
    if phase == "error":
        if os.fork() == 0:
            # A failed cleanup must eventually unblock the test.
            time.sleep(15)
            Path("descendant-expired").touch()
        os._exit(1)
    assert not Path("descendant-expired").exists()
    return phase
"""
    )
    with closing(
        ChallengeEvaluator(str(worker_dir.parent), "exits")
    ) as runner:
        with pytest.raises(ConnectionError):
            runner.evaluate("error", submission_metadata={})
        assert (
            runner.evaluate("recovered", submission_metadata={}) == "recovered"
        )


@pytest.mark.parametrize("enabled", [False, True])
def test_native_thread_output_stays_with_its_submission(worker_dir, enabled):
    (worker_dir / "threaded.py").write_text(
        """
import os, threading

release = threading.Event()
pending = []
def late_output():
    release.wait()
    os.write(1, b"earlier output")
    os.write(2, b"earlier warning")

def evaluate(phase, submission_metadata):
    if phase == "first":
        thread = threading.Thread(target=late_output, daemon=True)
        thread.start()
        pending.append(thread)
    else:
        release.set()
        for thread in pending:
            thread.join()
        print("current")
    return phase
"""
    )
    first = StringIO() if enabled else None
    second = StringIO()
    with closing(
        ChallengeEvaluator(str(worker_dir.parent), "threaded")
    ) as runner:
        runner.evaluate(
            "first", submission_metadata={}, stdout=first, stderr=first
        )
        runner.evaluate(
            "second", submission_metadata={}, stdout=second, stderr=second
        )
    assert second.getvalue() == "current\n"


def test_request_write_stops_if_runner_dies_with_an_open_socket(worker_dir):
    (worker_dir / "echo.py").write_text(
        "def evaluate(phase, submission_metadata): return phase\n"
    )
    with closing(ChallengeEvaluator(str(worker_dir.parent), "echo")) as runner:
        # A held socket that nobody reads models a surviving descendant.
        sender, holder = socket.socketpair()
        with sender, holder, patch.object(
            runner._process, "poll", side_effect=[None, 1]
        ):
            sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            sender.settimeout(3)
            runner._channel = sender
            with pytest.raises(ConnectionError):
                runner.evaluate(
                    "large", submission_metadata={"text": "a" * 500000}
                )
        assert (
            runner.evaluate("recovered", submission_metadata={}) == "recovered"
        )


def test_remote_handoff_does_not_serialize_unused_result(worker_dir):
    (worker_dir / "dispatch.py").write_text(
        """
def evaluate(phase, submission_metadata):
    if phase == "error":
        raise ValueError("dispatch failed")
    return "x" * 4096
"""
    )
    with patch("scripts.workers.evaluator._REPLY_LIMIT", 1024), closing(
        ChallengeEvaluator(str(worker_dir.parent), "dispatch")
    ) as runner:
        assert (
            runner.evaluate(
                "ok", submission_metadata={}, acknowledge_only=True
            )
            is None
        )
        with pytest.raises(RuntimeError, match="dispatch failed"):
            runner.evaluate(
                "error", submission_metadata={}, acknowledge_only=True
            )
        with pytest.raises(ConnectionError, match="Oversized"):
            runner.evaluate("ok", submission_metadata={})


@pytest.fixture
def worker_pip_files(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("PIP_"):
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user"))
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "xdg"))
    monkeypatch.setattr(
        evaluator_pip, "sys", SimpleNamespace(prefix=str(tmp_path / "site"))
    )
    system = tmp_path / "etc/pip.conf"
    monkeypatch.setattr(evaluator_pip, "SYSTEM_PIP_CONFIG", system)
    return {
        "system": system,
        "site": tmp_path / "site/pip.conf",
        "legacy": home / ".pip/pip.conf",
        "user": tmp_path / "user/pip/pip.conf",
        "xdg": tmp_path / "xdg/pip/pip.conf",
    }


@pytest.mark.parametrize(
    "setting, value",
    [
        ("PIP_INDEX_URL", "https://private.invalid/simple"),
        ("PIP_EXTRA_INDEX_URL", "https://private.invalid/extra"),
        ("PIP_FIND_LINKS", "/private/wheels"),
        ("PIP_CONFIG_FILE", "/private/worker/pip.conf"),
    ],
)
@pytest.mark.usefixtures("worker_pip_files")
def test_private_worker_pip_settings_do_not_fall_back_to_public_index(
    worker_dir, monkeypatch, setting, value
):
    monkeypatch.setenv(setting, value)
    (worker_dir / "packages.py").write_text(
        """
import os, subprocess, sys
at_import = os.getenv("PIP_NO_INDEX")
assert not {"PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_FIND_LINKS"} & os.environ.keys()
assert os.getenv("PIP_CONFIG_FILE") == os.devnull
def evaluate(submission_metadata):
    result = subprocess.check_output(
        [sys.executable, "-c", "import os; print(os.getenv('PIP_NO_INDEX'))"]
    )
    return [at_import, result.strip().decode()]
"""
    )
    with closing(
        ChallengeEvaluator(str(worker_dir.parent), "packages")
    ) as runner:
        assert runner.evaluate(submission_metadata={}) == ["1", "1"]


@pytest.mark.parametrize(
    "location", [None, "system", "site", "legacy", "user", "xdg"]
)
def test_worker_pip_files_do_not_enable_an_implicit_index(
    worker_dir, worker_pip_files, location
):
    if location is not None:
        config = worker_pip_files[location]
        config.parent.mkdir(parents=True)
        config.write_text(
            "[global]\nextra-index-url = https://private.invalid\n"
        )
    (worker_dir / "packages.py").write_text(
        """
import os
def evaluate(submission_metadata):
    return [os.getenv("PIP_CONFIG_FILE"), os.getenv("PIP_NO_INDEX")]
"""
    )
    with closing(
        ChallengeEvaluator(str(worker_dir.parent), "packages")
    ) as runner:
        expected = None if location is None else "1"
        assert runner.evaluate(submission_metadata={}) == [
            os.devnull,
            expected,
        ]


@pytest.mark.parametrize(
    "source, offline, expected",
    [
        (
            "index-url = https://approved.invalid/simple",
            False,
            [True, False, False],
        ),
        (
            "index-url = https://approved.invalid/simple",
            True,
            [False, False, True],
        ),
        ("find-links = /wheelhouse", False, [False, True, True]),
        (
            "find-links = /wheelhouse\nno-index = true",
            False,
            [False, True, True],
        ),
    ],
)
def test_only_evaluator_pip_sources_are_used_at_import(
    worker_dir, monkeypatch, source, offline, expected
):
    config = worker_dir / "test-pip.conf"
    config.write_text(f"[global]\n{source}\n")
    monkeypatch.setattr(
        "scripts.workers.evaluator_pip.EVALUATOR_PIP_CONFIG", config
    )
    monkeypatch.setenv("PIP_INDEX_URL", "https://private.invalid/simple")
    monkeypatch.setenv("PIP_NO_INDEX", "1" if offline else "0")
    (worker_dir / "packages.py").write_text(
        """
import os, subprocess, sys
from pathlib import Path
assert os.environ["PIP_CONFIG_FILE"] == os.devnull
config = Path.home() / ".config/pip/pip.conf"
config.parent.mkdir(parents=True)
config.write_text("[global]\\nextra-index-url = https://private.invalid/simple\\n")
settings = subprocess.check_output([
    sys.executable, "-m", "pip", "config", "list"
])
assert b"private.invalid" not in settings
def evaluate(submission_metadata):
    return [
        b"https://approved.invalid/simple" in settings,
        b"/wheelhouse" in settings,
        os.getenv("PIP_NO_INDEX") == "1",
    ]
"""
    )
    with closing(
        ChallengeEvaluator(str(worker_dir.parent), "packages")
    ) as runner:
        assert runner.evaluate(submission_metadata={}) == expected


@pytest.mark.parametrize(
    "source",
    [
        "[global]\nindex-url = https://user:private@mirror.invalid/simple",
        "[global]\nindex-url = https://mirror.invalid/simple?token=private",
        "[global]\nindex-url = private",
        "[global]\nfind-links = https://user:private@mirror.invalid/wheels",
        "[global]\nextra-index-url = https://private.invalid/simple",
        "[global]\nno-index = private",
        "private",
    ],
    ids=lambda _: "invalid-config",
)
def test_invalid_pip_config_fails_without_echoing_secrets(
    worker_dir, monkeypatch, source
):
    config = worker_dir / "test-pip.conf"
    config.write_text(source)
    monkeypatch.setattr(
        "scripts.workers.evaluator_pip.EVALUATOR_PIP_CONFIG", config
    )
    with pytest.raises(RuntimeError, match="Invalid evaluator pip") as exc:
        ChallengeEvaluator(str(worker_dir.parent), "unused")
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("problem", ["unreadable", "broken-link", "too-large"])
def test_unreadable_evaluator_config_stops_package_setup(
    worker_dir, monkeypatch, problem
):
    config = worker_dir / "test-pip.conf"
    if problem == "broken-link":
        config.symlink_to(worker_dir / "missing")
    elif problem == "too-large":
        config.write_text("[global]\n" + " " * 65536)
    else:
        config.touch(mode=0o000)
    monkeypatch.setattr(
        "scripts.workers.evaluator_pip.EVALUATOR_PIP_CONFIG", config
    )
    with pytest.raises(
        RuntimeError, match="cannot read its pip configuration"
    ):
        ChallengeEvaluator(str(worker_dir.parent), "unused")
