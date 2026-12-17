import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

WORKER_DOCKERFILES = [
    ("docker/prod/worker_py3_7/Dockerfile", "worker_py3_7.txt"),
    ("docker/prod/worker_py3_8/Dockerfile", "worker_py3_8.txt"),
    ("docker/prod/worker_py3_9/Dockerfile", "worker_py3_9.txt"),
    ("docker/dev/worker_py3_7/Dockerfile", "worker_py3_7.txt"),
    ("docker/dev/worker_py3_8/Dockerfile", "worker_py3_8.txt"),
    ("docker/dev/worker_py3_9/Dockerfile", "worker_py3_9.txt"),
]


@pytest.mark.parametrize(
    "dockerfile_path,requirements_name", WORKER_DOCKERFILES
)
def test_worker_dockerfile_sets_pip_constraint(
    dockerfile_path, requirements_name
):
    content = (REPO_ROOT / dockerfile_path).read_text()
    # Only the final runtime stage reaches the running worker; a builder-only
    # ENV would not.
    runtime_stage = re.split(r"(?mi)^FROM\s+", content)[-1]
    expected = f"/code/requirements/{requirements_name}"
    # Match real ENV assignments (ENV on the first line, backslash-continued
    # for the second) rather than a bare substring that could sit in a comment.
    for variable in ("PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT"):
        pattern = (
            rf"(?m)^\s*(?:ENV\s+)?{variable}"
            rf"={re.escape(expected)}(?:\s|\\|$)"
        )
        assert re.search(pattern, runtime_stage), (
            f"{dockerfile_path} must set {variable} to {expected}"
        )


@pytest.mark.parametrize(
    "dockerfile_path,requirements_name", WORKER_DOCKERFILES
)
def test_pip_constraint_points_at_runtime_stage_requirements(
    dockerfile_path, requirements_name
):
    # The constraints file must be present in the final runtime stage.
    content = (REPO_ROOT / dockerfile_path).read_text()
    runtime_stage = re.split(r"(?mi)^FROM\s+", content)[-1]
    assert re.search(
        r"(?m)^COPY\s+(?:\.\s+/code/|requirements/\s+/code/requirements/)(?:\s|$)",
        runtime_stage,
    ), f"{dockerfile_path} must copy requirements/ into /code"


@pytest.mark.parametrize(
    "dockerfile_path",
    [path for path, _ in WORKER_DOCKERFILES if path.startswith("docker/prod/")]
    + ["docker/prod/code-upload-worker/Dockerfile"],
)
def test_worker_images_do_not_copy_deployment_files(dockerfile_path):
    content = (REPO_ROOT / dockerfile_path).read_text()
    assert not re.search(
        r"(?mi)^(?:COPY|ADD)\s+(?:\.|docker|ssl)/?\s", content
    )
    if "code-upload-worker" not in dockerfile_path:
        assert "COPY scripts/workers/*.py /code/scripts/workers/" in content
        assert "RUN test -x /usr/bin/setpriv" in content
