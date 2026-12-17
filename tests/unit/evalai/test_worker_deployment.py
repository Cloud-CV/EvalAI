"""Run only the Compose portion of the SSH script, with no external binaries."""

import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[3] / "scripts/deployment/deploy.sh"


@pytest.mark.parametrize("fail", ["", "prepare", "up", "celery", "deploy"])
def test_rollout_order_and_exit_status(fail, tmp_path):
    script = DEPLOY.read_text()
    start = script.rindex(
        "docker compose",
        0,
        script.index("pull django nodejs celery memcached"),
    )
    commands = script[start : script.index("\nENDSSH", start)].replace(
        "\\$", "$"
    )
    stub = """
set -euo pipefail
docker() {
    case "$*" in
        *" manage.py migrate "*) step=migrate ;;
        *" worker_rollout prepare --commit-id $COMMIT_ID"*) step=prepare ;;
        *" up -d --force-recreate "*) step=up ;;
        *" exec -T celery "*" $COMMIT_ID"*) step=celery ;;
        *" exec -T django "*" worker_rollout deploy --commit-id $COMMIT_ID"*) step=deploy ;;
        *) return 0 ;;
    esac
    echo "$step"
    [[ "$step" != "$FAIL" ]]
}
"""
    result = subprocess.run(
        ["/bin/bash", "-c", stub + commands],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "TARGET_ENVIRONMENT": "test",
            "COMMIT_ID": "a" * 40,
            "FAIL": fail,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    expected = ["migrate", "prepare", "up", "celery", "deploy"]
    if fail:
        expected = expected[: expected.index(fail) + 1]
    assert result.stdout.splitlines() == expected
    assert bool(result.returncode) == bool(fail)
