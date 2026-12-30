from __future__ import (
    absolute_import,
    division,
    print_function,
    unicode_literals,
)

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import zipfile
from contextlib import contextmanager
from os.path import join
from threading import current_thread, main_thread
from time import monotonic
from typing import List, Optional, Set

import django
import requests
import yaml

from evalai.worker_logs import WorkerLogRedactor, configure_worker_logging
from scripts.workers.evaluator import ChallengeEvaluator

if __name__ == "__main__":
    configure_worker_logging()

# fmt: off
django.setup()  # isort:skip noqa:E402
# fmt: on

from base.utils import get_or_create_sqs_queue  # noqa:E402
from challenges.aws_utils import trigger_eks_node_autoscale  # noqa:E402
from challenges.endpoint_eval_config import (  # noqa:E402
    validate_endpoint_eval_config,
)
from challenges.models import (  # noqa:E402
    Challenge,
    ChallengePhaseSplit,
    LeaderboardData,
)
from django.conf import settings  # noqa:E402
from django.core.files.base import ContentFile  # noqa:E402
from django.utils import timezone  # noqa:E402
from jobs.annotations import (  # noqa:E402
    worker_annotation_url,
    worker_file_url,
)
from jobs.endpoint_credentials import (  # noqa:E402
    load_endpoint_credential,
    purge_endpoint_credential,
    redactor_for_api_key,
)
from jobs.evaluation import (  # noqa:E402
    begin_remote_handoff,
    check_evaluation_owner,
    evaluation_is_current,
    evaluation_lock,
    record_remote_handoff,
)
from jobs.models import (  # noqa:E402
    TERMINAL_SUBMISSION_STATUSES,
    Submission,
)
from jobs.s3_retention import (  # noqa:E402
    attach_artifact_retention_tags,
    enqueue_submission_artifact_retention_tagging,
    log_submission_artifact_upload_context,
)
from jobs.serializers import SubmissionSerializer  # noqa:E402

from scripts.workers.endpoint_runner import (  # noqa:E402
    run_endpoint_rollout,
)

# all challenge and submission will be stored in temp directory
BASE_TEMP_DIR = tempfile.mkdtemp(prefix="tmp")
COMPUTE_DIRECTORY_PATH = join(BASE_TEMP_DIR, "compute")

formatter = logging.Formatter(
    "[%(asctime)s] %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
)

handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(formatter)

logger = logging.getLogger(__name__)
logger.addHandler(handler)
logger.setLevel(logging.INFO)


LIMIT_CONCURRENT_SUBMISSION_PROCESSING = os.environ.get(
    "LIMIT_CONCURRENT_SUBMISSION_PROCESSING"
)
DJANGO_SETTINGS_MODULE = os.environ.get(
    "DJANGO_SETTINGS_MODULE", "settings.dev"
)

CHALLENGE_DATA_BASE_DIR = join(COMPUTE_DIRECTORY_PATH, "challenge_data")
SUBMISSION_DATA_BASE_DIR = join(COMPUTE_DIRECTORY_PATH, "submission_files")
CHALLENGE_DATA_DIR = join(CHALLENGE_DATA_BASE_DIR, "challenge_{challenge_id}")
PHASE_DATA_BASE_DIR = join(CHALLENGE_DATA_DIR, "phase_data")
PHASE_DATA_DIR = join(PHASE_DATA_BASE_DIR, "phase_{phase_id}")
PHASE_ANNOTATION_FILE_PATH = join(PHASE_DATA_DIR, "{annotation_file}")
SUBMISSION_DATA_DIR = join(
    SUBMISSION_DATA_BASE_DIR, "submission_{submission_id}"
)
SUBMISSION_INPUT_FILE_PATH = join(SUBMISSION_DATA_DIR, "{input_file}")
CHALLENGE_IMPORT_STRING = "challenge_data.challenge_{challenge_id}"
EVALUATION_SCRIPTS = {}

# map of challenge id : phase id : phase annotation file name
# Use: On arrival of submission message, lookup here to fetch phase file name
# this saves db query just to fetch phase annotation file name
PHASE_ANNOTATION_FILE_NAME_MAP = {}
# Secrets that hosts store with a challenge. A worker with its own database
# login cannot read them (deploy/scoring/database.sql), so its queries must not
# ask for them. Other workers need them for challenges on their host's queue.
HOST_SECRETS = (
    "aws_access_key_id",
    "aws_secret_access_key",
    "slack_webhook_url",
)
UNREADABLE_FIELDS = (
    HOST_SECRETS if os.environ.get("WORKER_HAS_OWN_ROLE") else ()
)
WORKER_LOGS_PREFIX = "WORKER_LOG"
SUBMISSION_LOGS_PREFIX = "SUBMISSION_LOG"
INPUT_DOWNLOAD_TIMEOUT = 15 * 60
PENDING_EVALUATIONS = (
    Submission.SUBMITTED,
    Submission.QUEUED,
    Submission.RESUMING,
    Submission.RUNNING,
)

django.db.close_old_connections()


class GracefulKiller:
    kill_now = False

    def __init__(self):
        signal.signal(signal.SIGINT, self.exit_gracefully)
        signal.signal(signal.SIGTERM, self.exit_gracefully)

    def exit_gracefully(self, signum, frame):
        self.kill_now = True


class ExecutionTimeLimitExceeded(Exception):
    pass


class MultiOut(object):
    def __init__(self, *args):
        self.handles = args
        self.redact = WorkerLogRedactor()

    def write(self, s):
        s = self.redact.diagnostic(s)
        for f in self.handles:
            f.write(s)

    def flush(self):
        for f in self.handles:
            f.flush()


def alarm_handler(signum, frame):
    raise ExecutionTimeLimitExceeded


def serialize_submission_artifact(value):
    """Serialize evaluate() artifacts for Django ContentFile / FileField.

    Challenge evaluation scripts commonly return ``dict`` / ``list`` metadata
    (see the documented ``evaluate`` return format) and may include values that
    are not JSON-native (e.g. numpy scalars). Passing a non-string to
    ``ContentFile`` raises ``TypeError``, and ``json.dumps`` without a fallback
    can raise as well. Either failure used to abort ``run_submission`` after
    status was already set to FINISHED/FAILED, so stdout/stderr/result files
    were never persisted.
    """
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        try:
            return json.dumps(value, default=str)
        except (TypeError, ValueError):
            return str(value)


@contextmanager
def _input_deadline():
    # The SQS consumer runs on the main thread. Interrupt even a read that
    # keeps receiving bytes too slowly to return a complete chunk.
    deadline = monotonic() + INPUT_DOWNLOAD_TIMEOUT
    if (
        current_thread() is not main_thread()
        or signal.getitimer(signal.ITIMER_REAL)[0]
    ):
        yield deadline
        return
    previous = signal.signal(signal.SIGALRM, alarm_handler)
    try:
        signal.setitimer(signal.ITIMER_REAL, INPUT_DOWNLOAD_TIMEOUT)
        yield deadline
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def download_and_extract_file(url, download_location):
    """
    * Function to extract download a file.
    * `download_location` should include name of file as well.
    """
    try:
        with _input_deadline() as deadline, requests.get(
            url, stream=True, timeout=(10, 60)
        ) as response:
            if response.status_code == 200:
                with open(download_location, "wb") as f:
                    for chunk in response.iter_content(chunk_size=1024):
                        if (
                            monotonic() >= deadline
                            or not evaluation_is_current()
                        ):
                            raise ExecutionTimeLimitExceeded
                        if chunk:
                            f.write(chunk)
                if monotonic() >= deadline:
                    raise ExecutionTimeLimitExceeded
                return
    except Exception as exc:
        # Signed URLs and request exception details may contain credentials.
        logger.error("Failed to fetch worker input (%s)", type(exc).__name__)
    # Never continue an evaluation with a missing or stale local file.
    raise RuntimeError("Worker file download failed")


def extract_zip_file(download_location, extract_location):
    """
    Helper function to extract zip file
    Params:
        * `download_location`: Location of zip file
        * `extract_location`: Location of directory for extracted file
    """
    from base.zip_utils import safe_extract_zip_file

    zip_ref = zipfile.ZipFile(download_location, "r")
    try:
        safe_extract_zip_file(zip_ref, extract_location)
    finally:
        zip_ref.close()


def delete_zip_file(download_location):
    """
    Helper function to remove zip file from location `download_location`
    Params:
        * `download_location`: Location of file to be removed.
    """
    try:
        os.remove(download_location)
    except Exception as e:
        logger.error(
            "{} Failed to remove zip file {}, error {}".format(
                WORKER_LOGS_PREFIX, download_location, e
            )
        )


def delete_submission_data_directory(location):
    """
    Helper function to delete submission data from location `location`

    Arguments:
        location {[string]} -- Location of directory to be removed.
    """
    try:
        shutil.rmtree(location)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.error(
            "Could not remove submission directory (%s)", type(exc).__name__
        )


def delete_old_temp_directories(prefix="tmp"):
    temp_dir = tempfile.gettempdir()

    dir_creation_times = {}

    for root, dirs, _files in os.walk(temp_dir):
        for directory in dirs:
            if directory.startswith(prefix):
                dir_path = os.path.join(root, directory)

                try:
                    creation_time = os.path.getctime(dir_path)
                    dir_creation_times[dir_path] = creation_time
                except Exception as e:
                    logger.info(
                        f"Error getting creation time for directory {dir_path}: {e}"
                    )

    latest_dir = max(
        dir_creation_times, key=dir_creation_times.get, default=None
    )

    for dir_path in dir_creation_times:
        if dir_path != latest_dir:
            try:
                shutil.rmtree(dir_path)
                logger.info(f"Deleted directory: {dir_path}")
            except Exception as e:
                logger.info(f"Error deleting directory {dir_path}: {e}")


def download_and_extract_zip_file(url, download_location, extract_location):
    """
    * Function to extract download a zip file, extract it and then removes the zip file.
    * `download_location` should include name of file as well.
    """
    try:
        response = requests.get(url, stream=True)
    except Exception as exc:
        # Signed URLs and request exception details may contain credentials.
        logger.error("Failed to fetch worker input (%s)", type(exc).__name__)
        response = None

    if response and response.status_code == 200:
        with open(download_location, "wb") as f:
            for chunk in response.iter_content(chunk_size=1024):
                if chunk:
                    f.write(chunk)
        # extract zip file
        extract_zip_file(download_location, extract_location)
        # delete zip file
        delete_zip_file(download_location)


def create_dir(directory):
    """
    Creates a directory if it does not exists
    """
    if not os.path.exists(directory):
        os.makedirs(directory)


def create_dir_as_python_package(directory):
    """
    Create a directory and then makes it a python
    package by creating `__init__.py` file.
    """
    create_dir(directory)
    init_file_path = join(directory, "__init__.py")
    with open(init_file_path, "w") as _init_file:  # noqa
        # to create empty file
        pass


def return_file_url_per_environment(url):
    if (
        DJANGO_SETTINGS_MODULE == "settings.dev"
        or DJANGO_SETTINGS_MODULE == "settings.test"
    ):
        base_url = (
            f"http://{settings.DJANGO_SERVER}:{settings.DJANGO_SERVER_PORT}"
        )
        url = "{0}{1}".format(base_url, url)
    return url


def get_challenge_pip_constraints_file():
    """
    Return the path to the worker's pinned dependency file for the running
    Python version, or None if it is not present.

    This file is passed to pip as a constraints file (``-c``) when installing
    challenge-supplied ``requirements.txt`` so a challenge cannot upgrade the
    worker's core scientific stack (numpy, scipy, pandas, scikit-learn, ...).
    Upgrading numpy/scipy in place breaks the worker image's already-compiled
    C extensions (e.g. scipy built against the numpy 1.x ABI raises a
    ``TypeError`` at import when numpy 2.x is installed on top of it).
    """
    repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    constraints_file = join(
        repo_root,
        "requirements",
        "worker_py{0}_{1}.txt".format(
            sys.version_info.major, sys.version_info.minor
        ),
    )
    if os.path.isfile(constraints_file):
        return constraints_file
    logger.warning(
        "{} Worker constraints file not found at {}; installing challenge "
        "requirements without pinning the core dependency stack.".format(
            WORKER_LOGS_PREFIX, constraints_file
        )
    )
    return None


# Only numpy is ABI-critical for the baked worker stack: moving it across a
# major version breaks every C-extension compiled against it (scipy,
# scikit-learn, pandas, pycocotools). numpy therefore keeps a hard ceiling
# below the next major; every other worker pin is emitted as a ``>=`` floor a
# challenge may upgrade past. Map of canonical package name -> exclusive major
# ceiling.
PIP_CONSTRAINT_ABI_CEILINGS = {"numpy": "2"}

# A challenge may ship this file alongside ``requirements.txt`` in its
# evaluation-script zip to drop the worker's pin for the listed packages,
# taking full responsibility for those versions.
CHALLENGE_CONSTRAINT_OVERRIDES_FILENAME = "worker_constraint_overrides.txt"

# Derived, challenge-facing constraints written into the challenge data dir.
EFFECTIVE_PIP_CONSTRAINTS_FILENAME = "pip_constraints.effective.txt"

# Characters that begin a version specifier / marker in a requirement line.
_REQUIREMENT_NAME_SEPARATORS = ("<", ">", "=", "!", "~", ";", "[", " ", "\t")


def _canonical_package_name(name):
    """Normalize a distribution name for case/separator-insensitive matching."""
    return name.strip().lower().replace("_", "-")


def _requirement_project_name(specifier):
    """Return the bare project name from a requirement specifier.

    ``scipy`` -> ``scipy``; ``scipy>=1.13`` -> ``scipy``; ``PyYaml==5.4.1`` ->
    ``PyYaml`` (case preserved for display, callers canonicalize as needed).
    """
    name = specifier
    for separator in _REQUIREMENT_NAME_SEPARATORS:
        name = name.split(separator, 1)[0]
    return name.strip()


def build_challenge_pip_constraint_lines(
    manifest_path: str, relaxed_packages: Set[str]
) -> List[str]:
    """Derive challenge-facing pip constraint lines from the worker manifest.

    The worker image bakes an exact-pinned scientific stack (``manifest_path``)
    for reproducible builds. Forcing those exact pins onto challenge installs is
    too strict — it blocks a challenge from *upgrading* a pure-Python or
    forward-compatible package (e.g. ``darts-devkit`` needs ``tqdm>=4.67.3`` and
    ``scipy>=1.13.1``; an exact pin makes pip resolution impossible).

    Only numpy is ABI-critical (see ``PIP_CONSTRAINT_ABI_CEILINGS``): moving it
    across a major version breaks every C-extension compiled against the baked
    numpy. So capped packages keep a floor plus a hard ceiling, and every other
    manifest pin becomes a ``>=`` floor that permits upgrades — a challenge dep
    that in turn needs a newer numpy then fails cleanly at resolve time rather
    than breaking silently at import. Packages named in ``relaxed_packages`` are
    dropped entirely, leaving the challenge fully in control of them.
    """
    lines: List[str] = []
    with open(manifest_path, "r") as manifest:
        for raw_line in manifest:
            stripped = raw_line.split("#", 1)[0].strip()
            if not stripped or "==" not in stripped:
                continue
            display_name, _, version = stripped.partition("==")
            display_name = display_name.strip()
            version = version.strip()
            canonical = _canonical_package_name(display_name)
            if canonical in relaxed_packages:
                continue
            ceiling = PIP_CONSTRAINT_ABI_CEILINGS.get(canonical)
            if ceiling:
                lines.append(
                    "{0}>={1},<{2}".format(display_name, version, ceiling)
                )
            else:
                lines.append("{0}>={1}".format(display_name, version))
    return lines


def read_challenge_constraint_overrides(
    challenge_data_directory: Optional[str],
) -> Set[str]:
    """Return canonical names a challenge asked to drop from the worker pins.

    Reads ``worker_constraint_overrides.txt`` from the challenge's extracted
    evaluation-script directory if present. One package per line; ``#`` comments
    and blank lines are ignored. A line may be a bare name (``scipy``) or a full
    specifier (``scipy>=1.13``) — only the project name is used for matching.
    """
    if not challenge_data_directory:
        return set()
    overrides_path = join(
        challenge_data_directory, CHALLENGE_CONSTRAINT_OVERRIDES_FILENAME
    )
    if not os.path.isfile(overrides_path):
        return set()
    relaxed: Set[str] = set()
    try:
        with open(overrides_path, "r") as handle:
            for raw_line in handle:
                token = raw_line.split("#", 1)[0].strip()
                if not token:
                    continue
                name = _requirement_project_name(token)
                if name:
                    relaxed.add(_canonical_package_name(name))
    except OSError as exc:
        logger.warning(
            "{0} Could not read challenge pip constraint overrides at {1} "
            "({2}); enforcing the full worker pin set.".format(
                WORKER_LOGS_PREFIX, overrides_path, exc
            )
        )
        return set()
    return relaxed


def configure_challenge_pip_environment(
    challenge_data_directory: Optional[str] = None,
) -> Optional[str]:
    """Build constraints for one challenge without modifying the coordinator.

    Derive these from the worker manifest and any challenge overrides. The
    evaluator sets both pip variables for the installer and the challenge
    package's own install helper, including during import.

    Return the effective constraints path, or None if there is no manifest.
    """
    manifest_path = get_challenge_pip_constraints_file()
    if not manifest_path:
        return None

    relaxed_packages = read_challenge_constraint_overrides(
        challenge_data_directory
    )
    constraint_lines = build_challenge_pip_constraint_lines(
        manifest_path, relaxed_packages
    )

    # Fall back to the exact manifest so installs stay constrained even when the
    # derived file cannot be written (e.g. no challenge dir available).
    effective_path = manifest_path
    if challenge_data_directory:
        candidate = join(
            challenge_data_directory, EFFECTIVE_PIP_CONSTRAINTS_FILENAME
        )
        try:
            with open(candidate, "w") as handle:
                handle.write(
                    "# Auto-generated challenge pip constraints derived from "
                    "{0}.\n# numpy is capped for ABI safety; other worker "
                    "packages are floors\n# a challenge may upgrade past.\n".format(
                        os.path.basename(manifest_path)
                    )
                )
                handle.write("\n".join(constraint_lines))
                handle.write("\n")
            effective_path = candidate
        except OSError as exc:
            logger.warning(
                "{0} Could not write derived pip constraints to {1} ({2}); "
                "falling back to the exact worker manifest.".format(
                    WORKER_LOGS_PREFIX, candidate, exc
                )
            )

    if relaxed_packages:
        relaxed_names = ", ".join(sorted(relaxed_packages))
        if effective_path != manifest_path:
            logger.warning(
                "{0} Challenge relaxed worker pip constraints for: {1}. The "
                "challenge owns those versions; relaxing numpy can break the "
                "worker's compiled C extensions.".format(
                    WORKER_LOGS_PREFIX, relaxed_names
                )
            )
        else:
            # The derived file could not be written, so the exact manifest is in
            # force and still pins every package. Do not claim the constraints
            # were relaxed — that would mislead anyone debugging a resolution
            # failure.
            logger.warning(
                "{0} Challenge requested relaxing pip constraints for {1}, but "
                "the derived constraints file could not be written; the exact "
                "worker manifest is in force and those pins are still "
                "enforced.".format(WORKER_LOGS_PREFIX, relaxed_names)
            )

    return effective_path


def _download_phase_annotation(challenge_id, phase):
    phase_data_directory = PHASE_DATA_DIR.format(
        challenge_id=challenge_id, phase_id=phase.id
    )
    create_dir(phase_data_directory)
    annotation_file_url = worker_annotation_url(phase)
    annotation_file_url = return_file_url_per_environment(annotation_file_url)
    annotation_file_name = os.path.basename(phase.test_annotation.name)
    annotation_file_path = PHASE_ANNOTATION_FILE_PATH.format(
        challenge_id=challenge_id,
        phase_id=phase.id,
        annotation_file=annotation_file_name,
    )
    download_and_extract_file(annotation_file_url, annotation_file_path)
    # Publish only fully downloaded annotations, never a stale or partial file.
    PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id][phase.id] = (
        annotation_file_name
    )


def extract_challenge_data(challenge, phases):
    """
    * Expects a challenge object and an array of phase object
    * Extracts `evaluation_script` for challenge and `annotation_file` for each phase

    """

    challenge_data_directory = CHALLENGE_DATA_DIR.format(
        challenge_id=challenge.id
    )
    # create challenge directory as package
    create_dir_as_python_package(challenge_data_directory)

    evaluation_script_url = worker_file_url(challenge.evaluation_script)
    evaluation_script_url = return_file_url_per_environment(
        evaluation_script_url
    )

    # set entry in map
    PHASE_ANNOTATION_FILE_NAME_MAP[challenge.id] = {}

    challenge_zip_file = join(
        challenge_data_directory, "challenge_{}.zip".format(challenge.id)
    )
    download_and_extract_zip_file(
        evaluation_script_url, challenge_zip_file, challenge_data_directory
    )

    # Derive the challenge-facing pip constraints from the worker's pinned
    # manifest (numpy capped for ABI safety, other packages floored so a
    # challenge may upgrade them). Do this after extraction so overrides are
    # visible and before starting the installer or importing the package.
    constraints_file = configure_challenge_pip_environment(
        challenge_data_directory
    )

    requirements_location = join(challenge_data_directory, "requirements.txt")
    if not os.path.isfile(requirements_location):
        requirements_location = None
        logger.info(
            "No custom requirements for challenge {}".format(challenge.id)
        )

    phase_data_base_directory = PHASE_DATA_BASE_DIR.format(
        challenge_id=challenge.id
    )
    create_dir(phase_data_base_directory)

    for phase in phases:
        try:
            _download_phase_annotation(challenge.id, phase)
        except Exception as exc:
            # Keep the other phases available. A delivery for this phase
            # retries the download before it claims a running status.
            logger.error(
                "Annotation unavailable for challenge %s phase %s (%s)",
                challenge.id,
                phase.id,
                type(exc).__name__,
            )

    previous = EVALUATION_SCRIPTS.pop(challenge.id, None)
    if previous:
        previous.close()
    try:
        EVALUATION_SCRIPTS[challenge.id] = ChallengeEvaluator(
            BASE_TEMP_DIR,
            CHALLENGE_IMPORT_STRING.format(challenge_id=challenge.id),
            requirements=requirements_location,
            constraints=constraints_file,
            is_current=evaluation_is_current,
        )
        challenge.evaluation_module_error = None
        challenge.save(
            update_fields=["evaluation_module_error", "modified_at"]
        )
    except Exception as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            details = (exc.output or b"").decode("utf-8", errors="replace")
            message = f"Failed to install requirements for challenge {challenge.id}:\n{details}"
        else:
            message = traceback.format_exc()
        challenge.evaluation_module_error = WorkerLogRedactor()(message)
        challenge.save(
            update_fields=["evaluation_module_error", "modified_at"]
        )
        logger.error(
            "%s Failed to load challenge %s", WORKER_LOGS_PREFIX, challenge.id
        )
        raise


def load_challenge(challenge):
    """
    Creates python package for a challenge and extracts relevant data
    """
    # make sure that the challenge base directory exists
    create_dir_as_python_package(CHALLENGE_DATA_BASE_DIR)
    phases = challenge.challengephase_set.all()
    extract_challenge_data(challenge, phases)


def extract_submission_data(submission_id, evaluation_attempt=None):
    """
    * Expects submission id and extracts input file for it.

    Subsequent ``run_submission`` persistence uses Django ``FileField.save`` /
    ``SubmissionArtifactFileName`` — same ``UploadTo`` as the API multipart flow.
    """

    try:
        # Preload FKs used during evaluation and for FileField(upload_to).
        submission = Submission.objects.select_related(
            "challenge_phase",
            "challenge_phase__challenge",
        )
        submission = submission.defer(
            *(
                f"challenge_phase__challenge__{name}"
                for name in UNREADABLE_FIELDS
            )
        ).get(id=submission_id)
    except Submission.DoesNotExist:
        logger.critical(
            "{} Submission {} does not exist".format(
                SUBMISSION_LOGS_PREFIX, submission_id
            )
        )
        # return from here so that the message can be acked
        # This also indicates that we don't want to take action
        # for message corresponding to which submission entry
        # does not exist
        return None
    # Ignore submissions with status cancelled
    if submission.status == Submission.CANCELLED:
        logger.info(
            "{} Submission {} was cancelled by the user".format(
                SUBMISSION_LOGS_PREFIX, submission_id
            )
        )
        return None

    # A retry can arrive after a static or ordinary evaluation finished.
    # Older producers did not include an attempt number.
    if submission.status not in PENDING_EVALUATIONS or (
        evaluation_attempt is not None
        and evaluation_attempt != submission.evaluation_attempt
    ):
        return None
    if submission.challenge_phase.challenge.is_static_dataset_code_upload:
        input_file = submission.submission_input_file
    else:
        input_file = submission.input_file
    submission_input_file = input_file.url
    submission_input_file = return_file_url_per_environment(
        submission_input_file
    )

    submission_data_directory = SUBMISSION_DATA_DIR.format(
        submission_id=submission.id
    )
    submission_input_file_name = os.path.basename(input_file.name)
    submission_input_file_path = SUBMISSION_INPUT_FILE_PATH.format(
        submission_id=submission.id, input_file=submission_input_file_name
    )
    # create submission directory
    create_dir_as_python_package(submission_data_directory)

    download_and_extract_file(
        submission_input_file, submission_input_file_path
    )

    return submission


class InvalidLeaderboardResult(Exception):
    """The leaderboard rejected the result during publication."""


@django.db.transaction.atomic
def _start_submission(submission, verify_owner):
    # The download runs outside the transaction. Both the owner of
    # this attempt and the queued row must still match before any write.
    if submission.status not in PENDING_EVALUATIONS:
        return False
    current = Submission.objects.select_for_update().filter(
        pk=submission.pk,
        status=submission.status,
        started_at=submission.started_at,
        rerun_resumed_at=submission.rerun_resumed_at,
    )
    if not current.exists():
        return False
    if verify_owner is not None:
        verify_owner()
    submission.status = Submission.RUNNING
    submission.started_at = timezone.now()
    submission.save(update_fields=["status", "started_at", "modified_at"])
    return True


def run_submission(
    challenge_id,
    challenge_phase,
    submission,
    user_annotation_file_path,
    *,
    verify_owner=None,
    on_remote_handoff=None,
):
    """
    * receives a challenge id, phase id and user annotation file path
    * checks whether the corresponding evaluation script for the challenge exists or not
    * checks the above for annotation file
    * calls evaluation script via subprocess passing annotation file and user_annotation_file_path as argument
    """

    # Use the submission serializer to send relevant data to evaluation script
    # so that challenge hosts can use data for webhooks or any other service.
    submission_serializer = SubmissionSerializer(submission)

    submission_output = None
    phase_id = challenge_phase.id
    annotation_file_name = PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id][
        phase_id
    ]
    annotation_file_path = PHASE_ANNOTATION_FILE_PATH.format(
        challenge_id=challenge_id,
        phase_id=phase_id,
        annotation_file=annotation_file_name,
    )
    submission_data_dir = SUBMISSION_DATA_DIR.format(
        submission_id=submission.id
    )

    if (
        submission.status != Submission.RUNNING
        or challenge_phase.challenge.is_static_dataset_code_upload
    ) and not _start_submission(submission, verify_owner):
        return

    # create a temporary run directory under submission directory, so that
    # main directory does not gets polluted
    temp_run_dir = join(submission_data_dir, "run")
    create_dir(temp_run_dir)

    stdout_file = join(temp_run_dir, "temp_stdout.txt")
    stderr_file = join(temp_run_dir, "temp_stderr.txt")

    # A retry must not append to an earlier submission's diagnostics.
    stdout = open(stdout_file, "w", encoding="utf-8")
    stderr = open(stderr_file, "w", encoding="utf-8")
    is_endpoint_eval = bool(submission.endpoint_url)
    endpoint_api_key = None
    endpoint_telemetry = None
    if is_endpoint_eval:
        endpoint_api_key = load_endpoint_credential(submission)
        redact = redactor_for_api_key(endpoint_api_key)
    else:
        redact = WorkerLogRedactor()

    remote_evaluation = submission.challenge_phase.challenge.remote_evaluation
    log_submission_artifact_upload_context(
        submission, "submission_worker.run_submission.before_eval"
    )

    log_enabled = not challenge_phase.disable_logs

    def write_failure(message=""):
        if log_enabled:
            if message:
                stderr.write(redact(message))
            stderr.write(redact.diagnostic(traceback.format_exc()))

    # Upload before publishing a terminal status. A worker that stops between
    # files leaves a running row that another delivery can still finish.
    artifact_groups = []
    leaderboard_data_list = []
    result_fields = []

    def record_result(*fields):
        # When publication can reject the score, commit its file references
        # in the same transaction. Uploads themselves stay outside the lock.
        if leaderboard_data_list:
            result_fields.extend(fields)
        else:
            save_current(*fields)

    def save_log(name, filename, text):
        content = redact.diagnostic(text).encode("utf-8")
        field = getattr(submission, name)
        attach_artifact_retention_tags(submission, field)
        field.save(filename, ContentFile(content), save=False)
        save_current(name)
        return field.name

    def log_diagnostic_failure(exc):
        logger.error(
            "%s Could not save diagnostics for submission %s (%s)",
            SUBMISSION_LOGS_PREFIX,
            submission.id,
            type(exc).__name__,
        )

    def save_logs(include_stderr):
        streams = [("stdout_file", stdout_file, "stdout.txt")]
        if include_stderr:
            streams.append(("stderr_file", stderr_file, "stderr.txt"))
        paths = []
        artifact_groups.append(paths)
        for name, path, filename in streams:
            with open(path, "r", encoding="utf-8") as source:
                text = source.read()
            paths.append(save_log(name, filename, text))

    def save_current(*fields, final=False, rejected=False):
        # A newer attempt, cancellation or external result takes precedence.
        # The lock covers only database writes, never file IO or scoring.
        with django.db.transaction.atomic():
            current = Submission.objects.select_for_update().filter(
                pk=submission.pk,
                status=Submission.RUNNING,
                started_at=submission.started_at,
                rerun_resumed_at=submission.rerun_resumed_at,
            )
            if not current.exists():
                raise RuntimeError("Submission changed during evaluation")
            require_owner()
            if (
                final
                and submission.status == Submission.FINISHED
                and leaderboard_data_list
            ):
                LeaderboardData.objects.filter(submission=submission).update(
                    is_disabled=True
                )
                try:
                    LeaderboardData.objects.bulk_create(leaderboard_data_list)
                except (
                    django.db.IntegrityError,
                    django.db.DataError,
                    TypeError,
                    ValueError,
                    OverflowError,
                ) as exc:
                    raise InvalidLeaderboardResult from exc
            elif rejected:
                # A failed replacement has its own diagnostic. Keep the last
                # accepted score eligible without changing its result files.
                if LeaderboardData.objects.filter(
                    submission=submission, is_disabled=False
                ).exists():
                    submission.status = Submission.FINISHED
            submission.save(update_fields=[*fields, "modified_at"])

    def publish():
        try:
            save_current("status", "completed_at", *result_fields, final=True)
        except InvalidLeaderboardResult:
            # The failed transaction restored the previous leaderboard.
            # Recheck ownership in a fresh transaction before marking failure.
            logger.error("Leaderboard rejected submission %s", submission.pk)
            submission.status = Submission.FAILED
            if log_enabled:
                require_owner()
                try:
                    # Database exceptions can include private row contents.
                    path = save_log(
                        "stderr_file",
                        "stderr.txt",
                        "The leaderboard rejected the score. Please contact the challenge host.\n",
                    )
                    artifact_groups.append([path])
                except Exception as exc:
                    log_diagnostic_failure(exc)
            save_current("status", "completed_at", rejected=True)
        for paths in artifact_groups:
            if not paths:
                continue
            try:
                enqueue_submission_artifact_retention_tagging(
                    submission, paths
                )
            except Exception as exc:
                logger.error(
                    "%s Could not enqueue artifact retention for submission %s (%s)",
                    SUBMISSION_LOGS_PREFIX,
                    submission.pk,
                    type(exc).__name__,
                )

    def require_owner():
        if verify_owner is not None:
            try:
                verify_owner()
            except Exception:
                stdout.close()
                stderr.close()
                raise

    def evaluate():
        require_owner()
        metadata = submission_serializer.data
        if remote_evaluation:
            metadata["evaluation_attempt"] = submission.evaluation_attempt
        if endpoint_telemetry is not None:
            metadata["endpoint_eval"] = endpoint_telemetry
        return EVALUATION_SCRIPTS[challenge_id].evaluate(
            annotation_file_path,
            user_annotation_file_path,
            challenge_phase.codename,
            submission_metadata=metadata,
            acknowledge_only=remote_evaluation,
            stdout=MultiOut(stdout, sys.stdout) if log_enabled else None,
            stderr=MultiOut(stderr, sys.stderr) if log_enabled else None,
        )

    if remote_evaluation:
        try:
            begin_remote_handoff(submission)
        except Exception:
            stdout.close()
            stderr.close()
            raise
        try:
            logger.info(
                "{} Sending submission {} for remote evaluation".format(
                    SUBMISSION_LOGS_PREFIX, submission.id
                )
            )
            evaluate()
        except Exception:
            require_owner()
            write_failure()
            stderr.close()
            stdout.close()
            submission.status = Submission.FAILED
            submission.completed_at = timezone.now()
            if log_enabled:
                try:
                    log_submission_artifact_upload_context(
                        submission,
                        "submission_worker.run_submission.remote_eval_failed_logs",
                    )
                    save_logs(include_stderr=True)
                except Exception as exc:
                    logger.error(
                        "%s Could not save remote diagnostics for submission %s (%s)",
                        SUBMISSION_LOGS_PREFIX,
                        submission.id,
                        type(exc).__name__,
                    )
            publish()
        else:
            stdout.close()
            stderr.close()
            if on_remote_handoff is not None:
                on_remote_handoff(submission.started_at)
        shutil.rmtree(temp_run_dir)
        return

    try:
        successful_submission_flag = True
        if is_endpoint_eval:
            endpoint_config = validate_endpoint_eval_config(
                challenge_phase.challenge.endpoint_eval_config,
                is_endpoint_evaluation=True,
            )
            if endpoint_config["require_api_key"] and not endpoint_api_key:
                raise RuntimeError(
                    "Required endpoint API key is missing or expired"
                )
            predictions_path = join(temp_run_dir, "predictions.jsonl")
            endpoint_telemetry = run_endpoint_rollout(
                submission.endpoint_url,
                submission.endpoint_model,
                annotation_file_path,
                predictions_path,
                endpoint_config,
                api_key=endpoint_api_key,
                execution_time_limit=submission.execution_time_limit,
                verify_owner=require_owner,
            )
            user_annotation_file_path = predictions_path
            with django.db.transaction.atomic():
                current = (
                    Submission.objects.select_for_update()
                    .filter(
                        pk=submission.pk,
                        status=Submission.RUNNING,
                        started_at=submission.started_at,
                        rerun_resumed_at=submission.rerun_resumed_at,
                    )
                    .first()
                )
                if current is None:
                    raise RuntimeError("Submission changed during evaluation")
                require_owner()
                existing_meta = current.submission_metadata
                if isinstance(existing_meta, dict):
                    merged_meta = dict(existing_meta)
                    merged_meta["endpoint_eval"] = endpoint_telemetry
                elif isinstance(existing_meta, list):
                    merged_meta = {
                        "attributes": existing_meta,
                        "endpoint_eval": endpoint_telemetry,
                    }
                else:
                    merged_meta = {"endpoint_eval": endpoint_telemetry}
                submission.submission_metadata = merged_meta
                submission.save(
                    update_fields=["submission_metadata", "modified_at"]
                )
        submission_output = evaluate()
        require_owner()
        """
        A submission will be marked successful only if it is of the format
            {
               "result":[
                  {
                     "split_codename_1":{
                        "key1":30,
                        "key2":50,
                     }
                  },
                  {
                     "split_codename_2":{
                        "key1":90,
                        "key2":10,
                     }
                  },
                  {
                     "split_codename_3":{
                        "key1":100,
                        "key2":45,
                     }
                  }
               ],
               "submission_metadata": {'foo': 'bar'},
               "submission_result": ['foo', 'bar'],
            }
        """

        error_bars_dict = dict()
        if "error" in submission_output:
            for split_error in submission_output["error"]:
                split_code_name = list(split_error.keys())[0]
                error_bars_dict[split_code_name] = split_error[split_code_name]

        if "result" in submission_output:
            for split_result in submission_output["result"]:
                # get split_code_name that is the key of the result
                split_code_name = list(split_result.keys())[0]

                # Check if the challenge_phase_split exists for the
                # challenge_phase and dataset_split
                try:
                    challenge_phase_split = ChallengePhaseSplit.objects.get(
                        challenge_phase=challenge_phase,
                        dataset_split__codename=split_code_name,
                    )
                except Exception:
                    write_failure(
                        "ORGINIAL EXCEPTION: No such relation between Challenge Phase and DatasetSplit"
                        " specified by Challenge Host \n"
                    )
                    successful_submission_flag = False
                    break

                # Check if the dataset_split exists for the codename in the
                # result
                try:
                    dataset_split = challenge_phase_split.dataset_split
                except Exception:
                    write_failure(
                        "ORGINIAL EXCEPTION: The codename specified by your Challenge Host doesn't match"
                        " with that in the evaluation Script.\n"
                    )
                    successful_submission_flag = False
                    break

                split_score = split_result.get(dataset_split.codename)
                if split_score is None:
                    raise ValueError("Each leaderboard split needs a result")
                leaderboard_data = LeaderboardData()
                leaderboard_data.challenge_phase_split = challenge_phase_split
                leaderboard_data.submission = submission
                leaderboard_data.leaderboard = (
                    challenge_phase_split.leaderboard
                )
                leaderboard_data.result = split_score
                leaderboard_data.is_disabled = False

                if "error" in submission_output:
                    leaderboard_data.error = error_bars_dict.get(
                        dataset_split.codename
                    )

                leaderboard_data_list.append(leaderboard_data)

        else:
            successful_submission_flag = False

    except Exception:
        require_owner()
        write_failure()
        successful_submission_flag = False
        # Set submission_output to None to handle case when evaluation script throws exception
        # In case of exception from evaluation script submission_output is
        # assigned exception object
        submission_output = None

    submission_status = (
        Submission.FINISHED
        if successful_submission_flag
        else Submission.FAILED
    )
    submission.status = submission_status
    submission.completed_at = timezone.now()

    # Always close redirected handles before reading temp log files.
    stdout.close()
    stderr.close()

    # Persist stdout/stderr BEFORE result/metadata artifacts. Serialization of
    # evaluate() return values (dict metadata without dumps, numpy scalars,
    # etc.) or retention-tagging failures used to raise here and skip logs,
    # leaving users with finished/failed submissions and empty file fields.
    if log_enabled:
        try:
            log_submission_artifact_upload_context(
                submission,
                "submission_worker.run_submission.before_stdout_stderr",
            )
            save_logs(include_stderr=submission_status == Submission.FAILED)
        except Exception as exc:
            log_diagnostic_failure(exc)

    # Persist result/metadata after logs so serialization or tagging failures
    # cannot drop stdout/stderr for participants.
    if submission_output and successful_submission_flag:
        try:
            log_submission_artifact_upload_context(
                submission,
                "submission_worker.run_submission.before_result_files",
            )
            output = {}
            output["result"] = submission_output.get("result", "")
            submission.output = output

            # Preserve historical json.dumps for submission_result (including
            # string values). default=str covers numpy scalars and similar.
            submission_result = json.dumps(
                submission_output.get("submission_result", ""),
                default=str,
            )
            attach_artifact_retention_tags(
                submission, submission.submission_result_file
            )
            submission.submission_result_file.save(
                "submission_result.json",
                ContentFile(submission_result),
                save=False,
            )
            record_result("output", "submission_result_file")
            paths = [submission.submission_result_file.name]
            artifact_groups.append(paths)

            submission_metadata = serialize_submission_artifact(
                submission_output.get("submission_metadata", "")
            )
            attach_artifact_retention_tags(
                submission, submission.submission_metadata_file
            )
            submission.submission_metadata_file.save(
                "submission_metadata.json",
                ContentFile(submission_metadata),
                save=False,
            )
            record_result("submission_metadata_file")
            paths.append(submission.submission_metadata_file.name)
        except Exception as exc:
            logger.error(
                "%s Could not save result for submission %s (%s)",
                SUBMISSION_LOGS_PREFIX,
                submission.id,
                type(exc).__name__,
            )

    publish()
    if is_endpoint_eval and submission.status in TERMINAL_SUBMISSION_STATUSES:
        purge_endpoint_credential(submission.id)
    # delete the complete temp run directory
    shutil.rmtree(temp_run_dir)


def process_submission_message(message):
    """
    Extracts the submission related metadata from the message
    and send the submission object for evaluation
    """
    challenge_id = message.get("challenge_pk")
    phase_id = message.get("phase_pk")
    submission_id = message.get("submission_pk")
    try:
        submission_instance = extract_submission_data(
            submission_id, message.get("evaluation_attempt")
        )
        if not submission_instance:
            return
        previous_submission_status = submission_instance.status

        # Never evaluate under a phase/challenge from the message body when it
        # disagrees with the Submission row. A mismatched body would run the
        # wrong annotation/script against another team's submission and then
        # write status/leaderboard for that foreign row.
        challenge_phase = submission_instance.challenge_phase
        if (
            challenge_phase.id != phase_id
            or challenge_phase.challenge_id != challenge_id
        ):
            logger.error(
                "{} Submission {} belongs to challenge {} phase {}, "
                "but message claimed challenge {} phase {}. Skipping.".format(
                    WORKER_LOGS_PREFIX,
                    submission_id,
                    challenge_phase.challenge_id,
                    challenge_phase.id,
                    challenge_id,
                    phase_id,
                )
            )
            return

        challenge_id = challenge_phase.challenge_id
        annotations = PHASE_ANNOTATION_FILE_NAME_MAP.get(challenge_id)
        if annotations is not None and phase_id not in annotations:
            _download_phase_annotation(challenge_id, challenge_phase)

        if submission_instance.challenge_phase.challenge.is_static_dataset_code_upload:
            input_file_name = submission_instance.submission_input_file.name
        else:
            if not _start_submission(
                submission_instance, check_evaluation_owner
            ):
                return
            input_file_name = submission_instance.input_file.name
        user_annotation_file_path = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission_id),
            os.path.basename(input_file_name),
        )
        run_submission(
            challenge_id,
            challenge_phase,
            submission_instance,
            user_annotation_file_path,
            verify_owner=check_evaluation_owner,
            on_remote_handoff=record_remote_handoff,
        )
        submission_instance.refresh_from_db()
        trigger_eks_node_autoscale(
            challenge_id,
            trigger_source="submission_status_changed",
            submission_pk=submission_id,
            submission_status=submission_instance.status,
            previous_submission_status=previous_submission_status,
        )
    finally:
        # Each process owns a separate temporary root. This removes its
        # download and scoring files even when a newer attempt supersedes it.
        delete_submission_data_directory(
            SUBMISSION_DATA_DIR.format(submission_id=submission_id)
        )


def process_add_challenge_message(message):
    challenge_id = message.get("challenge_id")

    try:
        challenge = Challenge.objects.defer(*UNREADABLE_FIELDS).get(
            id=challenge_id
        )
    except Challenge.DoesNotExist:
        logger.exception(
            "{} Challenge {} does not exist".format(
                WORKER_LOGS_PREFIX, challenge_id
            )
        )

    phases = challenge.challengephase_set.all()
    extract_challenge_data(challenge, phases)


def process_submission_callback(body, *, limited_challenge_id=None):
    try:
        logger.info("%s Received submission message", SUBMISSION_LOGS_PREFIX)
        body = yaml.safe_load(body)
        body = dict((k, int(v)) for k, v in body.items())
        with evaluation_lock(
            body["submission_pk"], limited_challenge_id=limited_challenge_id
        ) as acquired:
            if acquired is None:
                return True
            if not acquired:
                return False
            process_submission_message(body)
        return True
    except Exception as exc:
        logger.error(
            "%s Failed to process submission message (%s)",
            SUBMISSION_LOGS_PREFIX,
            type(exc).__name__,
        )
        return False


def load_challenge_and_return_max_submissions(q_params):
    try:
        challenge = Challenge.objects.defer(*UNREADABLE_FIELDS).get(**q_params)
    except Challenge.DoesNotExist:
        logger.exception(
            "{} Challenge with pk {} doesn't exist".format(
                WORKER_LOGS_PREFIX, q_params["pk"]
            )
        )
        raise
    load_challenge(challenge)
    maximum_concurrent_submissions = (
        challenge.max_concurrent_submission_evaluation
    )
    return maximum_concurrent_submissions, challenge


def main():
    killer = GracefulKiller()
    logger.info("%s Starting submission worker", WORKER_LOGS_PREFIX)
    delete_old_temp_directories()
    create_dir_as_python_package(COMPUTE_DIRECTORY_PATH)

    q_params = {}

    challenge_pk = os.environ.get("CHALLENGE_PK")
    if challenge_pk:
        # A CHALLENGE_PK-pinned worker targets one specific challenge and
        # must keep loading it past end_date, since it may still have
        # pending submissions to drain instead of being torn down.
        q_params["pk"] = challenge_pk
    else:
        q_params["end_date__gte"] = timezone.now()

    local = settings.DEBUG or settings.TEST
    limit_concurrency = not local or str(
        LIMIT_CONCURRENT_SUBMISSION_PROCESSING
    ).lower() in ("1", "true", "yes")
    if limit_concurrency:
        if local and not challenge_pk:
            logger.error(
                "%s A challenge ID is required for limited concurrency.",
                WORKER_LOGS_PREFIX,
            )
            sys.exit(1)
        _, challenge = load_challenge_and_return_max_submissions(q_params)
    else:
        challenges = Challenge.objects.defer(*UNREADABLE_FIELDS).filter(
            **q_params
        )
        for challenge in challenges:
            load_challenge(challenge)

    # create submission base data directory
    create_dir_as_python_package(SUBMISSION_DATA_BASE_DIR)
    queue_name = os.environ.get("CHALLENGE_QUEUE", "evalai_submission_queue")
    queue = get_or_create_sqs_queue(queue_name, challenge)
    admission = (
        {"limited_challenge_id": challenge.pk} if limit_concurrency else {}
    )
    while True:
        for message in queue.receive_messages(WaitTimeSeconds=20):
            payload = json.loads(message.body)
            if payload.get("is_static_dataset_code_upload_submission"):
                continue
            # An unsuccessful fetch must remain available for redelivery.
            if process_submission_callback(message.body, **admission):
                message.delete()
        if killer.kill_now:
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
    logger.info("{} Quitting Submission Worker.".format(WORKER_LOGS_PREFIX))
