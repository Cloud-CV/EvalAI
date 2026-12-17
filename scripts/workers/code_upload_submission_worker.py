import json
import logging
import os
import re
import signal
import sys
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import yaml
from kubernetes import client

# TODO: Add exception in all the commands
from kubernetes.client.rest import ApiException
from requests.exceptions import HTTPError

from evalai.worker_logs import WorkerLogRedactor, configure_worker_logging

from .worker_utils import EvalAI_Interface

if __name__ == "__main__":
    configure_worker_logging()


class GracefulKiller:
    kill_now = False

    def __init__(self):
        signal.signal(signal.SIGINT, self.exit_gracefully)
        signal.signal(signal.SIGTERM, self.exit_gracefully)

    def exit_gracefully(self, signum, frame):
        self.kill_now = True


formatter = logging.Formatter(
    "[%(asctime)s] %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
)

handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(formatter)

logger = logging.getLogger(__name__)
logger.addHandler(handler)
logger.setLevel(logging.INFO)
logger.propagate = False

AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "auth_token")
EVALAI_API_SERVER = os.environ.get(
    "EVALAI_API_SERVER", "http://localhost:8000"
)
QUEUE_NAME = os.environ.get("QUEUE_NAME", "evalai_submission_queue")
script_config_map_name = "evalai-scripts-cm"

# How a submission's run time is bounded:
#
# - The in-pod cooperative timeout (monitor_submission.sh for static
#   challenges, or the environment image for code-upload challenges) marks the
#   submission "failed" at submission_time_limit, counted from when it starts.
# - The Pod's activeDeadlineSeconds is the hard backstop for that limit. A
#   Pod's deadline counts from when the kubelet accepts it on a node, so time
#   spent waiting for a node or GPU does not use it up. The buffer below lets
#   the in-pod status update land before Kubernetes kills the Pod, and absorbs
#   image pulls and init-container setup, which also count against it.
# - The Job's activeDeadlineSeconds counts from Job creation, waiting
#   included. It is set to the Pod deadline plus a maximum queue wait, so a
#   Job that can never be scheduled still ends.
#
# Before, the time limit sat on the Job, so with one GPU the Jobs behind the
# running one used up their limit while waiting and expired without running.
DEFAULT_ACTIVE_DEADLINE_BUFFER_SECONDS = 300
DEFAULT_MAX_QUEUE_WAIT_SECONDS = 48 * 60 * 60


def _get_non_negative_int_env(name, default):
    """Read a non-negative integer setting, falling back to its default.

    A malformed or negative value would otherwise crash the worker at import or
    push a non-positive activeDeadlineSeconds to the Kubernetes API (which
    rejects it, leaving the submission stuck). Invalid values fall back to the
    default with a warning so the worker keeps processing submissions.
    """
    raw_value = os.environ.get(name, str(default))
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        logger.warning("Invalid %s, falling back to default", name)
        return default
    if value < 0:
        logger.warning("Negative %s, falling back to default", name)
        return default
    return value


def get_active_deadline_buffer_seconds():
    """Read the Pod activeDeadlineSeconds buffer from the environment."""
    return _get_non_negative_int_env(
        "ACTIVE_DEADLINE_BUFFER_SECONDS",
        DEFAULT_ACTIVE_DEADLINE_BUFFER_SECONDS,
    )


def get_max_queue_wait_seconds():
    """Read how long a Job may wait to be scheduled from the environment."""
    return _get_non_negative_int_env(
        "MAX_QUEUE_WAIT_SECONDS", DEFAULT_MAX_QUEUE_WAIT_SECONDS
    )


ACTIVE_DEADLINE_BUFFER_SECONDS = get_active_deadline_buffer_seconds()
MAX_QUEUE_WAIT_SECONDS = get_max_queue_wait_seconds()


# A challenge on Spot has an On-Demand fallback nodegroup. EvalAI reports its
# name as the challenge's fallback_nodegroup_name while it exists, and
# on_demand_fallback while submissions may move to it. A submission moves to
# a new Job pinned to On-Demand nodes when its Spot Job used up its
# disruptions (see MAX_POD_DISRUPTIONS), or waited for a node for
# SPOT_CAPACITY_WAIT_SECONDS while no Spot node was up. Every other Job keeps
# off the fallback nodegroup. EKS labels every node of a managed nodegroup
# with its nodegroup's name and capacity type.
CAPACITY_TYPE_LABEL = "eks.amazonaws.com/capacityType"
NODEGROUP_LABEL = "eks.amazonaws.com/nodegroup"
SPOT = "SPOT"
ON_DEMAND = "ON_DEMAND"
# Names the On-Demand Job "submission-<pk>-on-demand". EvalAI's
# ON_DEMAND_JOB_NAME_SUFFIX in apps/jobs/code_upload_pending.py must match:
# the autoscale Lambda scales the fallback nodegroup for those submissions.
ON_DEMAND_JOB_NAME_SUFFIX = "-on-demand"
# Kubernetes deletes an On-Demand Job this long after it ends. A worker
# deletes it well before that once it is done with it; this removes one no
# poll will come back for, as the held Job of a refused move whose
# submission's message is gone: held until its deadline, it then fails.
ON_DEMAND_JOB_TTL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_SPOT_CAPACITY_WAIT_SECONDS = 30 * 60
SPOT_CAPACITY_WAIT_SECONDS = _get_non_negative_int_env(
    "SPOT_CAPACITY_WAIT_SECONDS", DEFAULT_SPOT_CAPACITY_WAIT_SECONDS
)
# How often the worker reads the challenge again, so a change of capacity
# type reaches it without a restart.
CHALLENGE_REFRESH_SECONDS = 5 * 60


# The static code-upload sidecar installs curl, then runs monitor_submission.sh,
# which looks for the submission's result file right away and then every
# SIDECAR_POLL_SECONDS, and uploads it with make_submission.sh when it appears.
# The GPU node is held until the upload, so the poll is short: looking for the
# file is all a poll does. Before uploading, the sidecar waits
# SIDECAR_FILE_SETTLE_SECONDS and skips the file if its size changed, so a
# file the submission is still writing is left for the next poll.
# The install is cut off after SIDECAR_STARTUP_TIMEOUT_SECONDS, after which the
# sidecar exits with an error, so it starts polling within that long of
# starting. Each upload attempt is cut off after SIDECAR_UPLOAD_TIMEOUT_SECONDS,
# and transient failures are retried SIDECAR_UPLOAD_RETRIES times,
# SIDECAR_UPLOAD_RETRY_DELAY_SECONDS apart, so an upload, settle wait
# included, ends within SIDECAR_UPLOAD_MAX_SECONDS. The sidecar exits 0 only once EvalAI accepted the
# upload, or the failure it reports at the time limit, and exits with an error
# when either request fails.
#
# Once both the submission container has exited and the sidecar is polling,
# the sidecar's next poll comes within its poll interval and its upload ends
# within SIDECAR_UPLOAD_MAX_SECONDS after that. While the sidecar runs, the
# worker waits that long, plus one more poll of slack for the polling loop's
# own timing, before failing a submission whose container has terminated. The
# poll interval is fixed in each Pod's environment when its Job is created:
# Pods created before it was shortened keep polling every
# LEGACY_SIDECAR_POLL_SECONDS, so the wait is worked out per Pod (see
# get_sidecar_poll_seconds).
SIDECAR_CONTAINER_NAME = "sidecar-container"
SIDECAR_STARTUP_TIMEOUT_SECONDS = 600
SIDECAR_POLL_SECONDS = 30
LEGACY_SIDECAR_POLL_SECONDS = 300
SIDECAR_FILE_SETTLE_SECONDS = 5
SIDECAR_UPLOAD_TIMEOUT_SECONDS = 120
SIDECAR_UPLOAD_RETRIES = 2
SIDECAR_UPLOAD_RETRY_DELAY_SECONDS = 5
SIDECAR_UPLOAD_MAX_SECONDS = (
    SIDECAR_FILE_SETTLE_SECONDS
    + (SIDECAR_UPLOAD_RETRIES + 1) * SIDECAR_UPLOAD_TIMEOUT_SECONDS
    + SIDECAR_UPLOAD_RETRIES * SIDECAR_UPLOAD_RETRY_DELAY_SECONDS
)


def get_sidecar_upload_grace_seconds(poll_seconds):
    """Return how long to leave a sidecar polling every poll_seconds."""
    return 2 * poll_seconds + SIDECAR_UPLOAD_MAX_SECONDS


SIDECAR_UPLOAD_GRACE_SECONDS = get_sidecar_upload_grace_seconds(
    SIDECAR_POLL_SECONDS
)
# A timed-out install exits 124, so the sidecar exits with an error and never
# runs monitor_submission.sh.
SIDECAR_COMMAND = (
    "timeout -k 10 {} sh -c 'apt update && apt install -y curl' && "
    "sh /evalai_scripts/monitor_submission.sh"
).format(SIDECAR_STARTUP_TIMEOUT_SECONDS)
# Set on the Pods of static Jobs to the sidecar's startup timeout. Jobs created
# before the timeout existed run a sidecar whose startup has no bound, and their
# Pods lack it: the worker then waits for as long as the sidecar runs.
SIDECAR_STARTUP_TIMEOUT_ANNOTATION = (
    "evalai.cloudcv.org/sidecar-startup-timeout-seconds"
)


# A Pod on a Spot node that AWS reclaims, or on a node that fails or is
# drained, is ended by Kubernetes rather than by the submission. Kubernetes
# marks it with a DisruptionTarget condition. The Job's pod failure policy
# counts such a Pod towards backoffLimit, so the Job runs the submission again
# on another node up to MAX_POD_DISRUPTIONS times, and fails the Job at once
# when any container exits with an error, as backoffLimit 0 did before. A
# Pod that failed with neither, such as one a node refused to admit, is
# counted too. Needs Kubernetes 1.26 or later, which every EKS version in
# support meets.
MAX_POD_DISRUPTIONS = 2
POD_FAILURE_POLICY = {
    "rules": [
        {
            "action": "Count",
            "onPodConditions": [
                {"type": "DisruptionTarget", "status": "True"}
            ],
        },
        {
            "action": "FailJob",
            "onExitCodes": {"operator": "NotIn", "values": [0]},
        },
    ]
}


def is_disrupted_pod(pod):
    """Return True if Kubernetes ended the Pod, not the submission.

    The Job replaces such a Pod while it has disruptions left, so its
    terminated containers do not end the submission.
    """
    conditions = (pod.status.conditions if pod.status else None) or []
    return any(
        condition.type == "DisruptionTarget" and condition.status == "True"
        for condition in conditions
    )


# A moved submission's On-Demand Job is created with its Pods held by this
# scheduling gate, which the scheduler ignores until it is removed, and the
# hold is removed only once EvalAI has recorded the move (see
# release_moved_job). A move that is refused, or never recorded, then
# leaves a Job that cannot run the submission a second time, and no worker
# needs to delete an On-Demand Job that another may still be recording.
MOVE_GATE = "eval.ai/on-demand-move"
# (connect, read) seconds for the calls that release a moved Job.
MOVE_REQUEST_TIMEOUT = (10, 30)


def _get_bool_env(name, default):
    """Read a true/false setting, falling back to its default."""
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    value = raw_value.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    logger.warning("Invalid %s, falling back to default", name)
    return default


# Submissions start in the order they were made, among those whose Jobs
# exist. Kubernetes' scheduler does
# not keep that order for Pods that wait for a node: each time a Pod does not
# fit, it goes back in line with a new timestamp, and the waiting Pods are
# tried again every five minutes. A Pod that has waited for hours can then
# lose a freed node to one created a minute before. So each new submission's
# Pod is created held by this scheduling gate, which the scheduler ignores
# until it is removed, and the worker removes it in turn (see
# SubmissionOrder). The worker creates a Job when SQS delivers its
# submission's message, and a standard queue delivers roughly, not
# strictly, in order: a submission whose message comes late can start one
# place late. SUBMISSIONS_IN_ORDER=false creates Pods without it and
# releases any Pod still held, as before this change. The gate is in the
# Job's template, so a Job made with it makes held Pods until it ends, as
# when its Pod loses a node: before running a worker that does not know the
# gate, keep one that does running with SUBMISSIONS_IN_ORDER=false until
# every Job made with the gate has ended.
SUBMISSION_ORDER_GATE = "eval.ai/submission-order"
SUBMISSION_RELEASED_AT_ANNOTATION = "eval.ai/released-at"
SUBMISSIONS_IN_ORDER = _get_bool_env("SUBMISSIONS_IN_ORDER", True)


def get_job_body(api_instance, job, hold=False, gates=()):
    """Return a Job as the request body, with its pod failure policy.

    The pinned kubernetes client has no model for podFailurePolicy or
    schedulingGates, so the Job is serialised to a dict and they are added
    to that.

    Arguments:
        hold {[bool]} -- True to create the Job's Pods held until their
            submission's turn (see SubmissionOrder)
        gates -- names of other scheduling gates to hold the Job's Pods with
    """
    body = api_instance.api_client.sanitize_for_serialization(job)
    body["spec"]["podFailurePolicy"] = POD_FAILURE_POLICY
    gates = list(gates)
    if hold:
        gates.append(SUBMISSION_ORDER_GATE)
    if gates:
        body["spec"]["template"]["spec"]["schedulingGates"] = [
            {"name": gate} for gate in gates
        ]
    return body


def get_sidecar_startup_timeout(pod):
    """Return the sidecar startup timeout a Pod was created with, or None.

    None means the Pod's Job predates the timeout, or the annotation cannot be
    read: the sidecar's startup is then treated as unbounded.
    """
    annotations = (pod.metadata.annotations if pod.metadata else None) or {}
    try:
        return int(annotations[SIDECAR_STARTUP_TIMEOUT_ANNOTATION])
    except (KeyError, TypeError, ValueError):
        return None


def get_sidecar_poll_seconds(pod):
    """Return how often a Pod's sidecar looks for the result, in seconds.

    It is the sidecar's SUBMISSION_TIME_DELTA, set when the Job was created,
    so a Pod created before the poll was shortened keeps the old interval.
    LEGACY_SIDECAR_POLL_SECONDS, the longest interval a sidecar has used, when
    the value is missing or cannot be read.
    """
    try:
        for container in pod.spec.containers or []:
            if container.name != SIDECAR_CONTAINER_NAME:
                continue
            for env in container.env or []:
                if env.name == "SUBMISSION_TIME_DELTA":
                    return int(env.value)
    except (AttributeError, TypeError, ValueError):
        pass
    return LEGACY_SIDECAR_POLL_SECONDS


def sidecar_has_handed_off(pods_list):
    """Return True if a listed Pod's sidecar exited 0.

    The sidecar exits 0 only once EvalAI accepted the predictions, or the
    failure it reports at the time limit, so the outcome is no longer the
    Job's to decide: failing the submission because the Job later failed
    would write FAILED over predictions that are being, or have been, scored.
    """
    for pod in getattr(pods_list, "items", None) or []:
        for status in (
            pod.status.container_statuses if pod.status else None
        ) or []:
            terminated = status.state.terminated if status.state else None
            if (
                status.name == SIDECAR_CONTAINER_NAME
                and terminated is not None
                and terminated.exit_code == 0
            ):
                return True
    return False


def sidecar_decides_outcome(
    container_statuses,
    finished_at,
    startup_timeout,
    now=None,
    poll_seconds=SIDECAR_POLL_SECONDS,
):
    """Return True if a pod's sidecar, not the worker, decides the outcome.

    The sidecar uploads the result for scoring, or marks the submission
    failed itself once the time limit passes. It exits 0 only after EvalAI
    accepted one of the two, and 1 when the request failed. An upload leaves
    the submission running until the evaluation worker scores it, so failing
    the submission while the sidecar can still upload, or after it has
    uploaded, would mark a successful submission FAILED. True when:

    - the sidecar exited 0: EvalAI has the result or the failure;
    - the sidecar has not started running yet, or its start time is
      unknown: it has not polled;
    - its startup has no known bound (startup_timeout is None, for a Job
      created before the timeout existed): it may still be starting; or
    - the sidecar is running and less than its upload grace (see
      get_sidecar_upload_grace_seconds, for a sidecar polling every
      poll_seconds) has passed since both the submission container finished and the
      sidecar's startup ended at the latest (startup_timeout seconds after
      it started): it may still be starting, uploading, or about to poll
      and upload.

    False when the pod has no sidecar, the sidecar exited with an error (its
    startup timed out, or the upload or the failure report did not go
    through), or it is still running past the grace period: it has polled
    since the container exited and found nothing to upload, so the
    submission can no longer succeed. A missing finish time is treated as
    past the grace period. Waiting is also bounded by the Pod's
    activeDeadlineSeconds, which ends the sidecar with an error.
    """
    sidecar = next(
        (
            status
            for status in container_statuses
            if status.name == SIDECAR_CONTAINER_NAME
        ),
        None,
    )
    if sidecar is None:
        return False
    state = sidecar.state
    if state is not None and state.terminated is not None:
        return state.terminated.exit_code == 0
    if finished_at is None:
        return False
    if startup_timeout is None:
        return True
    started_at = state.running.started_at if state and state.running else None
    if started_at is None:
        return True
    polling_by = max(
        finished_at, started_at + timedelta(seconds=startup_timeout)
    )
    now = now or datetime.now(timezone.utc)
    return (
        now - polling_by
    ).total_seconds() < get_sidecar_upload_grace_seconds(poll_seconds)


def get_active_deadline_seconds(submission_time_limit):
    """Return the Pod's activeDeadlineSeconds: the time limit plus a buffer.

    The Kubernetes API rejects a non-positive activeDeadlineSeconds, so the
    result is clamped to at least 1 to guard against a zero submission limit.
    """
    return max(1, int(submission_time_limit) + ACTIVE_DEADLINE_BUFFER_SECONDS)


def get_job_deadline_seconds(submission_time_limit):
    """Return the Job's activeDeadlineSeconds: queue wait plus Pod deadline."""
    return (
        get_active_deadline_seconds(submission_time_limit)
        + MAX_QUEUE_WAIT_SECONDS
    )


def get_job_status_update(
    submission_pk, submission_status, job_name, time_limit
):
    """Return the PATCH body reporting a submission's Job queued or running.

    Arguments:
        time_limit -- the Job's time limit in seconds, or None if unknown.
            EvalAI records when the Job must have ended from it, so a host
            changing the challenge's limit later cannot make the Job look
            stuck.
    """
    data = {
        "submission_status": submission_status,
        "submission": submission_pk,
        "job_name": job_name,
    }
    if time_limit is not None:
        data["submission_time_limit"] = time_limit
    return data


def get_pod_time_limit(pod):
    """Return the time limit a Job's pod was created with, or None.

    Every code-upload Job passes the limit its worker set its deadlines from
    as SUBMISSION_TIME_LIMIT. Reading it from the pod, not from this worker's
    own settings, is right even for a Job that a worker created before a
    restart, with a different limit.
    """
    try:
        containers = list(pod.spec.containers or []) + list(
            pod.spec.init_containers or []
        )
        for container in containers:
            for env in container.env or []:
                if env.name == "SUBMISSION_TIME_LIMIT":
                    return int(env.value)
    except (AttributeError, TypeError, ValueError):
        pass
    return None


def get_job_time_limit(job):
    """Return the time limit a Job, read as a dict, was created with, or
    None. As get_pod_time_limit, from its Pod template."""
    template_spec = ((job.get("spec") or {}).get("template") or {}).get(
        "spec"
    ) or {}
    containers = list(template_spec.get("containers") or []) + list(
        template_spec.get("initContainers") or []
    )
    for container in containers:
        for env in container.get("env") or []:
            if env.get("name") == "SUBMISSION_TIME_LIMIT":
                try:
                    return int(env.get("value"))
                except (TypeError, ValueError):
                    return None
    return None


def get_volume_mount_object(mount_path, name, read_only=False):
    volume_mount = client.V1VolumeMount(
        mount_path=mount_path, name=name, read_only=read_only
    )
    logger.info("Volume mount created at path: %s" % str(mount_path))
    return volume_mount


def get_volume_mount_list(mount_path, read_only=False):
    pvc_claim_name = "efs-claim"
    volume_mount = get_volume_mount_object(
        mount_path, pvc_claim_name, read_only
    )
    volume_mount_list = [volume_mount]
    return volume_mount_list


def get_volume_list():
    pvc_claim_name = "efs-claim"
    persistent_volume_claim = client.V1PersistentVolumeClaimVolumeSource(
        claim_name=pvc_claim_name
    )
    volume = client.V1Volume(
        persistent_volume_claim=persistent_volume_claim, name=pvc_claim_name
    )
    logger.info("Volume object created for '%s' pvc" % str(pvc_claim_name))
    volume_list = [volume]
    return volume_list


def get_empty_volume_object(volume_name):
    empty_dir = client.V1EmptyDirVolumeSource()
    volume = client.V1Volume(empty_dir=empty_dir, name=volume_name)
    return volume


def get_config_map_volume_object(config_map_name, volume_name):
    config_map = client.V1ConfigMapVolumeSource(name=config_map_name)
    volume = client.V1Volume(config_map=config_map, name=volume_name)
    return volume


def create_config_map_object(config_map_name, file_paths):
    # Configure ConfigMap metadata
    metadata = client.V1ObjectMeta(
        name=config_map_name,
    )
    config_data = {}
    for file_path in file_paths:
        file_name = os.path.basename(file_path)
        file_content = open(file_path, "r").read()
        config_data[file_name] = file_content
    # Instantiate the config_map object
    config_map = client.V1ConfigMap(
        api_version="v1", kind="ConfigMap", data=config_data, metadata=metadata
    )
    return config_map


def create_configmap(core_v1_api_instance, config_map):
    """Create the sidecar scripts' ConfigMap, or update its scripts.

    Jobs run the sidecar scripts from this ConfigMap, so a cluster whose
    ConfigMap predates a change to the scripts would keep running the old
    ones. When the ConfigMap exists with different scripts, its data is
    replaced; Pods already running read the new scripts from their next poll.
    """
    try:
        try:
            existing = core_v1_api_instance.read_namespaced_config_map(
                name=config_map.metadata.name, namespace="default"
            )
        except ApiException as e:
            if e.status != 404:
                raise
            core_v1_api_instance.create_namespaced_config_map(
                namespace="default",
                body=config_map,
            )
            return
        if existing.data != config_map.data:
            core_v1_api_instance.patch_namespaced_config_map(
                name=config_map.metadata.name,
                namespace="default",
                body={"data": config_map.data},
            )
            logger.info(
                "Updated the scripts in ConfigMap {}".format(
                    config_map.metadata.name
                )
            )
    except Exception as e:
        logger.exception(
            "Exception while creating configmap with error {}".format(e)
        )


def create_script_config_map(config_map_name):
    submission_script_file_path = (
        "/code/scripts/workers/code_upload_worker_utils/make_submission.sh"
    )
    monitor_submission_script_path = (
        "/code/scripts/workers/code_upload_worker_utils/monitor_submission.sh"
    )
    script_config_map = create_config_map_object(
        config_map_name,
        [submission_script_file_path, monitor_submission_script_path],
    )
    return script_config_map


# The init container reports each Pod's start, which also moves a running
# submission's deadline when the Pod replaces one Kubernetes ended. curl
# retries timeouts, refused connections and HTTP 408, 429 and 5xx responses.
# An HTTP error that outlasts the retries does not fail the Pod, which then
# runs without the report rather than not at all.
STARTED_AT_REPORT_RETRIES = 5
STARTED_AT_REPORT_RETRY_DELAY_SECONDS = 10
STARTED_AT_REPORT_TIMEOUT_SECONDS = 30


def get_submission_meta_update_curl(submission_pk):
    # Keep credentials out of the command in Job descriptions and suppress
    # the API response, which would otherwise become an init-container log.
    curl_request = (
        "curl --max-time {} --retry {} --retry-delay {} --retry-connrefused "
        '--location --request PATCH "$EVALAI_API_SERVER/api/jobs/submission/{}/update_started_at/" '
        '--header "Authorization: Bearer $AUTH_TOKEN" --silent --output /dev/null'
    ).format(
        STARTED_AT_REPORT_TIMEOUT_SECONDS,
        STARTED_AT_REPORT_RETRIES,
        STARTED_AT_REPORT_RETRY_DELAY_SECONDS,
        submission_pk,
    )
    return curl_request


def get_job_object(submission_pk, spec, capacity_type=None):
    """Function to instantiate the AWS EKS Job object

    Arguments:
        submission_pk {[int]} -- Submission id
        spec {[V1JobSpec]} -- Specification of deployment of job
        capacity_type {[string]} -- ON_DEMAND for a Job on a Spot
            challenge's On-Demand fallback nodegroup, which gets its own
            name; anything else keeps the usual name

    Returns:
        [AWS EKS Job class object] -- AWS EKS Job class object
    """

    name = "submission-{0}".format(submission_pk)
    if capacity_type == ON_DEMAND:
        name += ON_DEMAND_JOB_NAME_SUFFIX
        spec.ttl_seconds_after_finished = ON_DEMAND_JOB_TTL_SECONDS
    job = client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=client.V1ObjectMeta(name=name),
        spec=spec,
    )
    return job


def get_affinity(challenge, capacity_type):
    """Return the Pod affinity that keeps a Job off the challenge's On-Demand
    fallback nodegroup, or None.

    Every Job but a moved submission's On-Demand one keeps off it while it
    exists, ready or not: the autoscale Lambda scales it for moved
    submissions only, and its nodes bill at the On-Demand rate. Pinning
    such Jobs to Spot nodes instead would strand them while the main
    nodegroup is switched to or from Spot.
    """
    fallback_nodegroup_name = challenge.get("fallback_nodegroup_name")
    if capacity_type == ON_DEMAND or not fallback_nodegroup_name:
        return None
    return client.V1Affinity(
        node_affinity=client.V1NodeAffinity(
            required_during_scheduling_ignored_during_execution=(
                client.V1NodeSelector(
                    node_selector_terms=[
                        client.V1NodeSelectorTerm(
                            match_expressions=[
                                client.V1NodeSelectorRequirement(
                                    key=NODEGROUP_LABEL,
                                    operator="NotIn",
                                    values=[fallback_nodegroup_name],
                                )
                            ]
                        )
                    ]
                )
            )
        )
    )


def get_node_selector(capacity_type):
    """Return the Pod nodeSelector for a capacity type, or None."""
    if capacity_type is None:
        return None
    return {CAPACITY_TYPE_LABEL: capacity_type}


def get_init_container(submission_pk):
    curl_request = get_submission_meta_update_curl(submission_pk)
    # Configure init container
    init_container = client.V1Container(
        name="init-container",
        image="ubuntu",
        env=[
            client.V1EnvVar(name="AUTH_TOKEN", value=AUTH_TOKEN),
            client.V1EnvVar(name="EVALAI_API_SERVER", value=EVALAI_API_SERVER),
        ],
        command=[
            "/bin/bash",
            "-c",
            "apt update && apt install -y curl && {}".format(curl_request),
        ],
    )
    return init_container


def get_pods_from_job(api_instance, core_v1_api_instance, job_name):
    pods_list = []
    job_def = read_job(api_instance, job_name)
    if job_def:
        controller_uid = job_def.metadata.labels["controller-uid"]
        pod_label_selector = "controller-uid=" + controller_uid
        pods_list = core_v1_api_instance.list_namespaced_pod(
            namespace="default",
            label_selector=pod_label_selector,
            timeout_seconds=10,
        )

    return pods_list


def get_job_constraints(challenge):
    """Return the resource limits for the container that runs a submission.

    GPU jobs get one GPU and, when the challenge sets job_memory, a memory
    limit. Without a memory limit a submission can use all of the node's
    memory: the node then thrashes instead of killing the process, the kubelet
    stops responding, and the node sits NotReady, running nothing, until it is
    replaced. With the limit, a submission that needs too much memory is
    OOM-killed on its own and the node keeps working.

    CPU-only jobs get the challenge's job_cpu_cores and job_memory.
    """
    constraints = {}
    if not challenge.get("cpu_only_jobs"):
        constraints["nvidia.com/gpu"] = "1"
        if challenge.get("job_memory"):
            constraints["memory"] = challenge["job_memory"]
    else:
        constraints["cpu"] = challenge.get("job_cpu_cores")
        constraints["memory"] = challenge.get("job_memory")
    return constraints


def create_job_object(
    message, environment_image, challenge, capacity_type=None
):
    """Function to create the AWS EKS Job object

    Arguments:
        message {[dict]} -- Submission message from AWS SQS queue
        capacity_type {[string]} -- ON_DEMAND to pin the Job's Pods to
            On-Demand nodes, for a moved submission, or None (see
            get_affinity)

    Returns:
        [AWS EKS Job class object] -- AWS EKS Job class object
    """

    PYTHONUNBUFFERED_ENV = client.V1EnvVar(name="PYTHONUNBUFFERED", value="1")
    AUTH_TOKEN_ENV = client.V1EnvVar(name="AUTH_TOKEN", value=AUTH_TOKEN)
    EVALAI_API_SERVER_ENV = client.V1EnvVar(
        name="EVALAI_API_SERVER", value=EVALAI_API_SERVER
    )
    MESSAGE_BODY_ENV = client.V1EnvVar(name="BODY", value=json.dumps(message))
    submission_pk = message["submission_pk"]
    image = message["submitted_image_uri"]
    submission_meta = message["submission_meta"]
    SUBMISSION_TIME_LIMIT_ENV = client.V1EnvVar(
        name="SUBMISSION_TIME_LIMIT",
        value=str(submission_meta["submission_time_limit"]),
    )
    # Configure Pod agent container
    agent_container = client.V1Container(
        name="agent", image=image, env=[PYTHONUNBUFFERED_ENV]
    )
    volume_mount_list = get_volume_mount_list("/dataset")
    job_constraints = get_job_constraints(challenge)
    # Get init container
    init_container = get_init_container(submission_pk)
    # Configure Pod environment container
    environment_container = client.V1Container(
        name="environment",
        image=environment_image,
        env=[
            PYTHONUNBUFFERED_ENV,
            AUTH_TOKEN_ENV,
            EVALAI_API_SERVER_ENV,
            MESSAGE_BODY_ENV,
            SUBMISSION_TIME_LIMIT_ENV,
        ],
        resources=client.V1ResourceRequirements(limits=job_constraints),
        volume_mounts=volume_mount_list,
    )
    volume_list = get_volume_list()
    # Create and configurate a spec section
    template = client.V1PodTemplateSpec(
        metadata=client.V1ObjectMeta(labels={"app": "evaluation"}),
        spec=client.V1PodSpec(
            init_containers=[init_container],
            containers=[environment_container, agent_container],
            restart_policy="Never",
            volumes=volume_list,
            node_selector=get_node_selector(capacity_type),
            affinity=get_affinity(challenge, capacity_type),
            # Hard backstop for the time limit, counted from when the Pod is
            # placed on a node rather than from Job creation.
            active_deadline_seconds=get_active_deadline_seconds(
                submission_meta["submission_time_limit"]
            ),
        ),
    )
    # backoff_limit counts only Pods that Kubernetes ended (see
    # POD_FAILURE_POLICY, added by create_job): a failed or timed-out Pod
    # fails the submission instead of running the whole evaluation a second
    # time. activeDeadlineSeconds on the Job bounds how long it may wait to be
    # scheduled, and how long its retries may take.
    spec = client.V1JobSpec(
        backoff_limit=MAX_POD_DISRUPTIONS,
        template=template,
        active_deadline_seconds=get_job_deadline_seconds(
            submission_meta["submission_time_limit"]
        ),
    )
    # Instantiate the job object
    job = get_job_object(submission_pk, spec, capacity_type)
    return job


def create_static_code_upload_submission_job_object(
    message, challenge, capacity_type=None
):
    """Function to create the static code upload pod AWS EKS Job object

    Arguments:
        message {[dict]} -- Submission message from AWS SQS queue
        challenge {challenges.Challenge} - Challenge model for the related challenge
        capacity_type {[string]} -- ON_DEMAND to pin the Job's Pods to
            On-Demand nodes, for a moved submission, or None (see
            get_affinity)

    Returns:
        [AWS EKS Job class object] -- AWS EKS Job class object
    """

    PYTHONUNBUFFERED_ENV = client.V1EnvVar(name="PYTHONUNBUFFERED", value="1")
    # Used to create submission file by phase_pk and selecting dataset location
    submission_pk = message["submission_pk"]
    challenge_pk = message["challenge_pk"]
    phase_pk = message["phase_pk"]
    submission_meta = message["submission_meta"]
    SUBMISSION_PK_ENV = client.V1EnvVar(
        name="SUBMISSION_PK", value=str(submission_pk)
    )
    CHALLENGE_PK_ENV = client.V1EnvVar(
        name="CHALLENGE_PK", value=str(challenge_pk)
    )
    PHASE_PK_ENV = client.V1EnvVar(name="PHASE_PK", value=str(phase_pk))
    # Using Default value 1 day = 86400s as Time Limit.
    SUBMISSION_TIME_LIMIT_ENV = client.V1EnvVar(
        name="SUBMISSION_TIME_LIMIT",
        value=str(submission_meta["submission_time_limit"]),
    )
    SUBMISSION_TIME_DELTA_ENV = client.V1EnvVar(
        name="SUBMISSION_TIME_DELTA", value=str(SIDECAR_POLL_SECONDS)
    )
    # The sidecar's upload bounds, from the constants the worker waits on.
    SUBMISSION_UPLOAD_ENV = [
        client.V1EnvVar(
            name="SUBMISSION_FILE_SETTLE_SECONDS",
            value=str(SIDECAR_FILE_SETTLE_SECONDS),
        ),
        client.V1EnvVar(
            name="SUBMISSION_UPLOAD_TIMEOUT",
            value=str(SIDECAR_UPLOAD_TIMEOUT_SECONDS),
        ),
        client.V1EnvVar(
            name="SUBMISSION_UPLOAD_RETRIES", value=str(SIDECAR_UPLOAD_RETRIES)
        ),
        client.V1EnvVar(
            name="SUBMISSION_UPLOAD_RETRY_DELAY",
            value=str(SIDECAR_UPLOAD_RETRY_DELAY_SECONDS),
        ),
    ]
    AUTH_TOKEN_ENV = client.V1EnvVar(name="AUTH_TOKEN", value=AUTH_TOKEN)
    EVALAI_API_SERVER_ENV = client.V1EnvVar(
        name="EVALAI_API_SERVER", value=EVALAI_API_SERVER
    )
    image = message["submitted_image_uri"]
    job_constraints = get_job_constraints(challenge)
    # Get init container
    init_container = get_init_container(submission_pk)
    # Get dataset volume and volume mounts
    volume_mount_list = get_volume_mount_list("/dataset", True)
    volume_list = get_volume_list()
    script_volume_name = "evalai-scripts"
    script_volume = get_config_map_volume_object(
        script_config_map_name, script_volume_name
    )
    volume_list.append(script_volume)
    script_volume_mount = get_volume_mount_object(
        "/evalai_scripts", script_volume_name, True
    )
    volume_mount_list.append(script_volume_mount)
    # Create and Mount submission Volume
    submission_path = "/submission"
    SUBMISSION_PATH_ENV = client.V1EnvVar(
        name="SUBMISSION_PATH", value=submission_path
    )
    submission_volume_name = "submissions-dir"
    submission_volume = get_empty_volume_object(submission_volume_name)
    volume_list.append(submission_volume)
    submission_volume_mount = get_volume_mount_object(
        submission_path, submission_volume_name
    )
    volume_mount_list.append(submission_volume_mount)
    # Configure Pod submission container
    submission_container = client.V1Container(
        name="submission",
        image=image,
        env=[
            PYTHONUNBUFFERED_ENV,
            SUBMISSION_PATH_ENV,
            CHALLENGE_PK_ENV,
            PHASE_PK_ENV,
        ],
        resources=client.V1ResourceRequirements(limits=job_constraints),
        volume_mounts=volume_mount_list,
    )
    # Configure Pod sidecar container
    sidecar_container = client.V1Container(
        name=SIDECAR_CONTAINER_NAME,
        image="ubuntu:latest",
        command=[
            "/bin/sh",
            "-c",
            SIDECAR_COMMAND,
        ],
        env=[
            SUBMISSION_PATH_ENV,
            CHALLENGE_PK_ENV,
            PHASE_PK_ENV,
            SUBMISSION_PK_ENV,
            AUTH_TOKEN_ENV,
            EVALAI_API_SERVER_ENV,
            SUBMISSION_TIME_LIMIT_ENV,
            SUBMISSION_TIME_DELTA_ENV,
            *SUBMISSION_UPLOAD_ENV,
        ],
        volume_mounts=volume_mount_list,
    )
    # Create and configurate a spec section
    template = client.V1PodTemplateSpec(
        metadata=client.V1ObjectMeta(
            labels={"app": "evaluation"},
            annotations={
                SIDECAR_STARTUP_TIMEOUT_ANNOTATION: str(
                    SIDECAR_STARTUP_TIMEOUT_SECONDS
                )
            },
        ),
        spec=client.V1PodSpec(
            init_containers=[init_container],
            containers=[sidecar_container, submission_container],
            restart_policy="Never",
            termination_grace_period_seconds=600,
            volumes=volume_list,
            node_selector=get_node_selector(capacity_type),
            affinity=get_affinity(challenge, capacity_type),
            # Hard backstop for the time limit, counted from when the Pod is
            # placed on a node rather than from Job creation. Worst-case GPU
            # time is this deadline plus termination_grace_period_seconds
            # (600 above): once the deadline is hit, Kubernetes SIGTERMs the
            # Pod and waits up to the grace period before SIGKILL, so the
            # sidecar can PUT the "failed" status before it is torn down.
            active_deadline_seconds=get_active_deadline_seconds(
                submission_meta["submission_time_limit"]
            ),
        ),
    )
    # backoff_limit counts only Pods that Kubernetes ended (see
    # POD_FAILURE_POLICY, added by create_job): a failed or timed-out Pod
    # fails the submission instead of running the whole evaluation a second
    # time. activeDeadlineSeconds on the Job bounds how long it may wait to be
    # scheduled, and how long its retries may take.
    spec = client.V1JobSpec(
        backoff_limit=MAX_POD_DISRUPTIONS,
        template=template,
        active_deadline_seconds=get_job_deadline_seconds(
            submission_meta["submission_time_limit"]
        ),
    )
    # Instantiate the job object
    job = get_job_object(submission_pk, spec, capacity_type)
    return job


def create_job(api_instance, job, hold=False, gates=()):
    """Function to create a job on AWS EKS cluster

    Arguments:
        api_instance {[AWS EKS API object]} -- API object for creating job
        job {[AWS EKS job object]} -- Job object returned after running create_job_object fucntion
        hold {[bool]} -- True to hold the Job's Pods until their
            submission's turn (see SubmissionOrder)
        gates -- names of other scheduling gates to hold the Job's Pods with

    Returns:
        [V1Job object] -- [AWS EKS V1Job]
        For reference: https://github.com/kubernetes-client/python/blob/master/kubernetes/docs/V1Job.md
    """
    api_response = api_instance.create_namespaced_job(
        body=get_job_body(api_instance, job, hold=hold, gates=gates),
        namespace="default",
        pretty=True,
    )
    logger.info("Job created with status='%s'" % str(api_response.status))
    return api_response


def delete_job(api_instance, job_name, uid=None):
    """Function to delete a job on AWS EKS cluster

    Arguments:
        api_instance {[AWS EKS API object]} -- API object for deleting job
        job_name {[string]} -- Name of the job to be terminated
        uid -- given, delete only the Job with this UID: Kubernetes answers
            409 if the Job by that name is another one, made since

    Raises:
        ApiException: as from Kubernetes
    """
    api_response = api_instance.delete_namespaced_job(
        name=job_name,
        namespace="default",
        body=client.V1DeleteOptions(
            propagation_policy="Foreground",
            grace_period_seconds=5,
            preconditions=(
                client.V1Preconditions(uid=uid) if uid is not None else None
            ),
        ),
    )
    logger.info("Job deleted with status='%s'" % str(api_response.status))


def build_job_object(body, challenge_phase, challenge, capacity_type):
    """Return the Job object for a submission message.

    Arguments:
        body {[dict]} -- Submission message body from AWS SQS Queue
        challenge_phase {[dict]} -- The submission's challenge phase
        challenge {[dict]} -- The challenge this worker serves
        capacity_type {[string]} -- ON_DEMAND or None, see get_affinity
    """
    if body.get("is_static_dataset_code_upload_submission"):
        return create_static_code_upload_submission_job_object(
            body, challenge, capacity_type
        )
    return create_job_object(
        body,
        challenge_phase.get("environment_image"),
        challenge,
        capacity_type,
    )


def process_submission_callback(
    api_instance, body, challenge_phase, challenge, evalai
):
    """Function to process submission message from SQS Queue

    Arguments:
        body {[dict]} -- Submission message body from AWS SQS Queue
        evalai {[EvalAI class object]} -- EvalAI class object imported from worker_utils
    """
    try:
        logger.info("Received submission message")
        # A new Job is never pinned to a capacity type (see get_affinity).
        job = build_job_object(body, challenge_phase, challenge, None)
        response = create_job(
            api_instance, job, hold=submission_order.holds_new_jobs()
        )
        # This worker just created the Job, from its own time limit.
        submission_data = get_job_status_update(
            body["submission_pk"],
            "queued",
            response.metadata.name,
            (body.get("submission_meta") or {}).get("submission_time_limit"),
        )
        evalai.update_submission_status(submission_data, body["challenge_pk"])
    except Exception as exc:
        # A rejected Job can include its environment in the API error body.
        logger.error(
            "Failed to process submission message (%s)", type(exc).__name__
        )


def get_api_object(cluster_name, cluster_endpoint, challenge, evalai):
    configuration = client.Configuration()
    aws_eks_api = evalai.get_aws_eks_bearer_token(challenge.get("id"))
    configuration.host = cluster_endpoint
    configuration.verify_ssl = True
    configuration.ssl_ca_cert = "/code/scripts/workers/certificate.crt"
    configuration.api_key["authorization"] = aws_eks_api[
        "aws_eks_bearer_token"
    ]
    configuration.api_key_prefix["authorization"] = "Bearer"
    api_instance = client.BatchV1Api(client.ApiClient(configuration))
    return api_instance


def get_api_client(
    cluster_name, cluster_endpoint, challenge, evalai, timeout=None
):
    """Return a kubernetes ApiClient for the challenge's cluster.

    Arguments:
        timeout -- (connect, read) seconds for the EKS token request to
            EvalAI, or None to wait as long as it takes
    """
    configuration = client.Configuration()
    if timeout is None:
        aws_eks_api = evalai.get_aws_eks_bearer_token(challenge.get("id"))
    else:
        aws_eks_api = evalai.get_aws_eks_bearer_token(
            challenge.get("id"), timeout=timeout
        )
    configuration.host = cluster_endpoint
    configuration.verify_ssl = True
    configuration.ssl_ca_cert = "/code/scripts/workers/certificate.crt"
    configuration.api_key["authorization"] = aws_eks_api[
        "aws_eks_bearer_token"
    ]
    configuration.api_key_prefix["authorization"] = "Bearer"
    api_instance = client.ApiClient(configuration)
    return api_instance


def get_core_v1_api_object(cluster_name, cluster_endpoint, challenge, evalai):
    configuration = client.Configuration()
    aws_eks_api = evalai.get_aws_eks_bearer_token(challenge.get("id"))
    configuration.host = cluster_endpoint
    configuration.verify_ssl = True
    configuration.ssl_ca_cert = "/code/scripts/workers/certificate.crt"
    configuration.api_key["authorization"] = aws_eks_api[
        "aws_eks_bearer_token"
    ]
    configuration.api_key_prefix["authorization"] = "Bearer"
    api_instance = client.CoreV1Api(client.ApiClient(configuration))
    return api_instance


def get_running_jobs(api_instance):
    """Function to get all the current jobs on AWS EKS cluster
    Arguments:
        api_instance {[AWS EKS API object]} -- API object for deleting job
    """
    namespace = "default"
    try:
        api_response = api_instance.list_namespaced_job(namespace)
    except ApiException as e:
        logger.exception("Exception while receiving running Jobs{}".format(e))
    return api_response


def read_job(api_instance, job_name):
    """Function to get the status of a running job on AWS EKS cluster
    Arguments:
        api_instance {[AWS EKS API object]} -- API object for deleting job
    """
    namespace = "default"
    try:
        api_response = api_instance.read_namespaced_job(job_name, namespace)
    except ApiException as e:
        logger.exception("Exception while reading Job with error {}".format(e))
        return None
    return api_response


def has_started_pod(pods_list):
    """Return True if any of a Job's Pods reports container statuses.

    A Pod reports container statuses once it is on a node. Before that there
    are none, and there may be no Pod at all: the Job controller may not have
    created it yet, and Pods are deleted when the Job exceeds
    activeDeadlineSeconds or loses its node. A V1PodList defines neither
    __bool__ nor __len__, so it is truthy even with no items.
    """
    return bool(
        pods_list
        and pods_list.items
        and any(
            pod.status and pod.status.container_statuses
            for pod in pods_list.items
        )
    )


def get_job_failure_reason(job):
    """Return why a Job failed, or None if it has not failed.

    The Job controller marks a Job Failed when it runs past its
    activeDeadlineSeconds or uses up its backoffLimit. Recent Kubernetes
    versions first add FailureTarget and add Failed once the Job's Pods have
    stopped, so only Failed counts: a Job that is still stopping does not.
    """
    if job is None or job.status is None:
        return None
    for condition in job.status.conditions or []:
        if condition.type == "Failed" and condition.status == "True":
            parts = [p for p in (condition.reason, condition.message) if p]
            return ": ".join(parts) or "Job failed"
    return None


def cleanup_submission(
    api_instance,
    evalai,
    job_name,
    submission_pk,
    challenge_pk,
    phase_pk,
    stderr,
    environment_log,
    message,
    queue_name,
    is_remote,
):
    """Function to update status of submission to EvalAi, Delete corrosponding job from cluster and message from SQS.
    Arguments:
        api_instance {[AWS EKS API object]} -- API object for deleting job
        evalai {[EvalAI class object]} -- EvalAI class object imported from worker_utils
        job_name {[string]} -- Name of the job to be terminated
        submission_pk {[int]} -- Submission id
        challenge_pk {[int]} -- Challenge id
        phase_pk {[int]} -- Challenge Phase id
        stderr {[string]} -- Reason of failure for submission/job
        environment_log {[string]} -- Reason of failure for submission/job from environment (code upload challenges only)
        message {[dict]} -- Submission message from AWS SQS queue
        queue_name {[string]} -- Submission SQS queue name
        is_remote {[int]} -- Whether the challenge is remote evaluation
    """
    try:
        submission_data = {
            "challenge_phase": phase_pk,
            "submission": submission_pk,
            "stdout": "",
            "stderr": stderr,
            "environment_log": environment_log,
            "submission_status": "FAILED",
            "result": "[]",
            "metadata": "",
            # EvalAI ignores the report if the submission has moved on
            # meanwhile: handed its predictions over for scoring, finished
            # or been cancelled.
            "job_failure": "true",
            # And refuses it if the submission now runs as another Job, as
            # when another worker moved it to On-Demand after this poll
            # read it.
            "job_name": job_name,
        }
        try:
            evalai.update_submission_data(
                submission_data, challenge_pk, phase_pk
            )
        except HTTPError as e:
            if e.response is None or e.response.status_code != 409:
                raise
            # The submission and its message belong to its new Job.
            logger.info(
                "Submission {} has moved on from Job {} since this poll "
                "read it. Leaving it to the next poll.".format(
                    submission_pk, job_name
                )
            )
            return
        # EvalAI has recorded the failure, or found that the submission's
        # outcome no longer depends on this Job, which is still its latest:
        # it refuses a report about any other Job first (409, above). It
        # checks moves under the same row lock, so no move can be recorded
        # any more, and a Job a move left beside this one can go. Until
        # Kubernetes takes its delete, the message stays for the next poll.
        left_deleted = delete_jobs_left_by_moves(api_instance, job_name)
        try:
            delete_job(api_instance, job_name)
        except Exception as e:
            logger.exception("Failed to delete submission job: {}".format(e))
        if not left_deleted:
            return
        message_receipt_handle = message.get("receipt_handle")
        if message_receipt_handle:
            evalai.delete_message_from_sqs_queue(message_receipt_handle)
    except Exception as e:
        logger.exception(
            "Exception while cleanup Submission {}:  {}".format(
                submission_pk, e
            )
        )


def update_failed_jobs_and_send_logs(
    api_instance,
    core_v1_api_instance,
    evalai,
    job_name,
    submission_pk,
    challenge_pk,
    phase_pk,
    message,
    queue_name,
    is_remote,
    disable_logs,
):
    """Function to inspect a running submission's Job and fail it if it is done.

    Reads every one of the Job's pods, collects the logs of any terminated
    agent, submission or environment container, and hands off to
    cleanup_submission when the submission can no longer make progress: the
    Job is missing, the Job failed and owns no pod, or a container has
    terminated. A terminated container does not end the submission while its
    pod's sidecar can still upload the result or has uploaded it (see
    sidecar_decides_outcome), or when Kubernetes ended its pod (see
    is_disrupted_pod): the Job then runs the submission in a new pod, unless
    it has run out of disruptions and failed. A Job that owns no pod and has
    not failed is about to create one. When the phase disables logs, a terminated
    container does not end the submission; only a missing Job or pod does.
    Pods that exist but are still pending a node are left alone so the next
    poll can pick them up.

    Arguments:
        api_instance {[AWS EKS API object]} -- API object for reading the job
        core_v1_api_instance {[AWS EKS CoreV1 API object]} -- API object for reading pods and their logs
        evalai {[EvalAI class object]} -- EvalAI class object imported from worker_utils
        job_name {[string]} -- Name of the job to inspect
        submission_pk {[int]} -- Submission id
        challenge_pk {[int]} -- Challenge id
        phase_pk {[int]} -- Challenge Phase id
        message {[dict]} -- Submission message from AWS SQS queue
        queue_name {[string]} -- Submission SQS queue name
        is_remote {[int]} -- Whether the challenge is remote evaluation
        disable_logs {[bool]} -- Whether the challenge phase suppresses submission logs
    """
    clean_submission = False
    code_upload_environment_error = "Submission Job Failed."
    submission_error = "Submission Job Failed."
    try:
        pods_list = get_pods_from_job(
            api_instance, core_v1_api_instance, job_name
        )
        if pods_list and not pods_list.items:
            # The Job exists but owns no Pod. Kubernetes deletes the active
            # Pods when activeDeadlineSeconds expires, and Pods are garbage
            # collected when their node is removed. Unless the Job then
            # replaces them, it has failed, and a running submission whose
            # Pods are gone cannot make progress: fail it rather than poll a
            # Job that will never report again. A Job that has not failed is
            # between a disrupted Pod and its replacement.
            if get_job_failure_reason(read_job(api_instance, job_name)):
                logger.info(
                    "No pods found for job {}, submission {}. The job exists "
                    "but its pods were deleted or never created. Marking "
                    "submission failed.".format(job_name, submission_pk)
                )
                clean_submission = True
            else:
                logger.info(
                    "No pods found for job {}, submission {}, and the job "
                    "has not failed. Waiting for it to replace its "
                    "pod.".format(job_name, submission_pk)
                )
        elif pods_list and disable_logs:
            # With logs disabled the worker does not end a running submission
            # on a terminated container: a static code-upload submission
            # container can exit before its sidecar uploads the result, and
            # failing it then would mark a successful submission FAILED. A
            # failed Job runs nothing more, so it still ends the submission,
            # without logs, unless a sidecar handed the outcome over.
            code_upload_environment_error = None
            submission_error = None
            job_failure_reason = get_job_failure_reason(
                read_job(api_instance, job_name)
            )
            if job_failure_reason and not sidecar_has_handed_off(pods_list):
                logger.info(
                    "Job {} of submission {} failed ({}). Marking submission "
                    "failed.".format(
                        job_name, submission_pk, job_failure_reason
                    )
                )
                clean_submission = True
        elif pods_list:
            # Inspect every Pod, the same set has_started_pod accepts: the
            # first listed Pod may not have started while another one has.
            # A Pod that Kubernetes ended counts as disrupted whether or not
            # its containers had started.
            disrupted_pods = []
            started_pods = []
            for pod in pods_list.items:
                if is_disrupted_pod(pod):
                    # The Job runs the submission again in a new Pod, or
                    # fails if this was its last disruption.
                    logger.info(
                        "Pod {} of submission {} was ended by Kubernetes, "
                        "not by the submission.".format(
                            pod.metadata.name, submission_pk
                        )
                    )
                    disrupted_pods.append(pod)
                elif pod.status and pod.status.container_statuses:
                    started_pods.append(pod)
            if not started_pods and not disrupted_pods:
                # Prevents monitoring when Job created with pending pods state
                # (not assigned to node)
                logger.info(
                    "Job pods in pending state, waiting for node assignment for submission {}".format(
                        submission_pk
                    )
                )
            for pod in started_pods:
                for container in pod.status.container_statuses:
                    if (
                        container.name
                        not in ("agent", "submission", "environment")
                        or container.state.terminated is None
                    ):
                        continue
                    if sidecar_decides_outcome(
                        pod.status.container_statuses,
                        container.state.terminated.finished_at,
                        get_sidecar_startup_timeout(pod),
                        poll_seconds=get_sidecar_poll_seconds(pod),
                    ):
                        # Failing now would write FAILED over a result the
                        # sidecar has uploaded or may still upload, and
                        # delete the Job under it.
                        logger.info(
                            "Container {} of submission {} has terminated; "
                            "leaving the outcome to the sidecar's "
                            "upload.".format(container.name, submission_pk)
                        )
                        continue
                    try:
                        pod_log_response = (
                            core_v1_api_instance.read_namespaced_pod_log(
                                name=pod.metadata.name,
                                namespace="default",
                                _return_http_data_only=True,
                                _preload_content=False,
                                container=container.name,
                            )
                        )
                        # Redact first so the tail cannot drop the name of a
                        # variable while retaining the value on that line.
                        redact = WorkerLogRedactor((AUTH_TOKEN,))
                        pod_log = redact(
                            pod_log_response.data.decode(
                                "utf-8", errors="replace"
                            )
                        )[-10000:]
                        clean_submission = True
                        if container.name == "environment":
                            code_upload_environment_error = pod_log
                        else:
                            submission_error = pod_log
                    except client.rest.ApiException as e:
                        logger.exception(
                            "Exception while reading Job logs {}".format(e)
                        )
            if (
                disrupted_pods
                and not clean_submission
                and not sidecar_has_handed_off(pods_list)
            ):
                # A Pod the kubelet evicted stays listed after the Job has
                # run out of disruptions, so the Job's own status decides,
                # unless a sidecar already handed the outcome over.
                job_failure_reason = get_job_failure_reason(
                    read_job(api_instance, job_name)
                )
                if job_failure_reason:
                    logger.info(
                        "Job {} of submission {} failed after its pods "
                        "were disrupted ({}). Marking submission "
                        "failed.".format(
                            job_name, submission_pk, job_failure_reason
                        )
                    )
                    clean_submission = True
        else:
            logger.exception(
                "Exception while reading Job {}, does not exist.".format(
                    job_name
                )
            )
            clean_submission = True
    except Exception as e:
        logger.exception("Exception while reading Job {}".format(e))
        clean_submission = True
    if clean_submission:
        cleanup_submission(
            api_instance,
            evalai,
            job_name,
            submission_pk,
            challenge_pk,
            phase_pk,
            submission_error,
            code_upload_environment_error,
            message,
            queue_name,
            is_remote,
        )


def is_awaiting_scoring(challenge, submission):
    """Return True if a static code-upload submission's run has handed off.

    The sidecar uploads the predictions as submission_input_file, and the
    submission stays running until the scoring worker scores them. A re-run
    creates a new submission and a resume clears the file, so a file that is
    set belongs to this run. From then on the outcome is the scoring
    worker's: the Job may still fail, or be gone, without failing the
    submission. Matches awaiting_scoring_filter on the server.
    """
    # Older APIs only supplied the file. Prefer the explicit handoff flag so
    # deployments can stop returning file URLs to this worker.
    return bool(
        challenge.get("is_static_dataset_code_upload")
        and submission.get(
            "awaiting_scoring", submission.get("submission_input_file")
        )
    )


def is_spot_job(challenge, job_name):
    """Return True if a Job may move to the On-Demand fallback nodegroup.

    That is any Job of a challenge with the fallback that is not already an
    On-Demand Job. A Job created before the fallback existed is not pinned
    to Spot, but runs on the challenge's only nodegroup, which is Spot.
    """
    return bool(
        challenge.get("on_demand_fallback")
        and job_name
        and not job_name.endswith(ON_DEMAND_JOB_NAME_SUFFIX)
    )


def has_used_up_disruptions(job):
    """Return True if a Job failed because Kubernetes kept ending its Pods.

    The pod failure policy fails a Job at once, with reason PodFailurePolicy,
    when a submission exits with an error. BackoffLimitExceeded means
    Kubernetes ended MAX_POD_DISRUPTIONS + 1 of its Pods instead, as when
    AWS reclaims Spot nodes.
    """
    if job is None or job.status is None:
        return False
    return any(
        condition.type == "Failed"
        and condition.status == "True"
        and condition.reason == "BackoffLimitExceeded"
        for condition in job.status.conditions or []
    )


def is_waiting_for_node(pods_list):
    """Return True if a Job's Pod waits for a node and none of its Pods has one.

    A Pod that has ended, such as one Kubernetes ended when its node went
    away, does not count. With no Pod at all, the Job is between Pods.
    """
    waiting = False
    for pod in (pods_list.items if pods_list else None) or []:
        if pod.status and pod.status.phase in ("Succeeded", "Failed"):
            continue
        if pod.spec and pod.spec.node_name:
            return False
        waiting = True
    return waiting


def get_node_wait_start(pods_list):
    """Return when a Job's current wait for a node began, or None.

    That is when its newest Pod that has not ended was created. A Pod that
    ran on a node and was ended, as when AWS reclaims a Spot node, does not
    count: its replacement starts a new wait.
    """
    starts = [
        pod.metadata.creation_timestamp
        for pod in (pods_list.items if pods_list else None) or []
        if not (pod.status and pod.status.phase in ("Succeeded", "Failed"))
        and pod.metadata
        and pod.metadata.creation_timestamp
    ]
    return max(starts) if starts else None


def is_ready_for_jobs(node):
    """Return True if a node is Ready and not cordoned."""
    if node.spec and node.spec.unschedulable:
        return False
    conditions = (node.status.conditions if node.status else None) or []
    return any(
        condition.type == "Ready" and condition.status == "True"
        for condition in conditions
    )


class SpotCapacityWatch:
    """Remember since when no Spot node has been ready to run a Job.

    Kept in memory: after a restart the worker starts counting again, which
    only delays a move to On-Demand.
    """

    def __init__(self):
        self.unavailable_since = None

    def get_unavailable_since(self, core_v1_api_instance, now):
        """Return since when no Spot node has been ready, or None.

        Raises ApiException when the nodes cannot be listed.
        """
        nodes = core_v1_api_instance.list_node(
            label_selector="{}={}".format(CAPACITY_TYPE_LABEL, SPOT),
            timeout_seconds=10,
        )
        if any(is_ready_for_jobs(node) for node in nodes.items or []):
            self.unavailable_since = None
        elif self.unavailable_since is None:
            self.unavailable_since = now
        return self.unavailable_since


spot_capacity_watch = SpotCapacityWatch()


def get_on_demand_move_reason(
    api_instance, core_v1_api_instance, challenge, job_name, now=None
):
    """Return why a submission's Spot Job should move to On-Demand, or None.

    It moves when the Job used up its disruptions, or when it has waited for
    a node for SPOT_CAPACITY_WAIT_SECONDS while no Spot node was ready, or at
    once while no Spot node is ready and EvalAI reports that the AWS
    account's Spot quota refuses them (spot_quota_exceeded). A Job waiting
    while a Spot node is up is waiting for its turn, not for Spot capacity,
    and stays.
    """
    if not is_spot_job(challenge, job_name):
        return None
    job = read_job(api_instance, job_name)
    if job is None:
        return None
    if has_used_up_disruptions(job):
        return "Kubernetes ended its Pod {} times".format(
            MAX_POD_DISRUPTIONS + 1
        )
    if get_job_failure_reason(job):
        # Failed for another reason, such as its deadline or the
        # submission's own error: handled as on any challenge.
        return None
    pods_list = get_pods_from_job(api_instance, core_v1_api_instance, job_name)
    if not is_waiting_for_node(pods_list):
        return None
    now = now or datetime.now(timezone.utc)
    try:
        unavailable_since = spot_capacity_watch.get_unavailable_since(
            core_v1_api_instance, now
        )
    except ApiException as e:
        logger.exception("Could not list the Spot nodes: {}".format(e))
        return None
    if unavailable_since is None:
        return None
    if challenge.get("spot_quota_exceeded"):
        # EvalAI saw the AWS account's Spot quota refuse this challenge's
        # Spot nodes, which waiting does not change.
        return (
            "no Spot node can start: the AWS account's Spot vCPU quota is "
            "too small"
        )
    # The watch is only checked while some Job waits, so it can miss a
    # Spot node that came and went. Counting from the start of this Job's
    # current wait keeps time it spent running from counting as waiting.
    wait_start = get_node_wait_start(pods_list) or (
        job.metadata.creation_timestamp if job.metadata else None
    )
    waiting_since = max(unavailable_since, wait_start or unavailable_since)
    waited = (now - waiting_since).total_seconds()
    if waited < SPOT_CAPACITY_WAIT_SECONDS:
        return None
    return "it waited {} minutes for a node with no Spot node up".format(
        int(waited // 60)
    )


class RecentNames:
    """A set of at most max_size names that forgets the oldest first."""

    def __init__(self, max_size):
        self.max_size = max_size
        self._names = OrderedDict()

    def __contains__(self, name):
        return name in self._names

    def __len__(self):
        return len(self._names)

    def add(self, name):
        self._names[name] = None
        self._names.move_to_end(name)
        while len(self._names) > self.max_size:
            self._names.popitem(last=False)

    def discard(self, name):
        self._names.pop(name, None)

    def clear(self):
        self._names.clear()


# The On-Demand Jobs of moved submissions whose Spot Job this worker saw
# deleted, or found missing, so that it stops deleting it: nothing makes a
# Spot Job again once its submission has moved. Kept in memory and bounded:
# a name forgotten, or lost in a restart, costs one more delete. Spot Jobs
# are never kept here: another worker's move can put an On-Demand Job beside
# one at any time.
jobs_left_by_moves_deleted = RecentNames(10000)


def get_job_left_by_moves(job_name):
    """Return the Job a move to On-Demand may have left beside a
    submission's latest Job, or None.

    For an On-Demand Job, the Spot Job it replaced: move_to_on_demand
    deletes it once EvalAI records the move, but that delete can fail, and
    never runs if EvalAI saved the move but its response was lost. It can
    run the submission a second time. For any other Job, the On-Demand Job
    of a move that EvalAI refused or never recorded: held by MOVE_GATE, it
    cannot run, and goes once the submission has ended.
    """
    if not job_name:
        return None
    if job_name.endswith(ON_DEMAND_JOB_NAME_SUFFIX):
        return job_name[: -len(ON_DEMAND_JOB_NAME_SUFFIX)]
    return job_name + ON_DEMAND_JOB_NAME_SUFFIX


def delete_job_if_present(api_instance, job_name, uid=None):
    """Delete a Job, if it is there.

    Arguments:
        uid -- given, delete only the Job with this UID, one that was read:
            a Job made since under the same name stays

    Returns:
        {bool} -- False if Kubernetes refused the delete, True once it took
            it or found no such Job, or, given uid, only another one
    """
    try:
        if uid is None:
            delete_job(api_instance, job_name)
        else:
            delete_job(api_instance, job_name, uid=uid)
    except ApiException as e:
        if e.status == 409 and uid is not None:
            logger.info(
                "Job {} was made again since it was read. Leaving the new "
                "one.".format(job_name)
            )
        elif e.status != 404:
            logger.error(
                "Job {} could not be deleted and may still run: {}".format(
                    job_name, e
                )
            )
            return False
    return True


def find_job(api_instance, job_name):
    """Return a Job as a dict, or None if there is no such Job.

    Read raw: the pinned kubernetes client has no model for schedulingGates
    and would drop the template's.

    Raises:
        ApiException: for an error other than the Job not being found
    """
    try:
        response = api_instance.read_namespaced_job(
            job_name, "default", _preload_content=False
        )
    except ApiException as e:
        if e.status == 404:
            return None
        raise
    return json.loads(response.data)


def is_held_until_moved(job):
    """Return True if a Job, read as a dict, makes Pods held by MOVE_GATE."""
    template_spec = ((job.get("spec") or {}).get("template") or {}).get(
        "spec"
    ) or {}
    return any(
        gate.get("name") == MOVE_GATE
        for gate in template_spec.get("schedulingGates") or []
    )


def delete_jobs_left_by_moves(
    api_instance, job_name, evalai=None, submission_pk=None
):
    """Delete the Job a move may have left beside a submission's latest Job.

    See get_job_left_by_moves. It is found by name alone, so this works
    after the worker restarts, and after the challenge stops moving
    submissions to On-Demand. Each poll of a submission tries until
    Kubernetes takes the delete or finds no such Job. The Spot Job beside an
    On-Demand Job is remembered once deleted (see
    jobs_left_by_moves_deleted).

    The On-Demand Job beside a Spot Job is deleted once the submission has
    ended, when evalai is not given. Until then it may be a move another
    worker is still recording, and it is held (see MOVE_GATE). A poll, given
    evalai and submission_pk, looks for it instead, as another worker's move
    can make one at any time, and when it finds one reads the submission
    again: if that move has made it the submission's Job since this poll
    read it, this poll ends. A move makes the On-Demand Job before EvalAI
    records it, so while there is none, the Spot Job is still the
    submission's. One that is not held was made by a worker from before
    MOVE_GATE and could run beside the Spot Job, so the poll deletes it.

    Returns:
        {bool} -- False if this poll must end without acting on the
            submission: Kubernetes refused the delete, so the next poll
            tries again, or the submission has moved to another Job since
            this poll read it
    Raises:
        Exception: when the Kubernetes API cannot be reached
    """
    left_job_name = get_job_left_by_moves(job_name)
    if left_job_name is None:
        return True
    on_demand = job_name.endswith(ON_DEMAND_JOB_NAME_SUFFIX)
    if on_demand and job_name in jobs_left_by_moves_deleted:
        return True
    left_job_uid = None
    if not on_demand and evalai is not None and submission_pk is not None:
        try:
            left_job = find_job(api_instance, left_job_name)
        except ApiException as e:
            logger.error(
                "Could not look for Job {}: {}".format(left_job_name, e)
            )
            return False
        if left_job is None:
            return True
        jobs = (evalai.get_submission_by_pk(submission_pk) or {}).get(
            "job_name"
        ) or [None]
        if jobs[-1] != job_name:
            logger.info(
                "Submission {} moved to Job {} since this poll read it. "
                "Leaving it to the next poll.".format(submission_pk, jobs[-1])
            )
            return False
        if is_held_until_moved(left_job):
            return True
        # Made by a worker from before MOVE_GATE: it can run beside the
        # Spot Job, so it goes, as it did then. Only that Job: a held one
        # made since under its name may be a move that has been recorded.
        logger.info(
            "On-Demand Job {} beside Spot Job {} is not held. Deleting "
            "it.".format(left_job_name, job_name)
        )
        left_job_uid = (left_job.get("metadata") or {}).get("uid")
    if not delete_job_if_present(
        api_instance, left_job_name, uid=left_job_uid
    ):
        logger.error(
            "Job {}, left beside Job {} by a move to On-Demand, is still "
            "there. Trying to delete it again on the next poll.".format(
                left_job_name, job_name
            )
        )
        return False
    if on_demand:
        jobs_left_by_moves_deleted.add(job_name)
    return True


# Statuses after which EvalAI records no move: it moves a submission only
# while it is queued or running.
ENDED_SUBMISSION_STATUSES = (
    "finished",
    "failed",
    "cancelled",
    "partially_evaluated",
)


def delete_job_of_refused_move(
    api_instance, evalai, submission_pk, job_name, job_uid
):
    """Delete the On-Demand Job of a refused move once its submission ended.

    Another worker may have just moved the submission to this very Job, and
    then it stays, as it does while the submission is still queued or
    running on its Spot Job: held, it cannot run, and it goes once the
    submission ends (see delete_jobs_left_by_moves), or a later move reuses
    it. But the submission may already have ended and its message been
    acknowledged, leaving no poll to delete it. EvalAI records no move once
    a submission has ended, so the Job can go; only the Job this move made
    or reused, by its UID. If the submission cannot be read again, or
    Kubernetes refuses the delete, the Job stays held, and Kubernetes
    deletes it once it has passed its deadline (see
    ON_DEMAND_JOB_TTL_SECONDS).
    """
    try:
        submission = evalai.get_submission_by_pk(submission_pk) or {}
    except Exception as e:
        logger.error(
            "Could not read submission {} again: {}. Leaving On-Demand Job "
            "{} held, for Kubernetes to delete after its deadline.".format(
                submission_pk, e, job_name
            )
        )
        return
    jobs = submission.get("job_name") or [None]
    if (
        job_uid is None
        or jobs[-1] == job_name
        or submission.get("status") not in ENDED_SUBMISSION_STATUSES
    ):
        return
    logger.info(
        "Submission {} has ended. Deleting On-Demand Job {} of its refused "
        "move.".format(submission_pk, job_name)
    )
    delete_job_if_present(api_instance, job_name, uid=job_uid)


def move_to_on_demand(
    api_instance,
    evalai,
    challenge,
    challenge_phase,
    message_body,
    spot_job_name,
    reason,
    core_v1_api_instance=None,
):
    """Run a submission again on the challenge's On-Demand fallback nodegroup.

    Creates the On-Demand Job, held (see MOVE_GATE), reports it to EvalAI as
    queued, which makes the autoscale Lambda add an On-Demand node, and only
    then releases it and deletes the Spot Job. If creating or reporting
    fails, it raises and the next poll repeats the move: an On-Demand Job
    left by an earlier attempt is reused if it is held and has not ended,
    and deleted otherwise. EvalAI refuses
    the move if the submission moved on since this poll read it, as when a
    host reran it, or when another worker has just moved it: the On-Demand
    Job then stays, held, and the Spot Job is left to the next poll.

    Arguments:
        core_v1_api_instance -- to release the On-Demand Job once the move
            is recorded; without it, the next poll of the submission does

    Returns:
        {bool} -- True if the submission moved; False if it did not: a
            finished On-Demand Job from before was in the way and was
            deleted, so the next poll can move it, or EvalAI refused
    """
    submission_pk = message_body["submission_pk"]
    challenge_pk = message_body["challenge_pk"]
    job = build_job_object(message_body, challenge_phase, challenge, ON_DEMAND)
    job_name = job.metadata.name
    time_limit = (message_body.get("submission_meta") or {}).get(
        "submission_time_limit"
    )
    try:
        created = create_job(api_instance, job, gates=[MOVE_GATE])
        job_uid = getattr(getattr(created, "metadata", None), "uid", None)
    except ApiException as e:
        if e.status != 409:
            raise
        existing = find_job(api_instance, job_name)
        if existing is None:
            raise
        job_uid = (existing.get("metadata") or {}).get("uid")
        # Reuse only a held Job that has not ended. One a worker from
        # before MOVE_GATE made could run beside the Spot Job, so a Spot
        # poll may delete it at any time (see delete_jobs_left_by_moves): a
        # move recorded to it could lose its Job.
        if has_ended(existing) or not is_held_until_moved(existing):
            logger.info(
                "On-Demand Job {} of submission {} is left from an earlier "
                "run, or by a worker from before its Pods were held. "
                "Deleting it before moving the submission.".format(
                    job_name, submission_pk
                )
            )
            # Only the Job read: another worker's move may have made one
            # under the same name since.
            try:
                if job_uid is None:
                    delete_job(api_instance, job_name)
                else:
                    delete_job(api_instance, job_name, uid=job_uid)
            except ApiException as e:
                if e.status not in (404, 409):
                    raise
            return False
        # The Job reused was made by an earlier attempt, maybe by a worker
        # started with another limit: EvalAI records its deadline from the
        # limit the Job itself has.
        existing_time_limit = get_job_time_limit(existing)
        if existing_time_limit is not None:
            time_limit = existing_time_limit
    try:
        evalai.update_submission_status(
            get_job_status_update(
                submission_pk, "queued", job_name, time_limit
            ),
            challenge_pk,
        )
    except HTTPError as e:
        if e.response is None or e.response.status_code != 409:
            raise
        logger.info(
            "EvalAI refused to move submission {} to On-Demand Job {}: it "
            "is no longer queued or running on Spot Job {}.".format(
                submission_pk, job_name, spot_job_name
            )
        )
        delete_job_of_refused_move(
            api_instance, evalai, submission_pk, job_name, job_uid
        )
        return False
    # The move is recorded. If releasing the Job or deleting the Spot Job
    # fails, each later poll of the submission, now on its On-Demand Job,
    # tries it again.
    if core_v1_api_instance is not None:
        release_moved_job(core_v1_api_instance, job_name)
    jobs_left_by_moves_deleted.discard(job_name)
    delete_jobs_left_by_moves(api_instance, job_name)
    # A move costs On-Demand rates and, when Spot nodes cannot start, a wait
    # for every submission: worth noticing in the logs.
    logger.warning(
        "Moved submission {} from Spot Job {} to On-Demand Job {}: {}.".format(
            submission_pk, spot_job_name, job_name, reason
        )
    )
    return True


def release_moved_job(core_v1_api_instance, job_name):
    """Let a moved submission's On-Demand Job run: remove MOVE_GATE from its
    Pods.

    Only for a Job EvalAI has recorded as the submission's. Every poll of a
    submission on an On-Demand Job does it, as the worker that moved it may
    have stopped before it could, and a Pod that replaces one that lost its
    node comes held by the Job's template. Removing a gate cannot bring
    back a Job that has been deleted, so a poll that read the submission
    before it ended does no harm. Pods are read raw: the pinned kubernetes
    client has no model for schedulingGates.

    Returns:
        {bool} -- False if a Pod could not be read or released; the next
            poll tries again
    """
    try:
        response = core_v1_api_instance.list_namespaced_pod(
            namespace="default",
            label_selector="job-name={}".format(job_name),
            timeout_seconds=10,
            _request_timeout=MOVE_REQUEST_TIMEOUT,
            _preload_content=False,
        )
        pods = json.loads(response.data).get("items") or []
    except Exception as e:
        # As a timeout: the next poll tries again.
        logger.error(
            "Could not read the Pods of Job {}: {}".format(job_name, e)
        )
        return False
    released = True
    for pod in pods:
        metadata = pod.get("metadata") or {}
        gates = (pod.get("spec") or {}).get("schedulingGates") or []
        if not any(gate.get("name") == MOVE_GATE for gate in gates):
            continue
        other_gates = [
            {"name": gate.get("name")}
            for gate in gates
            if gate.get("name") != MOVE_GATE
        ]
        patch = [
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": metadata.get("resourceVersion"),
            },
            (
                {
                    "op": "replace",
                    "path": "/spec/schedulingGates",
                    "value": other_gates,
                }
                if other_gates
                else {"op": "remove", "path": "/spec/schedulingGates"}
            ),
        ]
        try:
            core_v1_api_instance.patch_namespaced_pod(
                metadata.get("name"),
                "default",
                patch,
                _request_timeout=MOVE_REQUEST_TIMEOUT,
                _preload_content=False,
            )
        except Exception as e:
            # 404: gone; 409 or 422: changed since it was read. The next
            # poll reads it again, as after any other error.
            if not (
                isinstance(e, ApiException) and e.status in (404, 409, 422)
            ):
                logger.error(
                    "Could not release Pod {} of Job {}: {}".format(
                        metadata.get("name"), job_name, e
                    )
                )
            released = False
            continue
        logger.info(
            "Released Pod {} of On-Demand Job {}: its move is "
            "recorded.".format(metadata.get("name"), job_name)
        )
    return released


def may_release_moved_jobs(core_v1_api_instance):
    """Return True if Kubernetes confirms that this worker may release a
    moved submission's On-Demand Job (see MOVE_GATE), which takes updating
    its Pods. Never raises: an error is a no, and the next poll asks again.
    """
    try:
        return may_patch_pods(core_v1_api_instance.api_client)
    except Exception as e:
        logger.error(
            "Could not ask Kubernetes whether this worker may update Pods: "
            "{}".format(e)
        )
        return False


def move_to_on_demand_if_needed(
    api_instance,
    core_v1_api_instance,
    evalai,
    challenge,
    challenge_phase,
    message_body,
    job_name,
):
    """Move a submission to On-Demand if its Spot Job needs it, and this
    worker can release the On-Demand Job once the move is recorded.

    A move creates the On-Demand Job held (see MOVE_GATE). A worker that
    could not release it would leave the submission on a Job that never
    runs, so it leaves the submission on its Spot Job instead, which is
    then handled as on a challenge without the fallback.

    Returns:
        {bool} -- True if the submission is being moved, so this poll must
            not otherwise act on its Spot Job
    """
    reason = get_on_demand_move_reason(
        api_instance, core_v1_api_instance, challenge, job_name
    )
    if reason is None:
        return False
    if not may_release_moved_jobs(core_v1_api_instance):
        logger.error(
            "Not moving submission {} to On-Demand, though {}: Kubernetes "
            "has not confirmed that this worker may update Pods, which it "
            "needs to start the On-Demand Job.".format(
                message_body.get("submission_pk"), reason
            )
        )
        return False
    move_to_on_demand(
        api_instance,
        evalai,
        challenge,
        challenge_phase,
        message_body,
        job_name,
        reason,
        core_v1_api_instance,
    )
    return True


# How long a released Pod may wait for a node, beyond its own
# activeDeadlineSeconds, before the next submission is released beside it.
# A node is busy for at most the Pod deadline of the submission on it, and
# the grace period of its termination (600 seconds for a static code-upload
# Pod), so a released Pod that has waited longer than that may never fit, as
# when it asks for more than the challenge's nodes have: it no longer holds
# up everyone behind it.
RELEASED_POD_STALL_MARGIN_SECONDS = 20 * 60
# How long a Job may be without a Pod and keep its place in line. The Job
# controller replaces a failed Pod after a back-off of at most six minutes,
# so a Job without one for longer may never get one.
JOB_BETWEEN_PODS_GRACE_SECONDS = 10 * 60
# A new client, with a new EKS token, every so often: a token lasts 15
# minutes. Kubernetes is then asked again whether this worker may patch
# Pods.
SUBMISSION_ORDER_CLIENT_SECONDS = 5 * 60
# (connect, read) seconds for the Kubernetes calls made before each message.
SUBMISSION_ORDER_REQUEST_TIMEOUT = (10, 30)
SUBMISSION_JOB_NAME = re.compile(r"submission-(\d+)")
JOB_ENDING_CONDITIONS = (
    "Complete",
    "Failed",
    "FailureTarget",
    "SuccessCriteriaMet",
)


def get_submission_pk_of_job(job_name):
    """Return the submission pk in a Job name like submission-42, or None.

    An On-Demand Job of a moved submission has its own name, and None.
    """
    match = SUBMISSION_JOB_NAME.fullmatch(job_name or "")
    return int(match.group(1)) if match else None


def get_pod_job_name(pod):
    """Return the name of the Job that owns a Pod, read as a dict, or None."""
    metadata = pod.get("metadata") or {}
    for owner in metadata.get("ownerReferences") or []:
        if owner.get("kind") == "Job":
            return owner.get("name")
    return (metadata.get("labels") or {}).get("job-name")


def is_held(pod):
    """Return True if a Pod, read as a dict, waits for its turn."""
    return any(
        gate.get("name") == SUBMISSION_ORDER_GATE
        for gate in (pod.get("spec") or {}).get("schedulingGates") or []
    )


def is_live(pod):
    """Return True if a Pod, read as a dict, has not ended and is not being
    deleted."""
    return not (
        (pod.get("metadata") or {}).get("deletionTimestamp")
        or (pod.get("status") or {}).get("phase") in ("Succeeded", "Failed")
    )


def has_ended(job):
    """Return True if a Job, read as a dict, has ended or is ending: it is
    being deleted, a Pod of it succeeded, or it has an ending condition."""
    status = job.get("status") or {}
    return (
        bool((job.get("metadata") or {}).get("deletionTimestamp"))
        or bool(status.get("succeeded"))
        or any(
            condition.get("type") in JOB_ENDING_CONDITIONS
            and condition.get("status") == "True"
            for condition in status.get("conditions") or []
        )
    )


def get_released_at(pod):
    """Return when the worker released a Pod, read as a dict, or None."""
    annotations = (pod.get("metadata") or {}).get("annotations") or {}
    try:
        released_at = datetime.fromisoformat(
            annotations[SUBMISSION_RELEASED_AT_ANNOTATION]
        )
    except (KeyError, TypeError, ValueError):
        return None
    if released_at.tzinfo is None:
        released_at = released_at.replace(tzinfo=timezone.utc)
    return released_at


def get_stall_seconds(pod, default):
    """Return how long a released Pod may wait before it stops holding the
    line: its own deadline, from the limit it was created with, plus the
    margin, or default for a Pod without one."""
    deadline = (pod.get("spec") or {}).get("activeDeadlineSeconds")
    if isinstance(deadline, int) and deadline > 0:
        return deadline + RELEASED_POD_STALL_MARGIN_SECONDS
    return default


def get_turn_order(pod):
    """Sort key putting the earliest submission's Pod first.

    Submission pks follow the order submissions were made. A Pod a node
    lost keeps its submission's place.
    """
    pk = get_submission_pk_of_job(get_pod_job_name(pod))
    created = (pod.get("metadata") or {}).get("creationTimestamp") or ""
    return (pk is None, pk or 0, created)


def list_submission_pods(core_v1_api_instance):
    """Return the challenge's submission Pods as dicts.

    Read raw: the pinned kubernetes client has no model for
    schedulingGates and would drop them.
    """
    response = core_v1_api_instance.list_namespaced_pod(
        namespace="default",
        label_selector="app=evaluation",
        timeout_seconds=10,
        _request_timeout=SUBMISSION_ORDER_REQUEST_TIMEOUT,
        _preload_content=False,
    )
    return json.loads(response.data).get("items") or []


def list_submission_jobs(batch_v1_api_instance):
    """Return the challenge's submission Jobs as dicts.

    Read raw, as the Pods are: the Jobs' templates carry schedulingGates.
    """
    response = batch_v1_api_instance.list_namespaced_job(
        namespace="default",
        label_selector="app=evaluation",
        timeout_seconds=10,
        _request_timeout=SUBMISSION_ORDER_REQUEST_TIMEOUT,
        _preload_content=False,
    )
    return json.loads(response.data).get("items") or []


def release_pod(core_v1_api_instance, pod, now):
    """Remove a Pod's order gate, and record when.

    The patch first tests that the Pod is the version that was read, so
    that two workers cannot both release Pods for one free node, and a
    change made since, such as an annotation another controller added, is
    not overwritten.

    Returns:
        {bool} -- True if the Pod was released; False if it changed or went
            away since it was read
    """
    metadata = pod.get("metadata") or {}
    gates = [
        {"name": gate.get("name")}
        for gate in (pod.get("spec") or {}).get("schedulingGates") or []
    ]
    other_gates = [
        gate for gate in gates if gate["name"] != SUBMISSION_ORDER_GATE
    ]
    patch = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": metadata.get("resourceVersion"),
        }
    ]
    if other_gates:
        patch.append(
            {
                "op": "replace",
                "path": "/spec/schedulingGates",
                "value": other_gates,
            }
        )
    else:
        patch.append({"op": "remove", "path": "/spec/schedulingGates"})
    released_at = now.isoformat()
    if metadata.get("annotations"):
        patch.append(
            {
                "op": "add",
                "path": "/metadata/annotations/"
                + SUBMISSION_RELEASED_AT_ANNOTATION.replace("~", "~0").replace(
                    "/", "~1"
                ),
                "value": released_at,
            }
        )
    else:
        patch.append(
            {
                "op": "add",
                "path": "/metadata/annotations",
                "value": {SUBMISSION_RELEASED_AT_ANNOTATION: released_at},
            }
        )
    name = metadata.get("name")
    try:
        core_v1_api_instance.patch_namespaced_pod(
            name,
            "default",
            patch,
            _request_timeout=SUBMISSION_ORDER_REQUEST_TIMEOUT,
            _preload_content=False,
        )
    except ApiException as e:
        if e.status in (404, 409, 422):
            logger.info(
                "Pod {} changed before its turn could start. Trying again "
                "on the next check.".format(name)
            )
            return False
        raise
    logger.info(
        "Released Pod {} of Job {}: its submission is next.".format(
            name, get_pod_job_name(pod)
        )
    )
    return True


def forget_jobs_with_pods(pods, between_pods_since):
    """Drop the Jobs that have a live Pod again, so that a later gap
    between Pods gets a grace period of its own."""
    for pod in pods:
        if is_live(pod):
            between_pods_since.pop(get_pod_job_name(pod), None)


def get_earlier_job_between_pods(
    jobs, pods, first_pk, now, between_pods_since
):
    """Return an earlier submission's Job that is between Pods, or None.

    Such a Job, as one whose Pod lost its node and that the Job controller
    has yet to replace, keeps its place: its next Pod comes held by the
    template's gate and goes next. It keeps it for
    JOB_BETWEEN_PODS_GRACE_SECONDS from when this worker first saw it
    without a Pod, which between_pods_since remembers across checks.
    """
    live_jobs = {get_pod_job_name(pod) for pod in pods if is_live(pod)}
    earlier = None
    without_pods = set()
    for job in jobs:
        job_name = (job.get("metadata") or {}).get("name")
        pk = get_submission_pk_of_job(job_name)
        if pk is None or has_ended(job) or job_name in live_jobs:
            continue
        without_pods.add(job_name)
        if job_name not in between_pods_since:
            between_pods_since[job_name] = now
            logger.info(
                "Job {} has no Pod. It keeps its place in line for up to "
                "{} minutes.".format(
                    job_name, JOB_BETWEEN_PODS_GRACE_SECONDS // 60
                )
            )
        waited = (now - between_pods_since[job_name]).total_seconds()
        if (
            pk < first_pk
            and waited <= JOB_BETWEEN_PODS_GRACE_SECONDS
            and (earlier is None or pk < get_submission_pk_of_job(earlier))
        ):
            earlier = job_name
    for job_name in set(between_pods_since) - without_pods:
        del between_pods_since[job_name]
    return earlier


def list_line_pods(core_v1_api_instance):
    """Return the Pods of the challenge's submission Jobs, as dicts."""
    return [
        pod
        for pod in list_submission_pods(core_v1_api_instance)
        if get_submission_pk_of_job(get_pod_job_name(pod)) is not None
    ]


def get_line(pods, default_stall_seconds, now, log_stalls=True):
    """Return the held Pods, and how many released Pods wait for a node.

    A released Pod that has waited past its stall time (see
    get_stall_seconds) may never fit, and does not count.
    """
    held = []
    waiting = 0
    for pod in pods:
        if not is_live(pod) or (pod.get("spec") or {}).get("nodeName"):
            continue
        if is_held(pod):
            held.append(pod)
            continue
        released_at = get_released_at(pod)
        stall_seconds = get_stall_seconds(pod, default_stall_seconds)
        if (
            released_at is not None
            and (now - released_at).total_seconds() > stall_seconds
        ):
            if log_stalls:
                logger.warning(
                    "Pod {} has waited for a node for {} minutes since its "
                    "turn, and may never fit. Letting the next submission "
                    "start too.".format(
                        (pod.get("metadata") or {}).get("name"),
                        int((now - released_at).total_seconds() // 60),
                    )
                )
            continue
        waiting += 1
    return held, waiting


def release_held_pods(
    core_v1_api_instance,
    batch_v1_api_instance,
    default_stall_seconds,
    in_order,
    now,
    between_pods_since,
):
    """Release the held Pods whose turn it is.

    In order, that is the earliest submission's held Pod, and only while no
    released Pod waits for a node, so the next node to free up goes to it,
    and no earlier submission's Job is between Pods (see
    get_earlier_job_between_pods). Pods on nodes, Pods that have ended or
    are being deleted, and the On-Demand Jobs of moved submissions, which
    wait for their own nodegroup, are not waiting in this line. A Pod
    created before the worker held Pods waits ahead of every held one. Out
    of order, it is every held Pod.

    Arguments:
        default_stall_seconds -- how long a released Pod without its own
            deadline may wait before it stops holding the line
        between_pods_since -- see get_earlier_job_between_pods

    Returns:
        {list} -- the names of the Pods released
    """
    pods = list_line_pods(core_v1_api_instance)
    forget_jobs_with_pods(pods, between_pods_since)
    held, waiting = get_line(pods, default_stall_seconds, now)
    if in_order:
        if waiting or not held:
            return []
        # Read the Jobs, then the Pods again: a Pod that went between the
        # first read and the Jobs' would hide that its Job is between Pods.
        jobs = list_submission_jobs(batch_v1_api_instance)
        pods = list_line_pods(core_v1_api_instance)
        forget_jobs_with_pods(pods, between_pods_since)
        held, waiting = get_line(
            pods, default_stall_seconds, now, log_stalls=False
        )
        if waiting or not held:
            return []
        first = min(held, key=get_turn_order)
        if get_earlier_job_between_pods(
            jobs,
            pods,
            get_submission_pk_of_job(get_pod_job_name(first)),
            now,
            between_pods_since,
        ):
            return []
        held = [first]
    released = []
    for pod in held:
        if not release_pod(core_v1_api_instance, pod, now):
            break
        released.append((pod.get("metadata") or {}).get("name"))
    return released


def may_patch_pods(api_client):
    """Return True if Kubernetes lets this worker update Pods."""
    review = client.AuthorizationV1Api(
        api_client
    ).create_self_subject_access_review(
        client.V1SelfSubjectAccessReview(
            spec=client.V1SelfSubjectAccessReviewSpec(
                resource_attributes=client.V1ResourceAttributes(
                    namespace="default", verb="patch", resource="pods"
                )
            )
        ),
        _request_timeout=SUBMISSION_ORDER_REQUEST_TIMEOUT,
    )
    return bool(review.status and review.status.allowed is True)


class SubmissionOrder:
    """Start the challenge's submissions in the order they were made, among
    those whose Jobs exist (see SUBMISSION_ORDER_GATE).

    New Jobs are held (see SUBMISSION_ORDER_GATE) only while Kubernetes has
    confirmed that this worker can release them. It asks again with each new
    client, and after Kubernetes refuses a call. check() releases the
    earliest held submission whenever no released one waits for a node.
    """

    def __init__(self, in_order):
        self.in_order = in_order
        self.make_api_client = None
        self.stall_seconds = None
        self.allowed = None
        self.between_pods_since = {}
        self._api_client = None
        self._api_client_made_at = None

    def connect(self, make_api_client, submission_time_limit):
        """Set how to reach the cluster, and start over.

        Arguments:
            make_api_client -- returns a kubernetes ApiClient for the
                challenge's cluster
            submission_time_limit -- the challenge's time limit in seconds,
                for released Pods that carry no deadline of their own
        """
        self.make_api_client = make_api_client
        self.stall_seconds = (
            get_active_deadline_seconds(submission_time_limit or 0)
            + RELEASED_POD_STALL_MARGIN_SECONDS
        )
        self.allowed = None
        self.between_pods_since = {}
        self._api_client = None

    def holds_new_jobs(self):
        return self.in_order and self.allowed is True

    def _get_api_client(self):
        now = time.monotonic()
        if (
            self._api_client is None
            or now - self._api_client_made_at
            >= SUBMISSION_ORDER_CLIENT_SECONDS
        ):
            # Permission can change, either way. Reset first, so that new
            # Jobs are not held if the renewal fails.
            self.allowed = None
            self._api_client = self.make_api_client()
            self._api_client_made_at = now
        return self._api_client

    def check(self, now=None):
        """Release the submissions whose turn it is. Never raises."""
        if self.make_api_client is None:
            return
        try:
            api_client = self._get_api_client()
            if self.allowed is None:
                self.allowed = may_patch_pods(api_client)
                if not self.allowed:
                    logger.error(
                        "Kubernetes does not let this worker update Pods, "
                        "so it cannot start submissions in order. Creating "
                        "their Jobs without holding them."
                    )
            if not self.allowed:
                return
            release_held_pods(
                client.CoreV1Api(api_client),
                client.BatchV1Api(api_client),
                self.stall_seconds,
                self.in_order,
                now or datetime.now(timezone.utc),
                self.between_pods_since,
            )
        except Exception as e:
            # A new client, with a new token, next time. Until Kubernetes
            # confirms again that this worker may patch Pods, new Jobs are
            # not held.
            self._api_client = None
            if isinstance(e, ApiException) and e.status in (401, 403):
                self.allowed = None
            logger.exception(
                "Could not start the next submission in order: {}".format(e)
            )


submission_order = SubmissionOrder(SUBMISSIONS_IN_ORDER)


def install_gpu_drivers(api_instance):
    """Function to get the status of a running job on AWS EKS cluster
    Arguments:
        api_instance {[AWS EKS API object]} -- API object for creating deamonset
    """
    logging.info("Installing Nvidia-GPU Drivers ...")
    # Original manifest source:
    # https://raw.githubusercontent.com/NVIDIA/k8s-device-plugin/v1.11/nvidia-device-plugin.yml
    manifest_path = "/code/scripts/workers/code_upload_worker_utils/nvidia-device-plugin.yml"
    logging.info("Using daemonset file: %s", manifest_path)
    nvidia_manifest = open(manifest_path).read()
    daemonset_spec = yaml.load(nvidia_manifest, yaml.FullLoader)
    ext_client = client.AppsV1Api(api_instance)
    try:
        namespace = daemonset_spec["metadata"]["namespace"]
        ext_client.create_namespaced_daemon_set(namespace, daemonset_spec)
    except ApiException as e:
        if e.status == 409:
            logging.info(
                "Nvidia GPU driver daemon set has already been installed"
            )
        else:
            raise


def process_next_message(
    evalai,
    challenge,
    cluster_name,
    cluster_endpoint,
    submission_meta,
    is_remote,
):
    """Receive one SQS message and act on its submission.

    Kept separate from ``main`` so that ``main`` can isolate any failure to a
    single message: an error here (an EvalAI API call failing, a deleted
    submission, a transient network error) is logged and the worker keeps
    polling, instead of the whole process exiting and the container restarting
    the full bootstrap.
    """
    message = evalai.get_message_from_sqs_queue()
    message_body = message.get("body")
    if message_body:
        if challenge.get(
            "is_static_dataset_code_upload"
        ) and not message_body.get("is_static_dataset_code_upload_submission"):
            time.sleep(35)
            return
        api_instance = get_api_object(
            cluster_name, cluster_endpoint, challenge, evalai
        )
        core_v1_api_instance = get_core_v1_api_object(
            cluster_name, cluster_endpoint, challenge, evalai
        )
        message_body["submission_meta"] = submission_meta
        submission_pk = message_body.get("submission_pk")
        challenge_pk = message_body.get("challenge_pk")
        phase_pk = message_body.get("phase_pk")
        challenge_phase = evalai.get_challenge_phase_by_pk(
            challenge_pk, phase_pk
        )
        disable_logs = challenge_phase.get("disable_logs")
        submission = evalai.get_submission_by_pk(submission_pk)
        if submission:
            if (
                submission.get("status") == "finished"
                or submission.get("status") == "failed"
                or submission.get("status") == "cancelled"
            ):
                message_receipt_handle = message.get("receipt_handle")
                keep_message = False
                try:
                    # Fetch the last job name from the list as it is the
                    # latest running job
                    job_name = submission.get("job_name")
                    if job_name:
                        latest_job_name = job_name[-1]
                        # The latest Job alone does not tell whether a move
                        # left a Job behind, so the message stays on any
                        # error until both deletes have an answer.
                        keep_message = True
                        keep_message = not delete_jobs_left_by_moves(
                            api_instance, latest_job_name
                        )
                        delete_job(api_instance, latest_job_name)
                        jobs_left_by_moves_deleted.discard(latest_job_name)
                    else:
                        logger.info(
                            "No job name found corresponding to submission: {} with status: {}."
                            "Deleting it from queue.".format(
                                submission_pk, submission.get("status")
                            )
                        )
                except Exception as e:
                    logger.exception(
                        "Failed to delete submission job: {}".format(e)
                    )
                if keep_message:
                    logger.info(
                        "Keeping the message of submission {} to delete the "
                        "Jobs its move to On-Demand left behind "
                        "again.".format(submission_pk)
                    )
                else:
                    # Delete message from sqs queue to avoid re-triggering
                    # job delete
                    evalai.delete_message_from_sqs_queue(
                        message_receipt_handle
                    )
            elif submission.get("status") == "queued":
                try:
                    job_name = submission.get("job_name")[-1]
                    # Until a Job left by a move is gone, nothing here may
                    # finish with the submission's message, so it stays
                    # for the next poll.
                    if not delete_jobs_left_by_moves(
                        api_instance, job_name, evalai, submission_pk
                    ):
                        return
                    if move_to_on_demand_if_needed(
                        api_instance,
                        core_v1_api_instance,
                        evalai,
                        challenge,
                        challenge_phase,
                        message_body,
                        job_name,
                    ):
                        return
                    if job_name.endswith(ON_DEMAND_JOB_NAME_SUFFIX):
                        release_moved_job(core_v1_api_instance, job_name)
                    pods_list = get_pods_from_job(
                        api_instance, core_v1_api_instance, job_name
                    )
                    job_failure_reason = None
                    if not has_started_pod(pods_list):
                        # No Pod has started. While the Job is active, keep
                        # waiting. A Job that failed first, for example
                        # because it waited for a node past its
                        # activeDeadlineSeconds (a Job whose memory request
                        # no node can fit is never scheduled), will never
                        # run: fail the submission and remove its message
                        # rather than leave it queued for good.
                        job_failure_reason = get_job_failure_reason(
                            read_job(api_instance, job_name)
                        )
                        if job_failure_reason:
                            # A Pod may have started and failed after the
                            # first read. Read the Pods again: if one ran,
                            # the running path collects its logs.
                            pods_list = get_pods_from_job(
                                api_instance, core_v1_api_instance, job_name
                            )
                            if not pods_list:
                                # get_pods_from_job returns [] when it cannot
                                # read the Job; a successful read returns a
                                # V1PodList, truthy even with no items.
                                # Without a read it is not known that no Pod
                                # ran, so keep the submission queued and try
                                # again on the next poll.
                                logger.info(
                                    "Could not re-read the Pods of failed "
                                    "Job {} for queued submission {}. "
                                    "Retrying on the next poll.".format(
                                        job_name, submission_pk
                                    )
                                )
                                job_failure_reason = None
                    if has_started_pod(pods_list):
                        # Update submission to running
                        submission_data = get_job_status_update(
                            submission_pk,
                            "running",
                            job_name,
                            get_pod_time_limit(pods_list.items[0]),
                        )
                        evalai.update_submission_status(
                            submission_data, challenge_pk
                        )
                    elif job_failure_reason:
                        logger.info(
                            "Job {} for queued submission {} failed before "
                            "it started ({}). Marking submission "
                            "failed.".format(
                                job_name, submission_pk, job_failure_reason
                            )
                        )
                        submission_error = None
                        if not disable_logs:
                            submission_error = (
                                "Submission Job failed before it "
                                "started. {}".format(job_failure_reason)
                            )
                        cleanup_submission(
                            api_instance,
                            evalai,
                            job_name,
                            submission_pk,
                            challenge_pk,
                            phase_pk,
                            submission_error,
                            submission_error,
                            message,
                            QUEUE_NAME,
                            is_remote,
                        )
                except Exception as e:
                    # Keep the worker alive: an unhandled error here used
                    # to kill the process, and the undeleted SQS message
                    # then redelivered the same submission into the same
                    # crash, stalling every submission on the challenge.
                    logger.exception(
                        "Failed to update queued submission {}: {}".format(
                            submission_pk, e
                        )
                    )
            elif submission.get("status") == "running" and (
                is_awaiting_scoring(challenge, submission)
            ):
                delete_jobs_left_by_moves(
                    api_instance,
                    (submission.get("job_name") or [None])[-1],
                    evalai,
                    submission_pk,
                )
                logger.info(
                    "Submission {} handed its predictions over for scoring. "
                    "Leaving it to the scoring worker.".format(submission_pk)
                )
            elif submission.get("status") == "running":
                job_name = submission.get("job_name")[-1]
                # Until a Job left by a move is gone, the submission's
                # message must stay, and inspecting the Job could finish
                # with it.
                if not delete_jobs_left_by_moves(
                    api_instance, job_name, evalai, submission_pk
                ):
                    return
                try:
                    moving = move_to_on_demand_if_needed(
                        api_instance,
                        core_v1_api_instance,
                        evalai,
                        challenge,
                        challenge_phase,
                        message_body,
                        job_name,
                    )
                except Exception as e:
                    # Failing the submission instead would end a run that
                    # only needs another node. The next poll tries again.
                    logger.exception(
                        "Failed to move submission {} to On-Demand: {}".format(
                            submission_pk, e
                        )
                    )
                    moving = True
                if moving:
                    return
                if job_name.endswith(ON_DEMAND_JOB_NAME_SUFFIX):
                    # A Pod that replaces one that lost its node comes
                    # held by the Job's template.
                    release_moved_job(core_v1_api_instance, job_name)
                update_failed_jobs_and_send_logs(
                    api_instance,
                    core_v1_api_instance,
                    evalai,
                    job_name,
                    submission_pk,
                    challenge_pk,
                    phase_pk,
                    message,
                    QUEUE_NAME,
                    is_remote,
                    disable_logs,
                )
            else:
                logger.info(
                    "Processing message body: {0}".format(message_body)
                )
                challenge_phase = evalai.get_challenge_phase_by_pk(
                    challenge_pk, phase_pk
                )
                process_submission_callback(
                    api_instance,
                    message_body,
                    challenge_phase,
                    challenge,
                    evalai,
                )


def refresh_challenge(evalai, challenge):
    """Read the challenge again, keeping the copy in hand if that fails.

    Picks up a change of on_demand_fallback, when a host switches the
    challenge to or from Spot, without restarting the worker.
    """
    try:
        refreshed = evalai.get_challenge_by_queue_name()
    except Exception as e:
        logger.exception("Could not read the challenge again: {}".format(e))
        return challenge
    if not isinstance(refreshed, dict) or refreshed.get("id") != challenge.get(
        "id"
    ):
        logger.error(
            "Ignoring a challenge read that is not challenge {}.".format(
                challenge.get("id")
            )
        )
        return challenge
    return refreshed


def main():
    """Entry point for the code upload submission worker.

    Sets up the EKS API clients for the challenge this worker serves, then
    polls the submission SQS queue until terminated. Each message is dispatched
    on the submission's current status: finished, failed and cancelled
    submissions have their job deleted and their message dropped; queued
    submissions are promoted to running once their pod reports container
    statuses, or failed if their Job fails before that; running submissions
    are inspected for completion; anything else is a new submission and gets a
    job created for it. Before each message, the next submission in line is
    started if it is its turn (see SubmissionOrder).
    """
    killer = GracefulKiller()
    evalai = EvalAI_Interface(
        AUTH_TOKEN=AUTH_TOKEN,
        EVALAI_API_SERVER=EVALAI_API_SERVER,
        QUEUE_NAME=QUEUE_NAME,
    )
    logger.info(
        "Deploying Worker for {}".format(
            evalai.get_challenge_by_queue_name()["title"]
        )
    )
    challenge = evalai.get_challenge_by_queue_name()
    is_remote = int(challenge.get("remote_evaluation"))
    cluster_details = evalai.get_aws_eks_cluster_details(challenge.get("id"))
    cluster_name = cluster_details.get("name")
    cluster_endpoint = cluster_details.get("cluster_endpoint")
    api_instance_client = get_api_client(
        cluster_name, cluster_endpoint, challenge, evalai
    )
    # Install GPU drivers for GPU only challenges
    if not challenge.get("cpu_only_jobs"):
        install_gpu_drivers(api_instance_client)
    core_v1_api_instance = get_core_v1_api_object(
        cluster_name, cluster_endpoint, challenge, evalai
    )
    if challenge.get("is_static_dataset_code_upload"):
        # Create and Mount Script Volume
        script_config_map = create_script_config_map(script_config_map_name)
        create_configmap(core_v1_api_instance, script_config_map)
    submission_meta = {}
    submission_meta["submission_time_limit"] = challenge.get(
        "submission_time_limit"
    )
    challenge_read_at = time.monotonic()
    submission_order.connect(
        lambda: get_api_client(
            cluster_name,
            cluster_endpoint,
            challenge,
            evalai,
            timeout=SUBMISSION_ORDER_REQUEST_TIMEOUT,
        ),
        submission_meta["submission_time_limit"],
    )
    while True:
        time.sleep(2)
        if time.monotonic() - challenge_read_at >= CHALLENGE_REFRESH_SECONDS:
            challenge = refresh_challenge(evalai, challenge)
            challenge_read_at = time.monotonic()
        submission_order.check()
        try:
            process_next_message(
                evalai,
                challenge,
                cluster_name,
                cluster_endpoint,
                submission_meta,
                is_remote,
            )
        except Exception as e:
            # Keep the worker alive. The message was not deleted, so SQS
            # redelivers it once its visibility timeout expires.
            logger.exception(
                "Unhandled error while processing a submission message: "
                "{}".format(e)
            )
            time.sleep(10)

        if killer.kill_now:
            break


if __name__ == "__main__":
    main()
    logger.info("Quitting Submission Worker.")
