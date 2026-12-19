"""Guard the validation workflow and its separate coverage handoff."""

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci-cd.yml"


def test_ci_validates_all_pull_requests_without_deploying():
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
    }
    assert config["permissions"] == {"contents": "read"}
    for job in config["jobs"].values():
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
