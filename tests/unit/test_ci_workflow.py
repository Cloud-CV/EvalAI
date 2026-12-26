"""Guard the validation workflow and its separate coverage handoff."""

import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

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
        "images",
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
    assert "gulp production" in workflow
    assert not re.search(r"\bsecrets\s*[.\[]", workflow, re.IGNORECASE)
    assert "scripts/deployment/" not in workflow


SIGN_IN = (
    "aws-actions/configure-aws-credentials"
    "@789683517d297d8e6dae7a179e3ab5483a61a739"
)
ROLES = {
    "staging": "${{ vars.STAGING_RELEASE_ROLE_ARN }}",
    "production": "${{ vars.PRODUCTION_RELEASE_ROLE_ARN }}",
}


def _run(script, **environment):
    """Run a workflow script with a pretend aws, gh and docker."""
    stubs = """
gh() { echo "$FAKE_HEAD"; }
docker() { echo "docker $*" >> "$CALLS"; }
sleep() { :; }
aws() {
    echo "aws $*" >> "$CALLS"
    case "$*" in
        *get-caller-identity*) echo 111122223333 ;;
        *get-login-password*) echo password ;;
        *describe-images*--query*) echo "sha256:$4" ;;
        *describe-images*) [[ -n "${IMAGE_EXISTS-}" ]] ;;
        *start-execution*) echo arn:run ;;
        *"--query status"*) echo "$STATUS" ;;
        *"--query output"*) echo "$OUTPUT" ;;
        *"--query [error, cause]"*) echo "Because of this" ;;
    esac
}
"""
    with TemporaryDirectory() as tmp:
        files = {
            name: Path(tmp) / name
            for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "CALLS")
        }
        for path in files.values():
            path.touch()
        result = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-c", stubs + script],
            env={
                "PATH": "/usr/bin:/bin",
                "GITHUB_SHA": "a" * 40,
                "GITHUB_RUN_ID": "7",
                "GITHUB_RUN_ATTEMPT": "1",
                "FAKE_HEAD": "a" * 40,
                "OUTPUT": "{}",
                **{name: str(path) for name, path in files.items()},
                **environment,
            },
            capture_output=True,
            text=True,
            timeout=5,
        )
        return (
            result.returncode,
            files["GITHUB_OUTPUT"].read_text(),
            files["GITHUB_STEP_SUMMARY"].read_text(),
            files["CALLS"].read_text(),
        )


def test_only_a_successful_push_builds_and_releases():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    images = jobs["images"]
    assert images["needs"] == ["code_quality", "test_backend", "test_frontend"]
    assert images["if"] == (
        "success() && needs.code_quality.result == 'success' && "
        "needs.test_backend.result == 'success' && "
        "needs.test_frontend.result == 'success' && "
        "github.repository == 'Cloud-CV/EvalAI' && "
        "github.event_name == 'push' && "
        "github.ref_protected && !github.event.deleted && "
        "(github.ref == 'refs/heads/staging' && "
        "vars.STAGING_RELEASE_ROLE_ARN != '' || "
        "github.ref == 'refs/heads/production' && "
        "vars.PRODUCTION_RELEASE_ROLE_ARN != '')"
    )
    assert images["env"] == {"SITE": "${{ github.ref_name }}"}
    # The build runs other people's code, so it comes before the access.
    names = [step["name"] for step in images["steps"]]
    assert names == [
        "Checkout repository",
        "Build",
        "Sign in to AWS",
        "Upload",
    ]
    assert images["steps"][0]["with"]["persist-credentials"] is False
    # Each branch signs in with its own site's role.
    assert images["steps"][2]["with"]["role-to-assume"] == (
        "${{ github.ref == 'refs/heads/production' && "
        "vars.PRODUCTION_RELEASE_ROLE_ARN || vars.STAGING_RELEASE_ROLE_ARN }}"
    )
    for site, role in ROLES.items():
        start = jobs[f"start_{site}"]
        # Without its images, there is nothing to start.
        assert start["needs"] == ["images"]
        assert start["if"] == (
            f"success() && github.ref == 'refs/heads/{site}'"
        )
        # The job that starts the release has no code to run.
        (sign_in,) = [s for s in start["steps"] if "uses" in s]
        assert sign_in["uses"] == images["steps"][2]["uses"] == SIGN_IN
        assert sign_in["with"]["role-to-assume"] == role
        for job in (images, start):
            assert job["permissions"] == {
                "contents": "read",
                "id-token": "write",
            }


def test_images_are_built_from_files_that_exist():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    matrix = jobs["images"]["strategy"]["matrix"]["include"]
    root = WORKFLOW.parents[2]
    for each in matrix:
        assert (root / "docker/prod" / each["folder"] / "Dockerfile").is_file()
    assert {"backend", "frontend"} < {each["image"] for each in matrix}


def test_an_image_is_uploaded_once():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    upload = jobs["images"]["steps"][-1]["run"]
    registry = (
        "docker push --quiet 111122223333.dkr.ecr.us-east-1.amazonaws.com/"
    )

    def pushes(site, image, **environment):
        code, _, _, calls = _run(upload, SITE=site, IMAGE=image, **environment)
        assert code == 0
        return [
            line.replace(registry, "")
            for line in calls.splitlines()
            if line.startswith("docker push")
        ]

    for site in ROLES:
        backend = f"evalai-{site}-backend"
        assert pushes(site, "backend") == [f"{backend}:release-{'a' * 12}"]
        assert pushes(site, "backend", IMAGE_EXISTS="1") == []
    # Staging's workers start from latest at once. Production's do not until
    # the new release serves: deploy/production/release.yaml names that image.
    release = f"release-{'a' * 12}"
    worker = "evalai-staging-worker-py3.9"
    both = [f"{worker}:{release}", f"{worker}:latest"]
    assert pushes("staging", "worker-py3.9") == both
    assert pushes("staging", "worker-py3.9", IMAGE_EXISTS="1") == both[1:]
    assert pushes("production", "worker-py3.9") == [
        f"evalai-production-worker-py3.9:{release}"
    ]


def test_staging_starts_only_for_the_newest_commit():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    _, start, wait, visit = jobs["start_staging"]["steps"]
    code, output, _, calls = _run(start["run"])
    assert (code, output) == (0, "run=arn:run\n")
    assert (
        '--input {"turn": "on", "backend": "sha256:evalai-staging-backend", '
        '"frontend": "sha256:evalai-staging-frontend"}' in calls
    )
    assert f"--name push-{'a' * 12}-7-1" in calls
    code, output, _, calls = _run(start["run"], FAKE_HEAD="b" * 40)
    assert (code, output) == (0, "")
    assert "start-execution" not in calls
    assert wait["if"] == "steps.start.outputs.run != ''"
    assert visit["if"] == "steps.wait.outputs.on == 'true'"


def test_staging_reports_how_it_went():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    wait = jobs["start_staging"]["steps"][2]["run"]
    done = (
        '{"site":"https://staging.eval.ai","offAt":"2026-01-31T09:45:10.000Z"}'
    )
    code, output, summary, _ = _run(
        wait, RUN="arn:run", STATUS="SUCCEEDED", OUTPUT=done
    )
    assert (code, output) == (0, "on=true\n")
    assert "Staging is on until 09:45 UTC" in summary
    assert _run(wait, RUN="arn:run", STATUS="ABORTED")[:2] == (0, "")
    for status in ("FAILED", "TIMED_OUT"):
        code, output, summary, _ = _run(wait, RUN="arn:run", STATUS=status)
        assert (code, output) == (1, "")
        assert "Because of this" in summary


def test_the_staging_timer():
    config = yaml.safe_load(
        WORKFLOW.with_name("staging-timer.yml").read_text()
    )
    assert set(config["on"]) == {"workflow_dispatch"}
    job = config["jobs"]["set_timer"]
    assert "github.ref == 'refs/heads/master'" in job["if"]
    sign_in, tell = job["steps"]
    assert sign_in["uses"] == SIGN_IN
    assert sign_in["with"]["role-to-assume"] == (
        "${{ vars.STAGING_TIMER_ROLE_ARN }}"
    )
    longer, off = config["on"]["workflow_dispatch"]["inputs"]["action"][
        "options"
    ]
    done = '{"offAt":"2026-01-31T10:45:10.000Z"}'
    code, _, summary, calls = _run(
        tell["run"], ACTION=longer, STATUS="SUCCEEDED", OUTPUT=done
    )
    assert code == 0 and "until 10:45 UTC" in summary
    assert '--input {"turn": "later"}' in calls
    # AWS answers with nothing when staging is off.
    assert _run(tell["run"], ACTION=longer, STATUS="SUCCEEDED")[0] == 1
    code, _, summary, calls = _run(tell["run"], ACTION=off)
    assert code == 0 and "turning off" in summary
    assert '--input {"turn": "off"}' in calls


def test_production_releases_only_the_newest_commit():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    _, start, wait, visit = jobs["start_production"]["steps"]
    code, output, _, calls = _run(start["run"])
    assert (code, output) == (0, "run=arn:run\n")
    assert "stateMachine:evalai-production-release " in calls
    assert f'--input {{"release": "release-{"a" * 12}"}}' in calls
    assert f"--name push-{'a' * 12}-7-1" in calls
    code, output, _, calls = _run(start["run"], FAKE_HEAD="b" * 40)
    assert (code, output) == (0, "")
    assert "start-execution" not in calls
    assert wait["if"] == "steps.start.outputs.run != ''"
    assert visit["if"] == "steps.wait.outputs.live == 'true'"


def test_production_reports_how_it_went():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    wait = jobs["start_production"]["steps"][2]["run"]
    code, output, summary, _ = _run(wait, RUN="arn:run", STATUS="SUCCEEDED")
    assert (code, output) == (0, "live=true\n")
    assert f"https://eval.ai runs release-{'a' * 12}" in summary
    # Nothing takes over a production release, so a stopped one is a failure.
    for status in ("FAILED", "TIMED_OUT", "ABORTED"):
        code, output, summary, _ = _run(wait, RUN="arn:run", STATUS=status)
        assert (code, output) == (1, "")
        assert "Because of this" in summary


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
    outputs = [line for line in script.splitlines() if "GITHUB_OUTPUT" in line]
    assert outputs == ['echo "ready=$ready" >> "$GITHUB_OUTPUT"']
    # Every job is either a check that must have passed, or part of a release.
    release = re.compile(re.search(r'test\("(.+?)"\)', script)[1])
    for key, job in yaml.safe_load(WORKFLOW.read_text())["jobs"].items():
        is_check = f'["{job["name"]}", "success"]' in script
        assert is_check != bool(release.search(job["name"])), key
    upload = jobs["upload_coverage"]
    assert upload["needs"] == "check_release_failure"
    assert " ".join(upload["if"].split()) == (
        "${{ !cancelled() && "
        "(github.event.workflow_run.conclusion == 'success' || "
        "(needs.check_release_failure.result == 'success' && "
        "needs.check_release_failure.outputs.ready == 'true')) }}"
    )
