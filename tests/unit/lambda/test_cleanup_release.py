"""Exercise release ordering with an offline AWS CLI double."""

import importlib
import io
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

import jmespath
import pytest
import yaml

release = importlib.import_module("scripts.lambda.release_challenge_cleanup")


def test_staging_workflow_validates_without_deploying():
    root = Path(release.__file__).resolve().parents[2]
    workflow = (root / ".github/workflows/ci-cd.yml").read_text()
    config = yaml.safe_load(workflow)
    assert config["on"] == {
        "push": {"branches": ["staging"]},
        "pull_request": {"branches": ["staging"]},
    }
    assert set(config["jobs"]) == {
        "code_quality",
        "test_backend",
        "test_frontend",
    }
    assert config["permissions"] == {"contents": "read"}
    for job in config["jobs"].values():
        assert job["permissions"] == {"contents": "read"}
        assert "environment" not in job
        assert job["steps"][0]["with"]["persist-credentials"] is False
    assert "secrets." not in workflow
    assert "scripts/deployment/" not in workflow


def test_cleanup_precedes_ssh_and_packages_the_expected_handler():
    root = Path(release.__file__).resolve().parents[2]
    script = (root / "scripts/deployment/deploy.sh").read_text()
    assert (
        script.index("perform_auto_deploy()")
        < script.index("python3 ./scripts/lambda/release_challenge_cleanup.py")
        < script.index("<<ENDSSH")
    )
    with ZipFile(io.BytesIO(release.package())) as archive:
        assert archive.namelist() == ["challenge_cleanup_lambda.py"]
        assert (
            archive.read("challenge_cleanup_lambda.py")
            == Path(release.__file__)
            .with_name("challenge_cleanup_lambda.py")
            .read_bytes()
        )
    assert release.package() == release.package()
    query = jmespath.compile(release.CONFIG)
    # Only a boolean readiness result may leave the CLI for these fields.
    fields = dict.fromkeys(
        [
            "LAMBDA_AUTH_TOKEN",
            "EVENTBRIDGE_SCHEDULER_ROLE_ARN",
            "EVALAI_API_SERVER",
        ],
        True,
    )
    env = {"Environment": {"Variables": fields}}
    assert query.search(env)["ready"] is True
    assert query.search({})["ready"] is False
    for name in fields:
        with patch.dict(fields, {name: ""}):
            assert query.search(env)["ready"] is False


@pytest.mark.parametrize("failure", ["", "mismatch", "provider"])
def test_release_stops_before_ssh_on_a_failed_cutover(failure, tmp_path):
    root = Path(release.__file__).resolve().parents[2]
    deploy = (root / "scripts/deployment/deploy.sh").read_text()
    block = deploy[
        deploy.index('    if [[ "${GITHUB_ACTIONS') : deploy.index(
            "    # The instance ID"
        )
    ]
    stub = """
set -euo pipefail
git() { echo "$BUILD"; }
python3() {
    [[ "$*" == ./scripts/lambda/release_challenge_cleanup.py ]]
    [[ "$DEPLOYMENT_BRANCH_NAME" == staging && "$DRY_RUN_DEPLOYMENT" == true ]]
    echo preflight
    [[ "$FAILURE" != provider ]]
}
"""
    result = subprocess.run(
        ["/bin/bash", "-c", stub + block + "\necho deploy\n"],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "GITHUB_ACTIONS": "true",
            "BUILD": "a" * 40,
            "COMMIT_ID": ("b" if failure == "mismatch" else "a") * 40,
            "target_environment": "staging",
            "dry_run_deployment": "true",
            "FAILURE": failure,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert bool(result.returncode) == bool(failure)
    assert ("preflight" in result.stdout) == (failure != "mismatch")
    assert ("deploy" in result.stdout) == (not failure)


def test_cli_is_noninteractive_and_keeps_output_private():
    with patch.object(release.subprocess, "run") as command:
        command.return_value.stdout = b"[]"
        assert release.aws("region", "scheduler", "list-schedules") == []
        assert command.call_args.kwargs["capture_output"]
        assert command.call_args.kwargs["check"]
        assert "--no-cli-pager" in command.call_args.args[0]
        command.return_value.stdout = b""
        assert release.aws("region", "lambda", "wait") is None


@pytest.fixture
def provider():
    arn = "arn:aws:lambda:region:example:function:evalai-staging-challenge-cleanup"
    config = {
        "arn": arn,
        "stage": "staging",
        "target": arn,
        "ready": True,
        "handler": "challenge_cleanup_lambda.handler",
        "state": "Active",
        "update": "Successful",
        "revision": "before",
        "digest": "old",
        "timeout": 3,
        "modified": "2021-01-01T00:00:00.000+0000",
    }
    targets = [arn]
    events = []

    def aws(region, service, action, *args):
        events.append(action)
        assert region == "region"
        if action == "get-function-configuration":
            return config.copy()
        if action == "list-schedules":
            raw = {
                "Schedules": [
                    {"Target": {"Arn": target}} for target in targets
                ]
            }
            return jmespath.search(args[args.index("--query") + 1], raw)
        if action == "update-function-code":
            assert args[args.index("--revision-id") + 1] == "before"
            path = args[args.index("--zip-file") + 1].split("fileb://")[1]
            assert Path(path).read_bytes() == release.package()
            config["digest"] = release.digest(release.package())
            config["revision"] = "after"
            return "after"
        assert action == "wait"
        # Use GetFunctionConfiguration, without requesting the code download.
        assert args[0] == "function-updated"

    with patch.object(release, "aws", side_effect=aws), patch.object(
        release.time,
        "sleep",
        side_effect=lambda n: events.append(("drain", n)),
    ):
        yield config, targets, events


def run_release(dry=False):
    release.deploy("staging", "region", "example", dry_run=dry)


def test_code_only_cutover_waits_for_old_invocations_and_rechecks(provider):
    config, targets, events = provider
    run_release()
    assert events == [
        "get-function-configuration",
        "list-schedules",
        "update-function-code",
        "wait",
        "get-function-configuration",
        ("drain", config["timeout"]),
        "get-function-configuration",
        "list-schedules",
    ]
    events.clear()
    run_release()
    assert "update-function-code" not in events


def test_dry_run_never_changes_the_function(provider):
    run_release(dry=True)
    assert provider[2] == ["get-function-configuration", "list-schedules"]


@pytest.mark.parametrize(
    "change",
    ["stage", "target", "state", "ready", "alias", "handler", "update"],
)
def test_mismatched_settings_or_scheduled_versions_stop_release(
    provider, change
):
    config, targets, events = provider
    if change == "alias":
        targets.append(config["arn"] + ":legacy")
    else:
        config[change] = False
    with pytest.raises(RuntimeError):
        run_release()
    assert "update-function-code" not in events


def test_unexpected_revision_after_update_aborts_release(provider):
    config, targets, events = provider
    with patch.object(
        release.time,
        "sleep",
        side_effect=lambda _: config.update(revision="different"),
    ):
        with pytest.raises(RuntimeError):
            run_release()
    assert "update-function-code" in events


def test_provider_error_is_not_printed(capsys, monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_BRANCH_NAME", "staging")
    monkeypatch.setenv("AWS_REGION", "region")
    monkeypatch.setenv("AWS_ACCOUNT_ID", "example")
    monkeypatch.setenv("DRY_RUN_DEPLOYMENT", "false")
    monkeypatch.setattr(
        release,
        "aws",
        Mock(side_effect=RuntimeError("private provider response")),
    )
    with pytest.raises(SystemExit) as stopped:
        release.main()
    assert "private provider response" not in str(stopped.value)
    output = capsys.readouterr()
    assert "private provider response" not in output.out + output.err
