"""Run challenge packages and their installers outside the credentialed worker."""

import atexit
import json
import logging
import os
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
from array import array
from contextlib import ExitStack
from pathlib import Path

from evalai.worker_logs import MAX_LOG_BYTES, WorkerLogRedactor

_RUNNER = Path(__file__).with_name("_evaluation_runner.py").resolve()
_LOG_LIMIT = MAX_LOG_BYTES
_REPLY_LIMIT = 64 * 1024 * 1024
_EVALUATOR_PIP_CONFIG = Path("/etc/evalai/evaluator-pip.conf")
logger = logging.getLogger(__name__)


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


def _pip_sources():
    """Keep worker-only indexes private without silently enabling PyPI."""
    settings = {}
    no_index = os.environ.get("PIP_NO_INDEX", "").strip().lower()
    if no_index not in ("", "0", "false", "no", "off", "n", "f"):
        settings["PIP_NO_INDEX"] = "1"

    # An explicit, credential-free evaluator config is usable by both the
    # requirements installer and pip invoked by the challenge itself.
    if _EVALUATOR_PIP_CONFIG.is_file():
        settings["PIP_CONFIG_FILE"] = str(_EVALUATOR_PIP_CONFIG)
        return settings

    worker_config = os.environ.get("PIP_CONFIG_FILE")
    if worker_config == os.devnull:
        settings["PIP_CONFIG_FILE"] = os.devnull
    config_home = Path(
        os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    )
    private_config = worker_config != os.devnull and (
        worker_config
        or (config_home / "pip/pip.conf").is_file()
        or (Path.home() / ".pip/pip.conf").is_file()
    )
    if private_config or any(
        os.environ.get(name)
        for name in ("PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_FIND_LINKS")
    ):
        settings["PIP_NO_INDEX"] = "1"
        logger.warning(
            "Evaluator package indexes disabled. Configure a separate "
            "credential-free evaluator pip.conf for challenge dependencies."
        )
    return settings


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
        **_pip_sources(),
    }
    if constraints:
        env["PIP_CONSTRAINT"] = constraints
        env["PIP_BUILD_CONSTRAINT"] = constraints
    return env


def _read_chunk(source, data):
    """Drain even after truncation so a noisy evaluator can still finish."""
    chunk = source.read(65536)
    if not chunk:
        return False
    data.extend(chunk[: _LOG_LIMIT + 1 - len(data)])
    return True


def _filtered_log(data, redact):
    return redact.diagnostic(
        data.decode("utf-8", errors="replace"), _LOG_LIMIT
    )


class ChallengeEvaluator:
    """Reuse a single-threaded scorer, with only JSON crossing back.

    Each call gets its own output pipes, separate from the control channel.
    Native writes and grandchildren cannot bypass capture via sys.stdout.
    """

    def __init__(
        self, worker_dir, module_name, requirements=None, constraints=None
    ):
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
            self._redact = WorkerLogRedactor(self._options["env"].values())
            self._check_pip_config()
            if requirements:
                self._install(requirements, constraints)
            self._runner = stack.enter_context(ExitStack())
            self._start(sys.stdout, sys.stderr)
            self._resources = stack.pop_all()
        atexit.register(self.close)

    def _check_pip_config(self):
        # pip may ignore an unreadable config. Check it under the evaluator's
        # actual uid before a package can fall back to the default index.
        config = self._options["env"].get("PIP_CONFIG_FILE")
        if not config or config == os.devnull:
            return
        check = subprocess.run(
            self._python
            + [
                "-I",
                "-S",
                "-c",
                "import os; open(os.environ['PIP_CONFIG_FILE'], 'rb').close()",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **self._options,
        )
        if check.returncode:
            raise RuntimeError("Evaluator cannot read its pip configuration")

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
        with subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **self._options,
        ) as installer:
            output = bytearray()
            while _read_chunk(installer.stdout, output):
                pass
            if installer.wait():
                details = _filtered_log(output, self._redact)
                raise subprocess.CalledProcessError(
                    installer.returncode,
                    command,
                    output=details.encode("utf-8"),
                )

    def _start(self, stdout, stderr):
        with ExitStack() as stack:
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
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    pass_fds=(fd,),
                    start_new_session=True,
                    **self._options,
                )
            stack.callback(self._stop)
            # A failed restart must leave the evaluator ready to retry on
            # the next submission, never pointing at a closed socket.
            self._channel = parent
            self._scored = False
            self._exchange(None, stdout, stderr)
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

    def _single_threaded(self):
        # dup2 changes the file descriptors of every thread in a process,
        # including threads created by native libraries. Only reuse a scorer
        # between submissions if its main thread is the sole survivor.
        pid = self._process.pid
        try:
            return os.listdir(f"/proc/{pid}/task") == [str(pid)]
        except OSError:
            return False

    def _send_request(self, request, handles):
        # A descendant can retain the other socket after the runner dies.
        # Poll while sending the descriptor marker AND the potentially large
        # JSON body, without imposing a time limit on a healthy evaluator.
        message = b"\x00"
        if request is not None:
            message += request.encode("ascii") + b"\n"
        pending = memoryview(message)
        ancillary = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, handles)]
        with selectors.DefaultSelector() as selector:
            selector.register(self._channel, selectors.EVENT_WRITE)
            while pending:
                if self._process.poll() is not None:
                    raise ConnectionError("Evaluator exited")
                if not selector.select(0.5):
                    continue
                try:
                    count = self._channel.sendmsg(
                        [pending], ancillary, socket.MSG_DONTWAIT
                    )
                except BlockingIOError:
                    continue
                if not count:
                    raise ConnectionError("Evaluator socket closed")
                # Only the first byte carries descriptors, even for a short write.
                ancillary = []
                pending = pending[count:]

    def _read_reply(self, selector):
        reply = bytearray()
        while True:
            # A forked descendant can hold the control socket open after
            # the evaluator dies. Consume any pending reply before failing.
            exited = self._process.poll() is not None
            events = selector.select(0 if exited else 0.5)
            if exited and not any(
                key.fileobj is self._channel for key, _ in events
            ):
                raise ConnectionError("Evaluator exited")
            for key, _ in events:
                if key.fileobj is not self._channel:
                    if not _read_chunk(key.fileobj, key.data):
                        selector.unregister(key.fileobj)
                    continue
                chunk = self._channel.recv(65536)
                if not chunk:
                    raise ConnectionError("Evaluator exited")
                reply.extend(chunk)
                if len(reply) > _REPLY_LIMIT:
                    raise ConnectionError("Oversized evaluator response")
                if b"\n" in chunk:
                    return reply

    def _exchange(self, request, stdout, stderr):
        # Only pass descriptors from coordinator to evaluator. A background
        # process keeps the old write end, never a future submission's pipe.
        with ExitStack() as stack, selectors.DefaultSelector() as selector:
            selector.register(self._channel, selectors.EVENT_READ)
            logs = []
            handles = array("i")
            with ExitStack() as writers:
                for target in (stdout, stderr):
                    if target is None:
                        writer = writers.enter_context(open(os.devnull, "wb"))
                        handles.append(writer.fileno())
                        continue
                    read_fd, write_fd = os.pipe()
                    writers.callback(os.close, write_fd)
                    handles.append(write_fd)
                    reader = stack.enter_context(os.fdopen(read_fd, "rb", 0))
                    os.set_blocking(read_fd, False)
                    data = bytearray()
                    logs.append((reader, data, target))
                    selector.register(reader, selectors.EVENT_READ, data)
                self._send_request(request, handles)
            try:
                line = self._read_reply(selector)
            finally:
                # Drain buffered bytes without waiting for descendants to
                # close their descriptors. Never store unbounded raw output.
                for reader, data, target in logs:
                    while len(data) <= _LOG_LIMIT and _read_chunk(
                        reader, data
                    ):
                        pass
                    if data:
                        target.write(_filtered_log(data, self._redact))

        # The child is untrusted. Never deserialize Python objects or execute
        # any part of its response in the coordinator.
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
            raise RuntimeError(
                self._redact.diagnostic(str(response["error"]), _LOG_LIMIT)
            )
        return response["result"]

    def evaluate(
        self,
        *args,
        submission_metadata,
        stdout=None,
        stderr=None,
        acknowledge_only=False,
    ):
        # Output destinations stay in the coordinator. Never redirect the
        # coordinator's global streams into a submission artifact.
        if (
            self._channel is not None
            and self._scored
            and not self._single_threaded()
        ):
            self._runner.close()
        if self._channel is None:
            self._start(
                sys.stdout if stdout is not None else None,
                sys.stderr if stderr is not None else None,
            )
        request = json.dumps(
            {
                "args": args,
                "metadata": submission_metadata,
                "acknowledge_only": acknowledge_only,
            },
            default=str,
        )
        self._scored = True
        try:
            return self._exchange(request, stdout, stderr)
        except ConnectionError:
            # Discard a broken protocol stream. Never replay a submission.
            # The next submission starts a clean interpreter with the same deps.
            self._runner.close()
            raise
