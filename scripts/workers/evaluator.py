"""Run challenge packages and their installers outside the credentialed worker."""

import atexit
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from evalai.worker_logs import WorkerLogRedactor

_RUNNER = Path(__file__).with_name("_evaluation_runner.py").resolve()
_LOG_LIMIT = 1024 * 1024
_REPLY_LIMIT = 64 * 1024 * 1024


def _python_command(worker_dir, home):
    if os.geteuid() != 0:
        return [sys.executable]
    # The Debian worker images run the coordinator as root. Keep the scorer
    # under a different uid, including pip build hooks and native subprocesses.
    # Grant traversal of the worker's private temp directory, not write access.
    os.chown(worker_dir, -1, 65534)
    os.chmod(worker_dir, 0o710)
    os.chown(home, 65534, 65534)
    return [
        "/usr/bin/setpriv",
        "--no-new-privs",
        "--clear-groups",
        "--reuid=65534",
        "--regid=65534",
        sys.executable,
    ]


def _environment(home, constraints):
    # Build from scratch. A blocklist would miss new application secrets,
    # credential provider settings, and environment variables used at startup.
    env = {
        "HOME": home,
        "PATH": os.pathsep.join(
            (
                os.path.join(home, ".local/bin"),
                os.path.dirname(sys.executable),
                os.defpath,
            )
        ),
        "LANG": "C.UTF-8",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_CACHE_DIR": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if constraints:
        env["PIP_CONSTRAINT"] = constraints
        env["PIP_BUILD_CONSTRAINT"] = constraints
    return env


def _read_log(source, redact):
    source.seek(0)
    data = source.read(_LOG_LIMIT + 1)
    source.seek(0)
    source.truncate()
    if len(data) > _LOG_LIMIT:
        # Don't publish a partial line that might split a credential.
        data = data[:_LOG_LIMIT].rpartition(b"\n")[0] + b"\n[log truncated]\n"
    return redact(data.decode("utf-8", errors="replace"))


class ChallengeEvaluator:
    """Keep the model loaded across submissions, with only JSON crossing back.

    stdout/stderr are files, never the control channel or container log. This
    also captures native writes and grandchildren that bypass sys.stdout.
    """

    def __init__(
        self, worker_dir, module_name, requirements=None, constraints=None
    ):
        self._redact = WorkerLogRedactor()
        self._module = module_name
        self._compute = os.path.join(worker_dir, "compute")
        with ExitStack() as stack:
            home = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="evalai-")
            )
            self._python = _python_command(worker_dir, home)
            self._options = {
                "cwd": home,
                "env": _environment(home, constraints),
                "stdin": subprocess.DEVNULL,
            }
            if requirements:
                self._install(requirements, constraints)
            self._runner = stack.enter_context(ExitStack())
            self._start(sys.stdout, sys.stderr)
            self._resources = stack.pop_all()
        atexit.register(self.close)

    def _install(self, requirements, constraints):
        command = self._python + [
            "-m",
            "pip",
            "install",
            "--user",
            "-r",
            requirements,
        ]
        if constraints:
            command += ["-c", constraints]
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                command,
                stdout=output,
                stderr=subprocess.STDOUT,
                **self._options,
            )
            if result.returncode:
                details = _read_log(output, self._redact)
                raise subprocess.CalledProcessError(
                    result.returncode, command, output=details.encode("utf-8")
                )

    def _start(self, stdout, stderr):
        with ExitStack() as stack:
            self._stdout = stack.enter_context(tempfile.TemporaryFile("a+b"))
            self._stderr = stack.enter_context(tempfile.TemporaryFile("a+b"))
            parent, child = socket.socketpair()
            stack.enter_context(parent)
            with child:
                fd = child.fileno()
                self._process = subprocess.Popen(
                    self._python
                    + [
                        "-u",
                        str(_RUNNER),
                        str(fd),
                        self._compute,
                        self._module,
                    ],
                    stdout=self._stdout,
                    stderr=self._stderr,
                    pass_fds=(fd,),
                    start_new_session=True,
                    **self._options,
                )
            stack.callback(self._stop)
            self._channel = stack.enter_context(parent.makefile("rwb"))
            self._receive(stdout, stderr)
            self._runner.enter_context(stack.pop_all())

    def _stop(self):
        self._channel = None
        try:
            os.killpg(self._process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self._process.wait()

    def close(self):
        atexit.unregister(self.close)
        self._resources.close()

    def _receive(self, stdout, stderr):
        # The child is untrusted. Never deserialize Python objects or execute
        # any part of its response in the coordinator.
        line = self._channel.readline(_REPLY_LIMIT + 1)
        for source, destination in (
            (self._stdout, stdout),
            (self._stderr, stderr),
        ):
            text = _read_log(source, self._redact)
            if text and destination is not None:
                destination.write(text)
        if not line or len(line) > _REPLY_LIMIT:
            raise ConnectionError(
                "Evaluator exited or returned an oversized response"
            )
        try:
            response = json.loads(line)
        except (ValueError, RecursionError):
            raise ConnectionError("Invalid response from evaluator") from None
        if not isinstance(response, dict) or response.keys() not in (
            {"result"},
            {"error"},
        ):
            raise ConnectionError("Invalid response from evaluator")
        if "error" in response:
            raise RuntimeError(self._redact(str(response["error"])))
        return response["result"]

    def evaluate(self, *args, submission_metadata, stdout=None, stderr=None):
        # Output destinations stay in the coordinator. Never redirect the
        # coordinator's global streams into a submission artifact.
        if self._channel is None:
            self._start(stdout, stderr)
        request = json.dumps(
            {"args": args, "metadata": submission_metadata}, default=str
        )
        try:
            self._channel.write(request.encode("ascii") + b"\n")
            self._channel.flush()
            return self._receive(stdout, stderr)
        except ConnectionError:
            # Discard a broken protocol stream. Never replay a submission.
            # The next submission starts a clean interpreter with the same deps.
            self._runner.close()
            raise
