"""Guard the validation workflow and its separate coverage handoff."""

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci-cd.yml"


def test_validation_jobs_have_no_deployment_access():
    workflow = WORKFLOW.read_text()
    config = yaml.safe_load(workflow)
    assert config["on"] == {
        "push": {"branches": ["staging"]},
        "pull_request": None,
    }
    assert set(config["jobs"]) == {
        "code_quality",
        "test_backend",
        "test_frontend",
        "start_staging",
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
    assert not re.search(r"\bsecrets\s*[.\[]", workflow, re.IGNORECASE)
    assert "scripts/deployment/" not in workflow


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
    assert "role/evalai-staging-github-start$" in guard["run"]
    for step in (guard, dispatch):
        assert "uses" not in step
        assert "git/ref/heads/staging" in step["run"]
        assert 'if [[ "$head_sha" != "$GITHUB_SHA" ]]' in step["run"]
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
    assert "--name evalai-staging " in dispatch["run"]
    command = dispatch["run"]
    assert "revisionType=COMMIT_ID,revisionValue=${GITHUB_SHA}" in command
    assert '--client-request-token "staging-${GITHUB_SHA}"' in command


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
