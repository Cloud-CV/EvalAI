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
        "staging_images",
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
    production_secret = "${{ secrets.PRODUCTION_PIPELINE_NAME }}"
    assert workflow.count(production_secret) == 1
    assert config["jobs"]["start_production"]["env"] == {
        "PRODUCTION_PIPELINE_NAME": production_secret
    }
    remaining = workflow.replace(production_secret, "")
    assert "gulp production" in workflow
    assert not re.search(r"\bsecrets\s*[.\[]", remaining, re.IGNORECASE)
    assert "scripts/deployment/" not in workflow


def _assert_dispatch_behavior(guard, dispatch, record, branch):
    # Run with synthetic inputs and no inherited credentials or CLI binaries.
    assert dispatch["id"] == "dispatch"
    assert record["if"] == "steps.dispatch.outputs.execution_id != ''"
    assert record["env"] == {
        "EXECUTION_ID": "${{ steps.dispatch.outputs.execution_id }}"
    }
    stubs = """
gh() {
    [[ "$*" == "api repos/Cloud-CV/EvalAI/git/ref/heads/$BRANCH --jq .object.sha" ]] || return 1
    echo "$FAKE_HEAD"
}
aws() {
    echo called >> "$CALLS"
    echo "$FAKE_ID"
    return "$FAKE_STATUS"
}
readonly -f gh aws
"""
    revision = "a" * 40
    moved = "b" * 40
    valid = "00000000-1234-4321-9876-123456789abc"

    def run(step, head, execution=valid, status=0, fails=False):
        assert "uses" not in step
        with TemporaryDirectory() as tmp:
            output, calls, summary = [
                Path(tmp) / name for name in ("output", "calls", "summary")
            ]
            for path in (output, calls, summary):
                path.touch()
            result = subprocess.run(
                [
                    "/bin/bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    stubs + step["run"],
                ],
                cwd=tmp,
                env={
                    "PATH": "/nonexistent",
                    "BRANCH": branch,
                    "FAKE_HEAD": head,
                    "FAKE_ID": execution,
                    "FAKE_STATUS": str(status),
                    "CALLS": str(calls),
                    "EXECUTION_ID": execution,
                    "GITHUB_SHA": revision,
                    "GITHUB_OUTPUT": str(output),
                    "GITHUB_STEP_SUMMARY": str(summary),
                    "ROLE_ARN": (
                        "arn:aws:iam::000000000000:role/"
                        f"evalai-{branch}-github-start"
                    ),
                    f"{branch.upper()}_PIPELINE_NAME": f"evalai-{branch}",
                },
                capture_output=True,
                timeout=5,
            )
            assert (result.returncode != 0) == fails
            called = step is dispatch and head == revision
            assert calls.read_text().splitlines() == (
                ["called"] if called else []
            )
            if step is record:
                assert execution in summary.read_text()
                assert revision in summary.read_text()
            else:
                assert not summary.read_text()
            return output.read_text().splitlines()

    assert run(guard, revision) == ["current=true"]
    assert run(guard, moved) == []
    assert run(dispatch, moved) == []
    assert run(dispatch, revision) == [f"execution_id={valid}"]
    assert run(dispatch, revision, status=1, fails=True) == []
    for malformed in ("", "None", "garbage", valid + "\nother=bad"):
        assert run(dispatch, revision, malformed, fails=True) == []
    assert run(record, revision) == []


SIGN_IN = (
    "aws-actions/configure-aws-credentials"
    "@789683517d297d8e6dae7a179e3ab5483a61a739"
)
ROLE = "${{ vars.STAGING_RELEASE_ROLE_ARN }}"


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


def test_only_a_successful_staging_push_builds_and_releases():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    images, start = jobs["staging_images"], jobs["start_staging"]
    assert images["needs"] == ["code_quality", "test_backend", "test_frontend"]
    assert images["if"] == (
        "success() && needs.code_quality.result == 'success' && "
        "needs.test_backend.result == 'success' && "
        "needs.test_frontend.result == 'success' && "
        "github.repository == 'Cloud-CV/EvalAI' && "
        "github.event_name == 'push' && github.ref == 'refs/heads/staging' && "
        "github.ref_protected && !github.event.deleted && "
        "vars.STAGING_RELEASE_ROLE_ARN != ''"
    )
    # Without its images, or after a skipped job, there is nothing to start.
    assert start["needs"] == ["staging_images"]
    assert "if" not in start
    for job in (images, start):
        assert job["permissions"] == {"contents": "read", "id-token": "write"}
        (sign_in,) = [s for s in job["steps"] if s.get("uses") == SIGN_IN]
        assert sign_in["with"]["role-to-assume"] == ROLE
    # The build runs other people's code, so it comes before the access.
    names = [step["name"] for step in images["steps"]]
    assert names == [
        "Checkout repository",
        "Build",
        "Sign in to AWS",
        "Upload",
    ]
    assert images["steps"][0]["with"]["persist-credentials"] is False
    # The job that starts the release has no code to run.
    assert [s["uses"] for s in start["steps"] if "uses" in s] == [SIGN_IN]


def test_staging_images_are_built_from_files_that_exist():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    matrix = jobs["staging_images"]["strategy"]["matrix"]["include"]
    root = WORKFLOW.parents[2]
    for each in matrix:
        assert (root / "docker/prod" / each["folder"] / "Dockerfile").is_file()
    assert {"backend", "frontend"} < {each["image"] for each in matrix}


def test_an_image_is_uploaded_once_and_workers_also_become_latest():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    upload = jobs["staging_images"]["steps"][-1]["run"]
    registry = "111122223333.dkr.ecr.us-east-1.amazonaws.com/evalai-staging-"
    release = f"docker push --quiet {registry}%s:release-{'a' * 12}"
    latest = f"docker push --quiet {registry}%s:latest"

    def pushes(**environment):
        code, _, _, calls = _run(upload, **environment)
        assert code == 0
        return [x for x in calls.splitlines() if x.startswith("docker push")]

    assert pushes(IMAGE="backend") == [release % "backend"]
    assert pushes(IMAGE="backend", IMAGE_EXISTS="1") == []
    worker = "worker-py3.9"
    assert pushes(IMAGE=worker) == [release % worker, latest % worker]
    assert pushes(IMAGE=worker, IMAGE_EXISTS="1") == [latest % worker]


def test_the_release_starts_only_for_the_newest_commit():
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


def test_the_release_reports_how_it_went():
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
    guard, auth, dispatch, record = job["steps"]
    assert guard["id"] == "guard"
    assert (
        '"$PRODUCTION_PIPELINE_NAME" =~ ^[a-zA-Z0-9.@_-]{1,100}$'
        in guard["run"]
    )
    assert "role/evalai-production-github-start$" in guard["run"]
    _assert_dispatch_behavior(guard, dispatch, record, "production")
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
