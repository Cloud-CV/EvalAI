"""Run the static code-upload sidecar scripts against a stand-in curl.

The worker leaves a submission to the sidecar only when the sidecar exits 0,
so these check that it does so only once EvalAI accepted the upload, or the
failure it reports at the time limit.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest

from scripts.workers.code_upload_submission_worker import (
    SIDECAR_FILE_SETTLE_SECONDS,
    SIDECAR_UPLOAD_RETRIES,
    SIDECAR_UPLOAD_RETRY_DELAY_SECONDS,
    SIDECAR_UPLOAD_TIMEOUT_SECONDS,
)

SCRIPTS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "..",
    "..",
    "scripts",
    "workers",
    "code_upload_worker_utils",
)

FAKE_CURL = """#!/bin/sh
printf '%s\\n' "$@" >> "$FAKE_CURL_LOG"
echo "---" >> "$FAKE_CURL_LOG"
exit "$FAKE_CURL_EXIT"
"""

# Records each wait instead of waiting, and can make the submission file grow
# meanwhile, as a submission still writing it would.
FAKE_SLEEP = """#!/bin/sh
echo "$1" >> "$FAKE_SLEEP_LOG"
if [ -n "$GROW_FILE" ]
then
    echo "more" >> "$GROW_FILE"
fi
"""


@unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
class SidecarScriptTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.submission_path = os.path.join(self.tmp, "submission")
        os.mkdir(self.submission_path)
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        curl = os.path.join(bin_dir, "curl")
        with open(curl, "w") as f:
            f.write(FAKE_CURL)
        os.chmod(curl, os.stat(curl).st_mode | stat.S_IEXEC)
        sleep = os.path.join(bin_dir, "sleep")
        with open(sleep, "w") as f:
            f.write(FAKE_SLEEP)
        os.chmod(sleep, os.stat(sleep).st_mode | stat.S_IEXEC)
        self.curl_log = os.path.join(self.tmp, "curl.log")
        self.sleep_log = os.path.join(self.tmp, "sleep.log")
        # monitor_submission.sh runs make_submission.sh from /evalai_scripts,
        # where the Job mounts the scripts' ConfigMap: run copies that point
        # at this directory instead.
        self.scripts_dir = os.path.join(self.tmp, "evalai_scripts")
        os.mkdir(self.scripts_dir)
        for name in ("make_submission.sh", "monitor_submission.sh"):
            with open(os.path.join(SCRIPTS_DIR, name)) as f:
                script = f.read().replace(
                    "/evalai_scripts/", self.scripts_dir + "/"
                )
            with open(os.path.join(self.scripts_dir, name), "w") as f:
                f.write(script)
        self.env = {
            "PATH": bin_dir + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_CURL_LOG": self.curl_log,
            "FAKE_SLEEP_LOG": self.sleep_log,
            "SUBMISSION_PATH": self.submission_path,
            "EVALAI_API_SERVER": "http://evalai.test",
            "CHALLENGE_PK": "1",
            "PHASE_PK": "2",
            "SUBMISSION_PK": "3",
            "AUTH_TOKEN": "token",
            "SUBMISSION_TIME_LIMIT": "0",
            "SUBMISSION_TIME_DELTA": "1",
        }

    def write_result(self):
        with open(
            os.path.join(self.submission_path, "submission.csv"), "w"
        ) as f:
            f.write("result\n")

    def run_script(self, name, curl_exit=0, **extra_env):
        env = dict(self.env, FAKE_CURL_EXIT=str(curl_exit), **extra_env)
        return subprocess.run(
            ["sh", os.path.join(self.scripts_dir, name)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def curl_calls(self):
        if not os.path.exists(self.curl_log):
            return []
        with open(self.curl_log) as f:
            return [
                call.strip().split("\n")
                for call in f.read().split("---\n")
                if call.strip()
            ]

    def completed(self):
        return os.path.exists(
            os.path.join(self.submission_path, "completed.txt")
        )


class TestMakeSubmission(SidecarScriptTestCase):
    def test_waits_while_there_is_no_result_yet(self):
        result = self.run_script("make_submission.sh")

        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.curl_calls(), [])
        self.assertFalse(self.completed())

    def test_an_accepted_upload_completes_the_submission(self):
        self.write_result()

        result = self.run_script("make_submission.sh", curl_exit=0)

        self.assertEqual(result.returncode, 0)
        self.assertTrue(self.completed())
        (args,) = self.curl_calls()
        self.assertIn("--fail-with-body", args)
        self.assertIn("PATCH", args)

    def test_the_upload_is_bounded_as_the_worker_expects(self):
        """Without the Job's env the defaults match the worker's constants."""
        self.write_result()

        self.run_script("make_submission.sh")

        (args,) = self.curl_calls()
        for flag, value in (
            ("--max-time", SIDECAR_UPLOAD_TIMEOUT_SECONDS),
            ("--retry", SIDECAR_UPLOAD_RETRIES),
            ("--retry-delay", SIDECAR_UPLOAD_RETRY_DELAY_SECONDS),
        ):
            self.assertEqual(args[args.index(flag) + 1], str(value))

    def test_waits_for_the_file_to_settle_before_uploading(self):
        """Without the Job's env the wait matches the worker's constant."""
        self.write_result()

        self.run_script("make_submission.sh")

        with open(self.sleep_log) as f:
            self.assertEqual(
                f.read().split(), [str(SIDECAR_FILE_SETTLE_SECONDS)]
            )
        self.assertEqual(len(self.curl_calls()), 1)

    def test_a_file_still_being_written_is_left_for_the_next_poll(self):
        self.write_result()

        result = self.run_script(
            "make_submission.sh",
            GROW_FILE=os.path.join(self.submission_path, "submission.csv"),
        )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.curl_calls(), [])
        self.assertFalse(self.completed())

    def test_a_failed_upload_is_not_reported_as_complete(self):
        self.write_result()

        result = self.run_script("make_submission.sh", curl_exit=22)

        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.completed())


class TestMonitorSubmission(SidecarScriptTestCase):
    def test_exits_cleanly_once_the_upload_is_accepted(self):
        self.write_result()

        result = self.run_script("monitor_submission.sh", curl_exit=0)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(self.curl_calls()), 1)

    def test_exits_with_an_error_when_the_upload_fails(self):
        self.write_result()

        result = self.run_script("monitor_submission.sh", curl_exit=22)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(self.curl_calls()), 1)
        self.assertFalse(self.completed())

    def test_reports_the_time_limit_and_exits_cleanly(self):
        result = self.run_script("monitor_submission.sh", curl_exit=0)

        self.assertEqual(result.returncode, 0)
        (args,) = self.curl_calls()
        self.assertIn("PUT", args)
        self.assertIn("--fail-with-body", args)

    def test_exits_with_an_error_when_the_time_limit_report_fails(self):
        result = self.run_script("monitor_submission.sh", curl_exit=7)

        self.assertEqual(result.returncode, 1)
        (args,) = self.curl_calls()
        self.assertIn("PUT", args)
