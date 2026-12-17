"""Run only the Compose portion of the SSH script, with no external binaries."""

import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[3] / "scripts/deployment/deploy.sh"


@pytest.mark.parametrize("stage", ["staging", "production"])
def test_recovery_identity_is_scoped_to_django(stage):
    path = DEPLOY.parents[2] / f"docker-compose-{stage}.yml"
    services = yaml.safe_load(path.read_text())["services"]
    key = "WORKER_RECOVERY_AUTH_TOKEN"
    django = services.pop("django")
    assert (
        django["environment"][key] == "${" + stage.upper() + "_" + key + ":-}"
    )
    assert key not in str(services)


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


@pytest.mark.parametrize("fail", ["", "preflight", "image"])
def test_standalone_celery_requires_current_checks(fail, tmp_path):
    stub = """
docker() {
    case "$*" in
        *" exec -T django "*" worker_rollout check-rollback --commit-id $COMMIT_ID"*) step=preflight ;;
        *" run --rm --no-deps celery python -c "*" $COMMIT_ID"*) step=image ;;
        *" up -d celery"*) step=start ;;
        *) return 2 ;;
    esac
    echo "called-$step"
    [[ "$step" != "$FAIL" ]]
}
"""
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            stub + DEPLOY.read_text(),
            "deploy.sh",
            "deploy-celery",
            "staging",
        ],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "COMMIT_ID": "b" * 40, "FAIL": fail},
        capture_output=True,
        text=True,
        timeout=5,
    )
    expected = ["called-preflight", "called-image", "called-start"]
    if fail:
        expected = expected[: expected.index("called-" + fail) + 1]
    assert [
        line
        for line in result.stdout.splitlines()
        if line.startswith("called-")
    ] == expected
    assert bool(result.returncode) == bool(fail)
