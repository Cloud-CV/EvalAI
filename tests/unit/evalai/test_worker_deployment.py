"""Exercise the deployment and startup guards without starting services."""

import shlex
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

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


@pytest.mark.parametrize(
    "case", ["missing", "empty", "shared", "spaces", "distinct"]
)
def test_recovery_preflight_checks_the_django_environment_without_echo(case):
    shared = str(uuid4())
    dedicated = str(uuid4())
    key = "WORKER_RECOVERY_AUTH_TOKEN"
    env = {"LAMBDA_AUTH_TOKEN": shared}
    if case != "missing":
        env[key] = {
            "empty": "",
            "shared": shared,
            "spaces": " ",
            "distinct": dedicated,
        }[case]
    path = DEPLOY.parents[2] / "docker/prod/django/check_worker_recovery.py"
    result = subprocess.run(
        [sys.executable, str(path)],
        capture_output=True,
        text=True,
        timeout=5,
        env=env,
    )
    assert (result.returncode == 0) == (case == "distinct")
    assert all(
        value not in result.stdout + result.stderr
        for value in (shared, dedicated)
    )


@pytest.mark.parametrize("valid", [False, True])
def test_django_startup_requires_separate_recovery_identity(valid, tmp_path):
    path = DEPLOY.parents[2] / "docker/prod/django/container-start.sh"
    checker = path.with_name("check_worker_recovery.py")
    copied = tmp_path / "recovery check.py"
    copied.write_text(checker.read_text())
    script = path.read_text().replace(
        "/code/docker/prod/django/check_worker_recovery.py",
        shlex.quote(str(copied)),
    )
    stub = """
python() { "$PYTHON" "$@"; }
uwsgi() { echo started; }
"""
    shared = str(uuid4())
    dedicated = str(uuid4()) if valid else shared
    result = subprocess.run(
        ["/bin/sh", "-c", stub + script],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "PYTHON": sys.executable,
            "LAMBDA_AUTH_TOKEN": shared,
            "WORKER_RECOVERY_AUTH_TOKEN": dedicated,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert (result.returncode == 0) == valid
    assert result.stdout.splitlines() == (["started"] if valid else [])
    assert all(
        value not in result.stdout + result.stderr
        for value in (shared, dedicated)
    )


@pytest.mark.parametrize(
    "fail",
    [
        "",
        "identity",
        "image-command",
        "prepare",
        "up",
        "celery",
        "live-command",
        "deploy",
    ],
)
def test_rollout_order_and_exit_status(fail, tmp_path):
    script = DEPLOY.read_text().split("<<ENDSSH\n", 1)[1]
    options = script[: script.index("cd ~/Projects/EvalAI")]
    start = script.rindex(
        "docker compose",
        0,
        script.index("pull django nodejs celery memcached"),
    )
    commands = script[start : script.index("\nENDSSH", start)].replace(
        "\\$", "$"
    )
    stub = """
exec 3>&1
docker() {
    case "$*" in
        *" django python /code/docker/prod/django/check_worker_recovery.py") step=identity ;;
        *" run --rm --no-deps django python manage.py help check_challenge_updates") step=image-command ;;
        *" exec -T django python manage.py help check_challenge_updates") step=live-command ;;
        *" manage.py migrate "*) step=migrate ;;
        *" worker_rollout prepare --commit-id $COMMIT_ID"*) step=prepare ;;
        *" up -d --force-recreate "*) step=up ;;
        *" exec -T celery "*" $COMMIT_ID"*) step=celery ;;
        *" exec -T django "*" worker_rollout deploy --commit-id $COMMIT_ID"*) step=deploy ;;
        *) return 0 ;;
    esac
    echo "$step" >&3
    [[ "$step" != "$FAIL" ]]
}
"""
    result = subprocess.run(
        ["/bin/bash", "-c", stub + options + commands],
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
    expected = [
        "identity",
        "image-command",
        "migrate",
        "prepare",
        "up",
        "celery",
        "live-command",
        "deploy",
    ]
    if fail:
        expected = expected[: expected.index(fail) + 1]
    assert result.stdout.splitlines() == expected
    assert bool(result.returncode) == bool(fail)


@pytest.mark.parametrize("revision", ["b" * 40, ""])
@pytest.mark.parametrize(
    "fail", ["", "lock", "preflight", "image", "mismatch"]
)
def test_standalone_celery_requires_current_checks(fail, revision, tmp_path):
    stub = """
flock() {
    echo called-lock
    [[ "$*" == "-n 9" && "$FAIL" != "lock" ]]
}
docker() {
    case "$*" in
        *" exec -T django python manage.py worker_rollout check-rollback") step=preflight ;;
        *" exec -T django python -c "*"EVALAI_GIT_REVISION"*) echo "$CURRENT"; return ;;
        *" run --rm --no-deps celery python -c "*" $COMMIT_ID"*) step=image ;;
        *" up -d --no-deps celery"*) step=start ;;
        *) return 2 ;;
    esac
    echo "called-$step"
    if [[ "$step" != preflight && "$COMMIT_ID" != "$CURRENT" ]]; then return 3; fi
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
        env={
            "PATH": str(tmp_path),
            "COMMIT_ID": revision,
            "CURRENT": "a" * 40
            if fail == "mismatch"
            else (revision or "c" * 40),
            "FAIL": fail,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    if fail == "mismatch" and not revision:
        # An omitted revision follows Django regardless of the registry tag.
        fail = ""
    expected = [
        "called-lock",
        "called-preflight",
        "called-image",
        "called-start",
    ]
    if fail == "mismatch":
        expected = ["called-lock", "called-preflight"]
    elif fail:
        expected = expected[: expected.index("called-" + fail) + 1]
    assert [
        line
        for line in result.stdout.splitlines()
        if line.startswith("called-")
    ] == expected
    assert bool(result.returncode) == bool(fail)


@pytest.mark.parametrize(
    "missing",
    [
        "worker_rollout.py",
        "check_worker_recovery.py",
        "check_challenge_updates.py",
    ],
)
def test_auto_deploy_refuses_legacy_target_before_checkout(missing, tmp_path):
    script = DEPLOY.read_text().split("<<ENDSSH\n", 1)[1]
    start = script.index("git fetch --quiet")
    stop = script.index("# Authenticate against", start)
    commands = script[start:stop].replace("\\$", "$")
    stub = """
set -euo pipefail
git() {
    case "$1" in
        fetch|merge-base) return 0 ;;
        rev-parse) echo "$COMMIT_ID" ;;
        cat-file) [[ "$*" != *"$MISSING"* ]] ;;
        checkout) echo checkout ;;
        log) return 0 ;;
        *) return 5 ;;
    esac
}
"""
    result = subprocess.run(
        ["/bin/bash", "-c", stub + commands],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "TARGET_ENVIRONMENT": "staging",
            "DRY_RUN_DEPLOYMENT": "false",
            "COMMIT_ID": "a" * 40,
            "MISSING": missing,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "checkout" not in result.stdout
    assert "check-rollback" in result.stderr


@pytest.mark.parametrize("fail", ["", "lock", "holds", "updates"])
def test_rollback_preflight_only_checks_running_release(fail, tmp_path):
    stub = """
flock() { echo called-lock; [[ "$*" == "-n 9" && "$FAIL" != "lock" ]]; }
docker() {
    case "$*" in
        *" exec -T django python manage.py worker_rollout check-rollback") step=holds ;;
        *" exec -T django python manage.py check_challenge_updates") step=updates ;;
        *) echo unexpected-action; return 2 ;;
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
            "check-rollback",
            "staging",
        ],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "FAIL": fail},
        capture_output=True,
        text=True,
        timeout=5,
    )
    expected = ["called-lock", "called-holds", "called-updates"]
    if fail:
        expected = expected[: expected.index("called-" + fail) + 1]
    assert "unexpected-action" not in result.stdout
    assert [
        s for s in result.stdout.splitlines() if s.startswith("called-")
    ] == expected
    assert bool(result.returncode) == bool(fail)


@pytest.mark.parametrize("ids", [["7", "18"], ["--help"], ["0"], ["7", "bad"]])
def test_rollback_forwards_only_explicit_numeric_disabled_hold_ids(
    ids, tmp_path
):
    stub = """
flock() { return 0; }
docker() {
    case "$*" in
        *"worker_rollout check-rollback --disabled-hold-id 7 --disabled-hold-id 18") echo holds ;;
        *"manage.py check_challenge_updates") echo updates ;;
        *) echo unexpected; return 2 ;;
    esac
}
"""
    command = [
        "/bin/bash",
        "-c",
        stub + DEPLOY.read_text(),
        "deploy.sh",
        "check-rollback",
        "staging",
        *ids,
    ]
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert "unexpected" not in result.stdout
    if ids == ["7", "18"]:
        assert result.returncode == 0
        assert result.stdout.splitlines()[:2] == ["holds", "updates"]
    else:
        assert result.returncode != 0
        assert "holds" not in result.stdout
        assert "updates" not in result.stdout
