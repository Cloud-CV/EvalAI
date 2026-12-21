"""Guard the validation workflow and its separate coverage handoff."""

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci-cd.yml"


def test_validation_jobs_have_no_deployment_access():
    workflow = WORKFLOW.read_text()
    config = yaml.safe_load(workflow)
    assert config["on"] == {
        "push": {"branches": ["staging", "production"]},
        "pull_request": None,
    }
    assert set(config["jobs"]) == {
        "code_quality",
        "test_backend",
        "test_frontend",
        "start_staging",
        "start_production",
    }
    assert config["permissions"] == {"contents": "read"}
    for name in ("code_quality", "test_backend", "test_frontend"):
        job = config["jobs"][name]
        assert job["permissions"] == {"contents": "read"}
        assert "environment" not in job
        checkouts = [
            step
            for step in job["steps"]
            if step.get("uses", "").startswith("actions/checkout@")
        ]
        assert checkouts
        for checkout in checkouts:
            assert checkout["with"]["persist-credentials"] is False
    secret = "${{ secrets.STAGING_PIPELINE_NAME }}"
    assert workflow.count(secret) == 1
    assert config["jobs"]["start_staging"]["env"] == {
        "STAGING_PIPELINE_NAME": secret
    }
    production_secret = "${{ secrets.PRODUCTION_PIPELINE_NAME }}"
    assert workflow.count(production_secret) == 1
    assert config["jobs"]["start_production"]["env"] == {
        "PRODUCTION_PIPELINE_NAME": production_secret
    }
    remaining = workflow.replace(secret, "").replace(production_secret, "")
    assert "gulp production" in workflow
    assert not re.search(r"\bsecrets\s*[.\[]", remaining, re.IGNORECASE)
    assert "scripts/deployment/" not in workflow


def _assert_superseded_revision_exits(guard, dispatch, branch):
    for step, action in (
        (guard, 'echo "current=true" >> "$GITHUB_OUTPUT"'),
        (dispatch, "aws codepipeline start-pipeline-execution"),
    ):
        assert "uses" not in step
        script = step["run"]
        lookup = f"gh api repos/Cloud-CV/EvalAI/git/ref/heads/{branch} "
        assert script.count(lookup) == 1
        assert script.count(action) == 1
        before = script.partition(action)[0]
        prefix, check, body = before.partition(
            'if [[ "$head_sha" != "$GITHUB_SHA" ]]; then'
        )
        assert check and lookup in prefix
        block, end, _ = body.partition("\nfi\n")
        assert end and block.rpartition("\n")[2].strip() == "exit 0"


def test_only_a_successful_staging_push_can_request_a_release():
    workflow = WORKFLOW.read_text()
    job = yaml.safe_load(workflow)["jobs"]["start_staging"]
    assert job["needs"] == ["code_quality", "test_backend", "test_frontend"]
    assert job["if"] == (
        "success() && needs.code_quality.result == 'success' && "
        "needs.test_backend.result == 'success' && "
        "needs.test_frontend.result == 'success' && "
        "github.repository == 'Cloud-CV/EvalAI' && "
        "github.event_name == 'push' && github.ref == 'refs/heads/staging' && "
        "github.ref_protected && !github.event.deleted && "
        "vars.STAGING_PIPELINE_ROLE_ARN != ''"
    )
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert "environment" not in job
    assert job["runs-on"] == "ubuntu-24.04"
    guard, auth, dispatch = job["steps"]
    assert guard["id"] == "guard"
    assert (
        '"$STAGING_PIPELINE_NAME" =~ ^[a-zA-Z0-9.@_-]{1,100}$' in guard["run"]
    )
    assert "role/evalai-staging-github-start$" in guard["run"]
    _assert_superseded_revision_exits(guard, dispatch, "staging")
    for step in (auth, dispatch):
        assert step["if"] == "steps.guard.outputs.current == 'true'"
    assert re.fullmatch(
        r"aws-actions/configure-aws-credentials@[0-9a-f]{40}", auth["uses"]
    )
    role = "${{ vars.STAGING_PIPELINE_ROLE_ARN }}"
    assert auth["with"]["role-to-assume"] == role
    assert auth["with"]["role-duration-seconds"] == 900
    assert auth["with"]["aws-region"] == "us-east-1"
    assert "aws codepipeline start-pipeline-execution" in dispatch["run"]
    assert '--name="$STAGING_PIPELINE_NAME"' in dispatch["run"]
    command = dispatch["run"]
    assert "revisionType=COMMIT_ID,revisionValue=${GITHUB_SHA}" in command
    assert '--client-request-token "staging-${GITHUB_SHA}"' in command


def test_only_a_successful_production_push_can_request_a_release():
    workflow = WORKFLOW.read_text()
    job = yaml.safe_load(workflow)["jobs"]["start_production"]
    assert job["needs"] == ["code_quality", "test_backend", "test_frontend"]
    assert job["if"] == (
        "success() && needs.code_quality.result == 'success' && "
        "needs.test_backend.result == 'success' && "
        "needs.test_frontend.result == 'success' && "
        "github.repository == 'Cloud-CV/EvalAI' && "
        "github.event_name == 'push' && github.ref == 'refs/heads/production' && "
        "github.ref_protected && !github.event.deleted && "
        "vars.PRODUCTION_PIPELINE_ROLE_ARN != ''"
    )
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert "environment" not in job
    assert job["runs-on"] == "ubuntu-24.04"
    guard, auth, dispatch = job["steps"]
    assert guard["id"] == "guard"
    assert (
        '"$PRODUCTION_PIPELINE_NAME" =~ ^[a-zA-Z0-9.@_-]{1,100}$'
        in guard["run"]
    )
    assert "role/evalai-production-github-start$" in guard["run"]
    _assert_superseded_revision_exits(guard, dispatch, "production")
    for step in (auth, dispatch):
        assert step["if"] == "steps.guard.outputs.current == 'true'"
    assert re.fullmatch(
        r"aws-actions/configure-aws-credentials@[0-9a-f]{40}", auth["uses"]
    )
    role = "${{ vars.PRODUCTION_PIPELINE_ROLE_ARN }}"
    assert auth["with"]["role-to-assume"] == role
    assert auth["with"]["role-duration-seconds"] == 900
    assert auth["with"]["aws-region"] == "us-east-1"
    assert "aws codepipeline start-pipeline-execution" in dispatch["run"]
    assert '--name="$PRODUCTION_PIPELINE_NAME"' in dispatch["run"]
    command = dispatch["run"]
    assert "revisionType=COMMIT_ID,revisionValue=${GITHUB_SHA}" in command
    assert '--client-request-token "production-${GITHUB_SHA}"' in command


def test_ci_provides_the_artifacts_expected_by_coverage():
    config = yaml.safe_load(WORKFLOW.read_text())
    assert config["name"] == "ci-cd"
    artifacts = {
        step["with"]["name"]
        for job in config["jobs"].values()
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    }
    expected = {"pr-metadata", "ci-backend-reports", "ci-frontend-reports"}
    assert expected <= artifacts


def test_coverage_survives_only_a_release_request_failure():
    coverage = WORKFLOW.with_name("upload-coverage.yml")
    jobs = yaml.safe_load(coverage.read_text())["jobs"]
    check = jobs["check_release_failure"]
    assert check["permissions"] == {"actions": "read"}
    assert check["if"] == (
        "github.event.workflow_run.conclusion == 'failure' && "
        "github.event.workflow_run.event == 'push' && "
        "(github.event.workflow_run.head_branch == 'staging' || "
        "github.event.workflow_run.head_branch == 'production') && "
        "github.event.workflow_run.head_repository.full_name "
        "== github.repository && "
        "github.event.workflow_run.path == '.github/workflows/ci-cd.yml'"
    )
    (verify,) = check["steps"]
    assert "uses" not in verify
    assert "secrets" not in str(check)
    script = verify["run"]
    assert "/actions/runs/${RUN_ID}/jobs?filter=latest" in script
    assert ".head_sha == $sha" in script
    assert ".run_id == $run" in script
    assert ".total_count == 5" in script
    for key, job in yaml.safe_load(WORKFLOW.read_text())["jobs"].items():
        if key.startswith("start_"):
            branch = key.split("_")[1]
            expected = (
                f'(if $branch == "{branch}" then "failure" else "skipped" end)'
            )
        else:
            expected = '"success"'
        assert f'["{job["name"]}", {expected}]' in script
    upload = jobs["upload_coverage"]
    assert upload["needs"] == "check_release_failure"
    assert " ".join(upload["if"].split()) == (
        "${{ !cancelled() && "
        "(github.event.workflow_run.conclusion == 'success' || "
        "(needs.check_release_failure.result == 'success' && "
        "needs.check_release_failure.outputs.ready == 'true')) }}"
    )
