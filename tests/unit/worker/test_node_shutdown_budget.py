"""The code-upload worker bootstrap must not leave a drain-blocking budget.

The EBS CSI driver's controller ships a PodDisruptionBudget allowing one of
its two replicas to be unavailable. On a one-node cluster the evicted replica
cannot reschedule, so the budget blocks the second eviction and every
scale-down waits out EKS's 15-minute drain limit with the GPU node billed.
install_dependencies.sh re-applies the driver on every worker start, so it has
to delete the budget after each apply.

The delete script is driven with a fake kubectl on PATH, as in
test_cilium_rollout_gate.py, so its retries are exercised for real.
"""

import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

WORKER_UTILS = (
    Path(__file__).resolve().parents[3]
    / "scripts"
    / "workers"
    / "code_upload_worker_utils"
)
DELETE_SCRIPT = WORKER_UTILS / "delete_ebs_controller_budget.sh"
INSTALL_SCRIPT = WORKER_UTILS / "install_dependencies.sh"

DELETE_BUDGET = (
    "delete pdb ebs-csi-controller -n kube-system --ignore-not-found"
)

# Never answers the first FAKE_STALLED_CALLS calls, fails the next
# FAKE_DELETE_FAILURES, then succeeds.
FAKE_KUBECTL = """#!/bin/bash
echo "$*" >> "$KUBECTL_LOG"
calls="$(grep -c . "$KUBECTL_LOG")"
stalled="${FAKE_STALLED_CALLS:-0}"
if [ "$calls" -le "$stalled" ]; then
  exec sleep 30
fi
if [ "$calls" -le "$((stalled + ${FAKE_DELETE_FAILURES:-0}))" ]; then
  echo "error: the server is currently unable to handle the request" >&2
  exit 1
fi
exit 0
"""


@pytest.fixture
def run_delete(tmp_path):
    """Run the delete script with a fake kubectl, returning (result, calls)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(FAKE_KUBECTL)
    kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP)

    log = tmp_path / "kubectl.log"
    log.touch()

    def _run(**fake_env):
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
        env["KUBECTL_LOG"] = str(log)
        env["EBS_BUDGET_RETRY_DELAY"] = "0"
        env.update({k: str(v) for k, v in fake_env.items()})
        result = subprocess.run(
            ["bash", str(DELETE_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
        )
        return result, log.read_text().splitlines()

    return _run


def test_the_budget_is_deleted_once_when_the_first_attempt_works(run_delete):
    result, calls = run_delete()

    assert result.returncode == 0, result.stderr
    assert calls == [DELETE_BUDGET]


def test_a_failed_delete_is_retried(run_delete):
    result, calls = run_delete(FAKE_DELETE_FAILURES=2)

    assert result.returncode == 0, result.stderr
    assert calls == [DELETE_BUDGET] * 3


def test_a_delete_that_never_answers_is_cut_off_and_retried(run_delete):
    started = time.monotonic()
    result, calls = run_delete(
        FAKE_STALLED_CALLS=1, EBS_BUDGET_DELETE_TIMEOUT=1
    )

    assert result.returncode == 0, result.stderr
    assert calls == [DELETE_BUDGET] * 2
    assert time.monotonic() - started < 15, (
        "the stalled attempt was not cut off"
    )


def test_a_delete_that_keeps_failing_is_reported(run_delete):
    result, calls = run_delete(FAKE_DELETE_FAILURES=99)

    assert result.returncode == 1
    assert calls == [DELETE_BUDGET] * 3, "retries must be bounded"
    assert "ebs-csi-controller disruption budget" in result.stderr


def bootstrap_commands():
    return [
        line.strip()
        for line in INSTALL_SCRIPT.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_the_bootstrap_deletes_the_budget_after_applying_the_driver():
    lines = bootstrap_commands()
    applies = [
        i
        for i, line in enumerate(lines)
        if line.startswith("kubectl apply") and "aws-ebs-csi-driver" in line
    ]
    deletes = [
        i
        for i, line in enumerate(lines)
        if "delete_ebs_controller_budget.sh" in line
    ]

    assert applies, "install_dependencies.sh no longer applies the EBS driver"
    assert deletes, "install_dependencies.sh must delete the EBS budget"
    assert max(deletes) > max(applies), (
        "the budget must be deleted after the last apply, which recreates it"
    )


def test_the_bootstrap_starts_the_worker_when_the_delete_fails():
    # Exiting would restart the container and re-run the whole bootstrap.
    lines = bootstrap_commands()
    start = next(
        i
        for i, line in enumerate(lines)
        if "delete_ebs_controller_budget.sh" in line
    )

    assert lines[start].startswith("if ! bash "), (
        "a failed delete must be handled, not left to end the script"
    )
    end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
    assert not any("exit" in line for line in lines[start:end])
    assert any(
        "python -m scripts.workers.code_upload_submission_worker" in line
        for line in lines[end:]
    )
