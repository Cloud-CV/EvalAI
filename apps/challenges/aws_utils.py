import ast
import hashlib
import json
import logging
import os
import random
import re
import string
import time
import uuid
from datetime import timedelta
from functools import wraps
from http import HTTPStatus
from inspect import signature

import botocore
import yaml
from accounts.saved_token import get_working_token
from base.utils import get_boto3_client
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from botocore.model import OperationNotFoundError
from celery.exceptions import MaxRetriesExceededError
from django.conf import settings
from django.core import serializers
from django.core.cache import cache
from django.core.files.temp import NamedTemporaryFile
from django.db import DatabaseError, transaction
from django.db.models import Q

from evalai.celery import app
from evalai.worker_logs import WorkerLogRedactor

from .challenge_notification_util import (
    construct_and_send_eks_cluster_creation_mail,
    construct_and_send_worker_start_mail,
)
from .constants import (
    DEFAULT_WORKER_PYTHON_VERSION,
    SUPPORTED_WORKER_PYTHON_VERSIONS,
    get_ecr_env_name,
)
from .task_definitions import (
    container_definition_code_upload_worker,
    container_definition_submission_worker,
    delete_service_args,
    scale_service_args,
    service_definition,
    task_definition,
    task_definition_code_upload_worker,
    task_definition_static_code_upload_worker,
    update_service_args,
)
from .worker_changes import clear_observed_worker_error, worker_change
from .worker_utils import (
    ensure_challenge_worker_python_version,
    normalize_worker_python_version,
)

logger = logging.getLogger(__name__)

DJANGO_SETTINGS_MODULE = os.environ.get("DJANGO_SETTINGS_MODULE")
ENV = DJANGO_SETTINGS_MODULE.split(".")[-1]
EVALAI_DNS = os.environ.get("SERVICE_DNS")


def get_current_ecr_env():
    return get_ecr_env_name(ENV, os.environ.get("ECR_ENV"))


def load_aws_api_kwargs(formatted_kwargs):
    """
    Parse formatted ECS API kwargs without using eval().
    """
    return ast.literal_eval(formatted_kwargs)


ECS_RESOURCE_NAME_PATTERN = re.compile(r"[^a-zA-Z0-9_-]+")


def strip_fifo_suffix(queue_name):
    """Strip the ``.fifo`` suffix from an SQS queue name.

    The suffix contains a dot which is illegal in ECS resource names
    (service names, task-definition families, container names).
    """
    if queue_name.endswith(".fifo"):
        return queue_name[:-5]
    return queue_name


def sanitize_ecs_resource_name(name):
    """Return a name safe for ECS families, services, and containers."""
    return ECS_RESOURCE_NAME_PATTERN.sub("-", strip_fifo_suffix(name))


def get_ecs_service_name(queue_name):
    """Return ECS-safe service name from a queue name."""
    return f"{sanitize_ecs_resource_name(queue_name)}_service"


def get_evalai_submission_worker_ecr_prefixes():
    """
    Return accepted ECR URL prefixes for EvalAI-managed submission worker images.
    """
    account_id = aws_keys["AWS_ACCOUNT_ID"]
    region = aws_keys["AWS_REGION"]
    base = f"{account_id}.dkr.ecr.{region}.amazonaws.com/evalai-"
    ecr_env = get_current_ecr_env()
    prefixes = {f"{base}{ecr_env}-worker-py"}
    if ecr_env != ENV:
        prefixes.add(f"{base}{ENV}-worker-py")
    return prefixes


aws_keys = {
    "AWS_ACCOUNT_ID": os.environ.get("AWS_ACCOUNT_ID", "x"),
    # None makes boto3 use the server's IAM role.
    "AWS_ACCESS_KEY_ID": os.environ.get("AWS_ACCESS_KEY_ID") or None,
    "AWS_SECRET_ACCESS_KEY": os.environ.get("AWS_SECRET_ACCESS_KEY") or None,
    "AWS_REGION": os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
    "AWS_STORAGE_BUCKET_NAME": os.environ.get(
        "AWS_STORAGE_BUCKET_NAME", "evalai-s3-bucket"
    ),
}

CHALLENGE_CLEANUP_LAMBDA_ARN = os.environ.get(
    "CHALLENGE_CLEANUP_LAMBDA_ARN", ""
)
EVENTBRIDGE_SCHEDULER_ROLE_ARN = os.environ.get(
    "EVENTBRIDGE_SCHEDULER_ROLE_ARN", ""
)
EKS_NODE_AUTOSCALE_LAMBDA_ARN = os.environ.get(
    "EKS_NODE_AUTOSCALE_LAMBDA_ARN", ""
)
IAM_ROLE_ARN_PATTERN = re.compile(r"^arn:aws[a-zA-Z-]*:iam:")


def _resolve_eks_node_autoscale_lambda_function_name():
    """
    Return a valid Lambda FunctionName for Invoke, or empty string if
    misconfigured.

    EKS_NODE_AUTOSCALE_LAMBDA_FUNCTION_NAME takes precedence when set.
    EKS_NODE_AUTOSCALE_LAMBDA_ARN may be a full/partial Lambda ARN or a
    plain function name. IAM role ARNs are rejected with a clear log message.
    """
    function_name = os.environ.get(
        "EKS_NODE_AUTOSCALE_LAMBDA_FUNCTION_NAME", ""
    )
    if function_name:
        return function_name

    lambda_arn_or_name = EKS_NODE_AUTOSCALE_LAMBDA_ARN
    if not lambda_arn_or_name:
        return ""

    if IAM_ROLE_ARN_PATTERN.match(lambda_arn_or_name):
        logger.error(
            "EKS_NODE_AUTOSCALE_LAMBDA_ARN is set to an IAM role ARN (%s), "
            "not a Lambda function ARN or name. Configure "
            "EKS_NODE_AUTOSCALE_LAMBDA_ARN with the Lambda function ARN "
            "(e.g. arn:aws:lambda:us-east-1:ACCOUNT_ID:function:"
            "auto_scale_eks_nodes_lambda) or set "
            "EKS_NODE_AUTOSCALE_LAMBDA_FUNCTION_NAME instead.",
            lambda_arn_or_name,
        )
        return ""

    return lambda_arn_or_name


COMMON_SETTINGS_DICT = {
    "EXECUTION_ROLE_ARN": os.environ.get(
        "EXECUTION_ROLE_ARN",
        "arn:aws:iam::{}:role/evalaiTaskExecutionRole".format(
            aws_keys["AWS_ACCOUNT_ID"]
        ),
    ),
    "WORKER_IMAGE": os.environ.get(
        "WORKER_IMAGE",
        "{}.dkr.ecr.us-east-1.amazonaws.com/evalai-{}-worker-py3.9:latest".format(
            aws_keys["AWS_ACCOUNT_ID"], get_current_ecr_env()
        ),
    ),
    "CODE_UPLOAD_WORKER_IMAGE": os.environ.get(
        "CODE_UPLOAD_WORKER_IMAGE",
        "{}.dkr.ecr.us-east-1.amazonaws.com/evalai-{}-code-upload-worker:latest".format(
            aws_keys["AWS_ACCOUNT_ID"], get_current_ecr_env()
        ),
    ),
    "CIDR": os.environ.get("CIDR"),
    "CLUSTER": os.environ.get("CLUSTER", "evalai-prod-cluster"),
    "DJANGO_SERVER": os.environ.get("DJANGO_SERVER", "localhost"),
    "EVALAI_API_SERVER": os.environ.get("EVALAI_API_SERVER", "localhost"),
    "DEBUG": settings.DEBUG,
    "EMAIL_HOST": settings.EMAIL_HOST,
    "EMAIL_HOST_PASSWORD": settings.EMAIL_HOST_PASSWORD,
    "EMAIL_HOST_USER": settings.EMAIL_HOST_USER,
    "EMAIL_PORT": settings.EMAIL_PORT,
    "EMAIL_USE_TLS": settings.EMAIL_USE_TLS,
    "MEMCACHED_LOCATION": os.environ.get("MEMCACHED_LOCATION", None),
    "RDS_DB_NAME": settings.DATABASES["default"]["NAME"],
    "RDS_HOSTNAME": settings.DATABASES["default"]["HOST"],
    "RDS_PASSWORD": settings.DATABASES["default"]["PASSWORD"],
    "RDS_USERNAME": settings.DATABASES["default"]["USER"],
    "RDS_PORT": settings.DATABASES["default"]["PORT"],
    "SECRET_KEY": settings.SECRET_KEY,
    # Formatted into the definition, None would become an address Sentry rejects.
    "SENTRY_URL": os.environ.get("SENTRY_URL") or "",
}

VPC_DICT = {
    "SUBNET_1": os.environ.get("SUBNET_1", "subnet1"),
    "SUBNET_2": os.environ.get("SUBNET_2", "subnet2"),
    "SUBNET_SECURITY_GROUP": os.environ.get("SUBNET_SECURITY_GROUP", "sg"),
}
# DISABLED needs private subnets with a NAT gateway or AWS endpoints.
WORKER_ASSIGN_PUBLIC_IP = os.environ.get("WORKER_ASSIGN_PUBLIC_IP", "ENABLED")

# With both set, a worker that scores prediction files gets AWS access from
# its own IAM role, and its database login from its own Secrets Manager
# secret, instead of copies of this server's. See deploy/scoring/README.md.
WORKER_TASK_ROLE_ARN = os.environ.get("WORKER_TASK_ROLE_ARN", "")
WORKER_SECRET_ARN = os.environ.get("WORKER_SECRET_ARN", "")
WORKER_SECRET_FIELDS = ("RDS_USERNAME", "RDS_PASSWORD", "SECRET_KEY")
# This server's own values, which such a worker is never given.
WORKER_WITHHELD_FIELDS = (
    *WORKER_SECRET_FIELDS,
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "CELERY_QUEUE_NAME",
    "EMAIL_HOST_USER",
    "EMAIL_HOST_PASSWORD",
)


def get_evalai_submission_worker_ecr_image(
    python_version=None, commit_id=None
):
    """
    Return the EvalAI-managed submission worker image URI for a Python version.
    """
    python_version = python_version or DEFAULT_WORKER_PYTHON_VERSION
    if python_version not in SUPPORTED_WORKER_PYTHON_VERSIONS:
        python_version = DEFAULT_WORKER_PYTHON_VERSION
    image_tag = commit_id or "latest"
    ecr_env = get_current_ecr_env()
    return "{account}.dkr.ecr.{region}.amazonaws.com/evalai-{env}-worker-py{version}:{tag}".format(
        account=aws_keys["AWS_ACCOUNT_ID"],
        region=aws_keys["AWS_REGION"],
        env=ecr_env,
        version=python_version,
        tag=image_tag,
    )


def get_evalai_code_upload_worker_ecr_image(commit_id=None):
    """
    Return the EvalAI-managed code-upload worker image URI.
    """
    image_tag = commit_id or "latest"
    ecr_env = get_current_ecr_env()
    return "{account}.dkr.ecr.{region}.amazonaws.com/evalai-{env}-code-upload-worker:{tag}".format(
        account=aws_keys["AWS_ACCOUNT_ID"],
        region=aws_keys["AWS_REGION"],
        env=ecr_env,
        tag=image_tag,
    )


def get_deployed_worker_image_urls(commit_id=None, python_version=None):
    """
    Build canonical WORKER_IMAGE and CODE_UPLOAD_WORKER_IMAGE URLs for deploys.
    """
    python_version = python_version or DEFAULT_WORKER_PYTHON_VERSION
    return {
        "WORKER_IMAGE": get_evalai_submission_worker_ecr_image(
            python_version, commit_id
        ),
        "CODE_UPLOAD_WORKER_IMAGE": get_evalai_code_upload_worker_ecr_image(
            commit_id
        ),
    }


def is_evalai_managed_submission_worker_image(image_url):
    """
    Return True when image_url points at an EvalAI submission worker ECR repo.
    """
    if not image_url:
        return False
    return any(
        image_url.startswith(prefix)
        for prefix in get_evalai_submission_worker_ecr_prefixes()
    )


def update_evalai_worker_image_tag(image_url, commit_id):
    """
    Replace the tag on an EvalAI-managed worker image URL.
    """
    if not image_url or not commit_id or ":" not in image_url:
        return image_url
    repository, _ = image_url.rsplit(":", 1)
    return f"{repository}:{commit_id}"


def get_evalai_worker_image_tag(image_url=None, commit_id=None):
    """
    Resolve the ECR image tag for an EvalAI-managed worker image.
    """
    if commit_id:
        return commit_id
    if image_url and ":" in image_url:
        return image_url.rsplit(":", 1)[1]
    return "latest"


def get_worker_image_for_challenge(challenge, commit_id=None):
    """
    Resolve the submission worker image for a challenge.
    """
    python_version = normalize_worker_python_version(
        getattr(challenge, "worker_python_version", None)
    )

    if challenge.worker_image_url:
        if is_evalai_managed_submission_worker_image(
            challenge.worker_image_url
        ):
            image_tag = get_evalai_worker_image_tag(
                challenge.worker_image_url, commit_id
            )
            return get_evalai_submission_worker_ecr_image(
                python_version, image_tag
            )
        return challenge.worker_image_url

    return get_evalai_submission_worker_ecr_image(python_version, commit_id)


class WorkerImageConflict(Exception):
    """Changing an already verified image requires a coordinated rollout."""


def get_image_settings_for_challenge(
    challenge, commit_id=None, *, rollout=False
):
    """
    Build WORKER_IMAGE and CODE_UPLOAD_WORKER_IMAGE settings for task defs.
    """
    from .models import Challenge, VerifiedWorker

    verified = None
    if not rollout and isinstance(challenge, Challenge) and challenge.pk:
        verified = (
            VerifiedWorker.objects.select_related("deployment")
            .filter(challenge_id=challenge.pk)
            .first()
        )
        if verified and verified.images:
            revision = verified.deployment.commit_id
            if commit_id and commit_id != revision:
                raise WorkerImageConflict
            if challenge.worker_image_url and (
                not is_evalai_managed_submission_worker_image(
                    challenge.worker_image_url
                )
                or get_evalai_worker_image_tag(challenge.worker_image_url)
                != revision
            ):
                raise WorkerImageConflict
            commit_id = revision

    def pinned(image, required):
        if not verified or not verified.images:
            return image
        digest = verified.images.get(image.rsplit(":", 1)[0])
        if required and not digest:
            raise WorkerImageConflict
        return digest or image

    return {
        **COMMON_SETTINGS_DICT,
        "WORKER_IMAGE": pinned(
            get_worker_image_for_challenge(challenge, commit_id),
            not challenge.is_docker_based
            or challenge.is_static_dataset_code_upload,
        ),
        "CODE_UPLOAD_WORKER_IMAGE": pinned(
            get_evalai_code_upload_worker_ecr_image(commit_id),
            challenge.is_docker_based,
        ),
    }


def _worker_change_conflict():
    return {
        "Error": "Worker settings changed or are reserved. Verify the worker rollout before retrying.",
        "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.CONFLICT},
    }


def _guard_worker_change(change):
    """Serialize host changes with recovery reservation and deployment holds."""
    parameters = signature(change)

    @wraps(change)
    def guarded(*args, **kwargs):
        from .models import Challenge, PendingWorkerRollout, WorkerRecovery

        call = parameters.bind(*args, **kwargs)
        challenge = call.arguments["challenge"]
        if not isinstance(challenge, Challenge) or not challenge.pk:
            return change(*args, **kwargs)
        with worker_change(challenge.pk) as acquired:
            if not acquired:
                return _worker_change_conflict()
            current = Challenge.objects.get(pk=challenge.pk)
            if (
                current.workers != challenge.workers
                or WorkerRecovery.active().filter(challenge=current).exists()
                or PendingWorkerRollout.requires_verification(current.pk)
                or not WorkerRecovery.reconcile(current)
            ):
                return _worker_change_conflict()
            # In particular, start must use the definition verified at
            # release even if the caller loaded the old one before prepare.
            call.arguments["challenge"] = current
            try:
                response = change(*call.args, **call.kwargs)
            except WorkerImageConflict:
                return _worker_change_conflict()
            for field in (
                "workers",
                "worker_python_version",
                "task_def_arn",
                "worker_image_url",
                "worker_cpu_cores",
                "worker_memory",
            ):
                setattr(challenge, field, getattr(current, field))
            return response

    return guarded


WORKER_KEYS_MISSING = (
    "This server has no permanent AWS keys to give to a scoring worker. "
    "Workers need an IAM role of their own before they can be started here."
)


WORKER_ROLE_UNUSABLE = (
    "WORKER_TASK_ROLE_ARN and WORKER_SECRET_ARN must be set together. They "
    "cannot be used with a queue in the host's AWS account, or by a prediction "
    "challenge that uses its host's AWS keys."
)


def _without_credentials(values):
    """Blank this server's credentials before they are put in a definition."""
    return {
        name: "" if name in WORKER_WITHHELD_FIELDS else value
        for name, value in values.items()
    }


def _use_worker_role(definition, scoring_container):
    """Give the container that scores predictions its own role and secret."""
    definition["taskRoleArn"] = WORKER_TASK_ROLE_ARN
    for container in definition["containerDefinitions"]:
        # The roles in deploy/scoring allow logs only in EvalAI's own region.
        container["logConfiguration"]["options"]["awslogs-region"] = aws_keys[
            "AWS_REGION"
        ]
        # A static code-upload worker also has a container that starts Jobs. It
        # signs in to the challenge's cluster with the challenge's own keys.
        if container["name"] != scoring_container:
            continue
        container["environment"] = [
            variable
            for variable in container["environment"]
            if variable["name"] not in WORKER_WITHHELD_FIELDS
        ]
        # The worker then tags result files itself instead of asking the
        # website, and leaves out what its database login cannot read.
        container["environment"].append(
            {"name": "WORKER_HAS_OWN_ROLE", "value": "1"}
        )
        container["secrets"] = [
            {"name": name, "valueFrom": f"{WORKER_SECRET_ARN}:{name}::"}
            for name in WORKER_SECRET_FIELDS
        ]
    return definition


def _has_permanent_keys(*key_sets):
    """
    Whether every set has the keys a worker definition copies into itself.

    A server that uses its IAM role has none, and formatting them anyway
    would start a worker whose key is the word "None".
    """
    return all(
        keys["AWS_ACCESS_KEY_ID"] and keys["AWS_SECRET_ACCESS_KEY"]
        for keys in key_sets
    )


def build_task_definition_dict(
    challenge,
    queue_name,
    image_settings=None,
    worker_cpu_cores=None,
    worker_memory=None,
):
    """
    Build the ECS task definition dict for a challenge worker service.

    Returns:
        tuple: (task_definition_dict, error_response). error_response is None
        when successful.
    """
    from .utils import get_aws_credentials_for_challenge

    celery_queue_name = os.environ.get("CELERY_QUEUE_NAME")
    if not celery_queue_name:
        message = (
            "CELERY_QUEUE_NAME environment variable must be set to build "
            "worker task definitions."
        )
        return None, {
            "Error": message,
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
        }

    sqs_queue_name = queue_name
    queue_name = sanitize_ecs_resource_name(queue_name)

    container_name = f"worker_{queue_name}"
    code_upload_container_name = f"code_upload_worker_{queue_name}"
    worker_cpu_cores = (
        worker_cpu_cores
        if worker_cpu_cores is not None
        else challenge.worker_cpu_cores
    )
    worker_memory = (
        worker_memory if worker_memory is not None else challenge.worker_memory
    )
    ephemeral_storage = challenge.ephemeral_storage
    log_group_name = get_log_group_name(challenge.pk)
    AWS_SES_REGION_NAME = getattr(settings, "AWS_SES_REGION_NAME", "")
    AWS_SES_REGION_ENDPOINT = getattr(settings, "AWS_SES_REGION_ENDPOINT", "")
    try:
        updated_settings = image_settings or get_image_settings_for_challenge(
            challenge
        )
    except WorkerImageConflict:
        return None, _worker_change_conflict()
    updated_settings = {
        **updated_settings,
        "CELERY_QUEUE_NAME": celery_queue_name,
    }
    challenge_aws_keys = get_aws_credentials_for_challenge(challenge.pk)
    # A static code-upload worker has two containers. One starts Jobs with the
    # challenge's keys, and the other scores with EvalAI's.
    scoring_aws_keys = (
        aws_keys if challenge.is_docker_based else challenge_aws_keys
    )
    scores_predictions = (
        not challenge.is_docker_based
        or challenge.is_static_dataset_code_upload
    )
    use_worker_role = bool(
        scores_predictions and (WORKER_TASK_ROLE_ARN or WORKER_SECRET_ARN)
    )
    worker_key_sets = []
    if challenge.is_docker_based:
        worker_key_sets.append(challenge_aws_keys)
    if scores_predictions and not use_worker_role:
        worker_key_sets.append(scoring_aws_keys)
    problem = None
    if use_worker_role:
        if (
            not (WORKER_TASK_ROLE_ARN and WORKER_SECRET_ARN)
            or challenge.use_host_sqs
            or (
                challenge.use_host_credentials
                and not challenge.is_docker_based
            )
        ):
            problem = WORKER_ROLE_UNUSABLE
        updated_settings = _without_credentials(updated_settings)
        scoring_aws_keys = _without_credentials(scoring_aws_keys)
    if not problem and not _has_permanent_keys(*worker_key_sets):
        problem = WORKER_KEYS_MISSING
    if problem:
        return None, {
            "Error": problem,
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
        }

    if challenge.is_docker_based:
        from .models import ChallengeEvaluationCluster

        try:
            cluster_details = ChallengeEvaluationCluster.objects.get(
                challenge=challenge
            )
        except ChallengeEvaluationCluster.DoesNotExist:
            message = (
                "Error. Evaluation cluster not configured for challenge "
                f"{challenge.pk}."
            )
            return None, {
                "Error": message,
                "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
            }

        cluster_name = cluster_details.name
        cluster_endpoint = cluster_details.cluster_endpoint
        cluster_certificate = cluster_details.cluster_ssl
        efs_id = cluster_details.efs_id
        token = get_working_token(challenge.creator.created_by)

        if challenge.is_static_dataset_code_upload:
            code_upload_container = (
                container_definition_code_upload_worker.format(
                    queue_name=queue_name,
                    sqs_queue_name=sqs_queue_name,
                    code_upload_container_name=code_upload_container_name,
                    auth_token=token.refresh_token,
                    cluster_name=cluster_name,
                    cluster_endpoint=cluster_endpoint,
                    certificate=cluster_certificate,
                    log_group_name=log_group_name,
                    EVALAI_DNS=EVALAI_DNS,
                    EFS_ID=efs_id,
                    **updated_settings,
                    **challenge_aws_keys,
                )
            )
            submission_container = (
                container_definition_submission_worker.format(
                    queue_name=queue_name,
                    sqs_queue_name=sqs_queue_name,
                    container_name=container_name,
                    ENV=ENV,
                    challenge_pk=challenge.pk,
                    log_group_name=log_group_name,
                    AWS_SES_REGION_NAME=AWS_SES_REGION_NAME,
                    AWS_SES_REGION_ENDPOINT=AWS_SES_REGION_ENDPOINT,
                    **updated_settings,
                    **scoring_aws_keys,
                )
            )
            definition = task_definition_static_code_upload_worker.format(
                queue_name=queue_name,
                code_upload_container=code_upload_container,
                submission_container=submission_container,
                CPU=worker_cpu_cores,
                MEMORY=worker_memory,
                ephemeral_storage=ephemeral_storage,
                **updated_settings,
            )
        else:
            definition = task_definition_code_upload_worker.format(
                queue_name=queue_name,
                sqs_queue_name=sqs_queue_name,
                code_upload_container_name=code_upload_container_name,
                ENV=ENV,
                challenge_pk=challenge.pk,
                auth_token=token.refresh_token,
                cluster_name=cluster_name,
                cluster_endpoint=cluster_endpoint,
                certificate=cluster_certificate,
                CPU=worker_cpu_cores,
                MEMORY=worker_memory,
                ephemeral_storage=ephemeral_storage,
                log_group_name=log_group_name,
                EVALAI_DNS=EVALAI_DNS,
                EFS_ID=efs_id,
                **updated_settings,
                **challenge_aws_keys,
            )
    else:
        definition = task_definition.format(
            queue_name=queue_name,
            sqs_queue_name=sqs_queue_name,
            container_name=container_name,
            ENV=ENV,
            challenge_pk=challenge.pk,
            CPU=worker_cpu_cores,
            MEMORY=worker_memory,
            ephemeral_storage=ephemeral_storage,
            log_group_name=log_group_name,
            AWS_SES_REGION_NAME=AWS_SES_REGION_NAME,
            AWS_SES_REGION_ENDPOINT=AWS_SES_REGION_ENDPOINT,
            **updated_settings,
            **scoring_aws_keys,
        )

    definition = load_aws_api_kwargs(definition)
    if use_worker_role:
        definition = _use_worker_role(definition, container_name)
    return definition, None


def get_capacity_provider_strategy(challenge):
    """
    Build the ECS capacityProviderStrategy list from per-challenge fields.

    Returns a list of dicts suitable for passing to client.create_service().
    Only includes providers whose weight > 0.
    Falls back to a single FARGATE_SPOT entry if both weights are 0.
    """
    strategy = []
    spot_weight = getattr(challenge, "fargate_spot_weight", 0) or 0
    spot_base = getattr(challenge, "fargate_spot_base", 0) or 0
    fg_weight = getattr(challenge, "fargate_weight", 0) or 0
    fg_base = getattr(challenge, "fargate_base", 0) or 0

    if spot_weight > 0:
        strategy.append(
            {
                "capacityProvider": "FARGATE_SPOT",
                "weight": spot_weight,
                "base": spot_base,
            }
        )
    if fg_weight > 0:
        strategy.append(
            {
                "capacityProvider": "FARGATE",
                "weight": fg_weight,
                "base": fg_base,
            }
        )
    if not strategy:
        strategy = [
            {"capacityProvider": "FARGATE_SPOT", "weight": 1, "base": 0}
        ]
    return strategy


def get_code_upload_setup_meta_for_challenge(challenge_pk):
    """
    Return the EKS cluster network and arn meta for a challenge
    Arguments:
        challenge_pk {int} --
            challenge pk for which credentails are to be fetched
    Returns:
        code_upload_meta {dict} --
            Dict containing cluster network and arn meta
    """
    from .models import ChallengeEvaluationCluster
    from .utils import get_challenge_model

    challenge = get_challenge_model(challenge_pk)
    if challenge.use_host_credentials:
        challenge_evaluation_cluster = ChallengeEvaluationCluster.objects.get(
            challenge=challenge
        )
        code_upload_meta = {
            "SUBNET_1": challenge_evaluation_cluster.subnet_1_id,
            "SUBNET_2": challenge_evaluation_cluster.subnet_2_id,
            "SUBNET_SECURITY_GROUP": challenge_evaluation_cluster.security_group_id,
            "EKS_NODEGROUP_ROLE_ARN": challenge_evaluation_cluster.node_group_arn_role,
            "EKS_CLUSTER_ROLE_ARN": challenge_evaluation_cluster.eks_arn_role,
        }
    else:
        code_upload_meta = {
            "SUBNET_1": VPC_DICT["SUBNET_1"],
            "SUBNET_2": VPC_DICT["SUBNET_2"],
            "SUBNET_SECURITY_GROUP": VPC_DICT["SUBNET_SECURITY_GROUP"],
            "EKS_NODEGROUP_ROLE_ARN": settings.EKS_NODEGROUP_ROLE_ARN,
            "EKS_CLUSTER_ROLE_ARN": settings.EKS_CLUSTER_ROLE_ARN,
        }
    return code_upload_meta


def get_log_group_name(challenge_pk):
    log_group_name = (
        f"challenge-pk-{challenge_pk}-{settings.ENVIRONMENT}-workers"
    )
    return log_group_name


def _ecs_worker_bounds(challenge):
    # The scale-up policy uses ExactCapacity. A zero ceiling would keep
    # the service permanently off, even when the queue has work.
    maximum = max(challenge.max_ecs_workers or 1, 1)
    minimum = min(max(challenge.min_ecs_workers or 0, 0), maximum)
    return minimum, maximum


def setup_auto_scaling_for_service(challenge):
    """
    Registers the ECS service as a scalable target with Application Auto Scaling
    and creates CloudWatch alarms that scale the service based on SQS queue depth.

    Scale-up: when ApproximateNumberOfMessagesVisible > 0 for 1 minute.
    Scale-down: when ApproximateNumberOfMessagesVisible AND
    ApproximateNumberOfMessagesNotVisible are both 0 for 2 minutes, so a
    worker mid-submission (message received but not yet deleted, hence
    invisible rather than gone) isn't scaled to 0 out from under it.

    The ceiling comes from challenge.max_ecs_workers so that a manual scale from the
    admin survives service recreation. All the AWS calls below are upserts keyed
    by resource id / policy name / alarm name, so this is safe to re-run to
    reconcile an existing configuration.

    Parameters:
    challenge (<class 'challenges.models.Challenge'>): The challenge whose service to configure.

    Returns:
    bool: True if the configuration was applied (or intentionally skipped),
        False if AWS rejected it.
    """
    if settings.DEBUG:
        logger.info(
            "Skipping auto-scaling setup for challenge %s in development environment.",
            challenge.pk,
        )
        return True

    queue_name = challenge.queue
    service_name = get_ecs_service_name(queue_name)
    cluster = COMMON_SETTINGS_DICT["CLUSTER"]
    resource_id = f"service/{cluster}/{service_name}"
    min_ecs_workers, max_ecs_workers = _ecs_worker_bounds(challenge)

    try:
        autoscaling_client = get_boto3_client(
            "application-autoscaling", aws_keys
        )
        # Register the ECS service as a scalable target
        autoscaling_client.register_scalable_target(
            ServiceNamespace="ecs",
            ResourceId=resource_id,
            ScalableDimension="ecs:service:DesiredCount",
            MinCapacity=min_ecs_workers,
            MaxCapacity=max_ecs_workers,
        )

        # Create scale-up policy
        scale_up_response = autoscaling_client.put_scaling_policy(
            PolicyName=f"{service_name}_scale_up",
            ServiceNamespace="ecs",
            ResourceId=resource_id,
            ScalableDimension="ecs:service:DesiredCount",
            PolicyType="StepScaling",
            StepScalingPolicyConfiguration={
                "AdjustmentType": "ExactCapacity",
                "StepAdjustments": [
                    {
                        "MetricIntervalLowerBound": 0,
                        "ScalingAdjustment": max_ecs_workers,
                    }
                ],
                "Cooldown": 60,
            },
        )
        scale_up_policy_arn = scale_up_response["PolicyARN"]

        # Create scale-down policy
        scale_down_response = autoscaling_client.put_scaling_policy(
            PolicyName=f"{service_name}_scale_down",
            ServiceNamespace="ecs",
            ResourceId=resource_id,
            ScalableDimension="ecs:service:DesiredCount",
            PolicyType="StepScaling",
            StepScalingPolicyConfiguration={
                "AdjustmentType": "ExactCapacity",
                "StepAdjustments": [
                    {
                        "MetricIntervalUpperBound": 0,
                        "ScalingAdjustment": min_ecs_workers,
                    }
                ],
                "Cooldown": 120,
            },
        )
        scale_down_policy_arn = scale_down_response["PolicyARN"]

        # Create CloudWatch alarms linked to the scaling policies
        cloudwatch_client = get_boto3_client("cloudwatch", aws_keys)

        # Scale-up alarm: queue depth > 0 for 1 minute
        cloudwatch_client.put_metric_alarm(
            AlarmName=f"{service_name}_scale_up",
            Namespace="AWS/SQS",
            MetricName="ApproximateNumberOfMessagesVisible",
            Dimensions=[{"Name": "QueueName", "Value": queue_name}],
            Statistic="Sum",
            Period=60,
            EvaluationPeriods=1,
            Threshold=0,
            ComparisonOperator="GreaterThanThreshold",
            AlarmActions=[scale_up_policy_arn],
        )

        # Scale-down alarm: visible + in-flight queue depth = 0 for 2 minutes.
        # ApproximateNumberOfMessagesVisible alone would hit 0 as soon as a
        # worker receives a message, even though it's still processing it
        # (in-flight messages are "not visible", not gone) - a metric-math
        # expression is used instead of a plain metric so both are checked.
        cloudwatch_client.put_metric_alarm(
            AlarmName=f"{service_name}_scale_down",
            EvaluationPeriods=1,
            Threshold=0,
            ComparisonOperator="LessThanOrEqualToThreshold",
            # SQS stops publishing these metrics once a queue's been idle for
            # a while, which would otherwise leave this alarm stuck in
            # INSUFFICIENT_DATA (and scale-down never firing) for the exact
            # "genuinely idle" case this alarm exists to catch.
            TreatMissingData="breaching",
            AlarmActions=[scale_down_policy_arn],
            Metrics=[
                {
                    "Id": "visible",
                    "MetricStat": {
                        "Metric": {
                            "Namespace": "AWS/SQS",
                            "MetricName": "ApproximateNumberOfMessagesVisible",
                            "Dimensions": [
                                {"Name": "QueueName", "Value": queue_name}
                            ],
                        },
                        "Period": 120,
                        "Stat": "Sum",
                    },
                    "ReturnData": False,
                },
                {
                    "Id": "in_flight",
                    "MetricStat": {
                        "Metric": {
                            "Namespace": "AWS/SQS",
                            "MetricName": "ApproximateNumberOfMessagesNotVisible",
                            "Dimensions": [
                                {"Name": "QueueName", "Value": queue_name}
                            ],
                        },
                        "Period": 120,
                        "Stat": "Sum",
                    },
                    "ReturnData": False,
                },
                {
                    "Id": "total_depth",
                    "Expression": "visible + in_flight",
                    "Label": "Total queue depth (visible + in-flight)",
                    "ReturnData": True,
                },
            ],
        )

        logger.info(
            "Auto-scaling configured for challenge %s"
            " (service: %s, min: %s, max: %s)",
            challenge.pk,
            service_name,
            min_ecs_workers,
            max_ecs_workers,
        )
        return True
    except (ClientError, BotoCoreError):
        logger.warning(
            "Could not set up auto-scaling for challenge %s.", challenge.pk
        )
        return False


def cleanup_auto_scaling_for_service(challenge):
    """
    Removes auto-scaling configuration and CloudWatch alarms for a challenge.

    Called during service deletion or challenge cleanup. Handles cases where
    resources have already been removed gracefully.

    Parameters:
    challenge (<class 'challenges.models.Challenge'>): The challenge to clean up.
    """
    if settings.DEBUG:
        logger.info(
            "Skipping auto-scaling cleanup for challenge %s in development environment.",
            challenge.pk,
        )
        return

    queue_name = challenge.queue
    service_name = get_ecs_service_name(queue_name)
    cluster = COMMON_SETTINGS_DICT["CLUSTER"]
    resource_id = f"service/{cluster}/{service_name}"

    # Deregister scalable target (also removes scaling policies)
    try:
        autoscaling_client = get_boto3_client(
            "application-autoscaling", aws_keys
        )
        autoscaling_client.deregister_scalable_target(
            ServiceNamespace="ecs",
            ResourceId=resource_id,
            ScalableDimension="ecs:service:DesiredCount",
        )
    except ClientError:
        pass  # Already deregistered or never registered

    # Delete CloudWatch alarms
    try:
        cloudwatch_client = get_boto3_client("cloudwatch", aws_keys)
        cloudwatch_client.delete_alarms(
            AlarmNames=[
                f"{service_name}_scale_up",
                f"{service_name}_scale_down",
            ]
        )
    except ClientError:
        pass  # Already deleted or never created

    # Delete EventBridge cleanup schedule
    delete_challenge_cleanup_schedule(challenge)

    logger.info(
        "Auto-scaling cleaned up for challenge %s (service: %s)",
        challenge.pk,
        service_name,
    )


def schedule_challenge_cleanup(challenge):
    """
    Creates a one-time EventBridge Scheduler schedule that fires at the
    challenge's end_date to trigger a Lambda that cleans up all AWS resources
    (ECS service, auto-scaling, CloudWatch alarms).

    The schedule auto-deletes after firing (ActionAfterCompletion=DELETE).

    Parameters:
    challenge (<class 'challenges.models.Challenge'>): The challenge to schedule cleanup for.
    """
    if settings.DEBUG:
        logger.info(
            "Skipping EventBridge cleanup schedule for challenge %s in development environment.",
            challenge.pk,
        )
        return

    if not CHALLENGE_CLEANUP_LAMBDA_ARN or not EVENTBRIDGE_SCHEDULER_ROLE_ARN:
        logger.warning(
            "CHALLENGE_CLEANUP_LAMBDA_ARN or EVENTBRIDGE_SCHEDULER_ROLE_ARN not set. "
            "Skipping EventBridge schedule for challenge %s.",
            challenge.pk,
        )
        return

    schedule_name = (
        f"evalai-cleanup-challenge-{settings.ENVIRONMENT}-{challenge.pk}"
    )
    # EventBridge Scheduler uses the 'at()' expression for one-time schedules
    schedule_expression = "at({})".format(
        challenge.end_date.strftime("%Y-%m-%dT%H:%M:%S")
    )

    try:
        scheduler_client = get_boto3_client("scheduler", aws_keys)
        scheduler_client.create_schedule(
            Name=schedule_name,
            ScheduleExpression=schedule_expression,
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": CHALLENGE_CLEANUP_LAMBDA_ARN,
                "RoleArn": EVENTBRIDGE_SCHEDULER_ROLE_ARN,
                "Input": json.dumps(
                    {
                        "challenge_pk": challenge.pk,
                        "queue_name": challenge.queue,
                    }
                ),
            },
            ActionAfterCompletion="DELETE",
        )
        logger.info(
            "Scheduled cleanup for challenge %s at %s",
            challenge.pk,
            challenge.end_date,
        )
    except (ClientError, BotoCoreError):
        logger.warning(
            "Could not schedule cleanup for challenge %s.", challenge.pk
        )
        return False


def update_challenge_cleanup_schedule(challenge):
    """
    Updates the EventBridge Scheduler schedule for a challenge when its
    end_date changes. If the schedule doesn't exist (already fired and
    auto-deleted), creates a new one instead.

    Parameters:
    challenge (<class 'challenges.models.Challenge'>): The challenge whose schedule to update.
    """
    if settings.DEBUG:
        logger.info(
            "Skipping EventBridge schedule update for challenge %s in development environment.",
            challenge.pk,
        )
        return

    if not CHALLENGE_CLEANUP_LAMBDA_ARN or not EVENTBRIDGE_SCHEDULER_ROLE_ARN:
        logger.warning(
            "CHALLENGE_CLEANUP_LAMBDA_ARN or EVENTBRIDGE_SCHEDULER_ROLE_ARN not set. "
            "Skipping EventBridge schedule update for challenge %s.",
            challenge.pk,
        )
        return

    schedule_name = (
        f"evalai-cleanup-challenge-{settings.ENVIRONMENT}-{challenge.pk}"
    )
    schedule_expression = "at({})".format(
        challenge.end_date.strftime("%Y-%m-%dT%H:%M:%S")
    )

    try:
        scheduler_client = get_boto3_client("scheduler", aws_keys)
        scheduler_client.update_schedule(
            Name=schedule_name,
            ScheduleExpression=schedule_expression,
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": CHALLENGE_CLEANUP_LAMBDA_ARN,
                "RoleArn": EVENTBRIDGE_SCHEDULER_ROLE_ARN,
                "Input": json.dumps(
                    {
                        "challenge_pk": challenge.pk,
                        "queue_name": challenge.queue,
                    }
                ),
            },
            ActionAfterCompletion="DELETE",
        )
        logger.info(
            "Updated cleanup schedule for challenge %s to %s",
            challenge.pk,
            challenge.end_date,
        )
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code")
        if error_code == "ResourceNotFoundException":
            # Schedule was already fired and auto-deleted; create a new one
            return schedule_challenge_cleanup(challenge)
        logger.warning(
            "Could not update cleanup for challenge %s.", challenge.pk
        )
        return False


def delete_challenge_cleanup_schedule(challenge):
    """
    Deletes the EventBridge Scheduler schedule for a challenge.
    Handles the case where the schedule has already been deleted gracefully.

    Parameters:
    challenge (<class 'challenges.models.Challenge'>): The challenge whose schedule to delete.
    """
    if settings.DEBUG:
        logger.info(
            "Skipping EventBridge schedule deletion for challenge %s in development environment.",
            challenge.pk,
        )
        return

    schedule_name = (
        f"evalai-cleanup-challenge-{settings.ENVIRONMENT}-{challenge.pk}"
    )
    try:
        scheduler_client = get_boto3_client("scheduler", aws_keys)
        scheduler_client.delete_schedule(Name=schedule_name)
    except ClientError:
        pass  # Schedule already deleted or never created


def ensure_workers_for_submission(challenge):
    """
    Ensures the worker stack (ECS service, auto-scaling, EventBridge cleanup)
    exists for a challenge when a submission is made (host or participant).
    If no active workers exist (workers is None or workers == 0), this triggers
    stack creation/start via start_workers.

    This allows both challenge hosts (pre-approval testing) and participants
    (approved challenges) to recover from missing/stopped workers.

    Parameters:
    challenge (<class 'challenges.models.Challenge'>): The challenge to ensure workers for.
    """
    if settings.DEBUG or settings.TEST:
        logger.info(
            "Skipping ensure_workers_for_submission for challenge %s "
            "in development/test environment.",
            challenge.pk,
        )
        return

    # Only applies to Fargate-managed challenges
    if (
        challenge.is_docker_based
        or challenge.uses_ec2_worker
        or challenge.remote_evaluation
    ):
        return

    # Stack already has active workers
    if challenge.workers not in (None, 0):
        return

    logger.info(
        "Submission detected for challenge %s with no active workers. "
        "Creating worker stack.",
        challenge.pk,
    )
    response = start_workers([challenge])
    count, failures = response["count"], response["failures"]
    if count:
        logger.info(
            "Worker stack created successfully for challenge %s.",
            challenge.pk,
        )
    else:
        logger.error(
            "Failed to create worker stack for challenge %s: %s",
            challenge.pk,
            failures[0]["message"] if failures else "Unknown error",
        )


def trigger_eks_node_autoscale(
    challenge_pk,
    trigger_source,
    submission_pk=None,
    submission_status=None,
    previous_submission_status=None,
):
    """
    Invoke the EKS node autoscale Lambda asynchronously.

    This is best-effort and intentionally non-blocking for submission flows.
    """
    if settings.DEBUG or settings.TEST:
        logger.info(
            "Skipping autoscale Lambda invoke for challenge %s in dev/test.",
            challenge_pk,
        )
        return

    pending_statuses = {"running", "submitted", "queued", "resuming"}
    terminal_statuses = {"finished", "failed", "cancelled"}
    normalized_status = (
        submission_status.lower()
        if isinstance(submission_status, str)
        else None
    )
    normalized_previous_status = (
        previous_submission_status.lower()
        if isinstance(previous_submission_status, str)
        else None
    )

    # "submission_message_republished" fires when a static code-upload
    # submission's sidecar uploads its predictions. The status stays running,
    # but the GPU run is over and the submission no longer counts towards the
    # nodegroup's size, so it is not debounced: reconciling now lets the
    # nodegroup scale down without waiting for the next sweep.
    # "submission_moved_to_on_demand" fires when the worker moves a Spot
    # submission to an On-Demand Job. It stays pending, so a status change
    # would be debounced, but it now needs a node in the On-Demand fallback
    # nodegroup, which has none until the Lambda adds one.

    # Debounce status updates: invoke autoscale only when a submission crosses
    # pending/non-pending boundary or reaches terminal states.
    if trigger_source == "submission_status_changed":
        if normalized_status not in pending_statuses.union(terminal_statuses):
            return
        if normalized_previous_status:
            was_pending = normalized_previous_status in pending_statuses
            is_pending = normalized_status in pending_statuses
            if was_pending == is_pending:
                return

    function_name = _resolve_eks_node_autoscale_lambda_function_name()
    if not function_name:
        if not EKS_NODE_AUTOSCALE_LAMBDA_ARN and not os.environ.get(
            "EKS_NODE_AUTOSCALE_LAMBDA_FUNCTION_NAME", ""
        ):
            logger.info(
                "EKS_NODE_AUTOSCALE_LAMBDA_ARN not configured. "
                "Skipping autoscale invoke for challenge %s.",
                challenge_pk,
            )
        return

    payload = {
        "challenge_pk": challenge_pk,
        "trigger_source": trigger_source,
    }
    if submission_pk is not None:
        payload["submission_pk"] = submission_pk
    if submission_status is not None:
        payload["submission_status"] = normalized_status
    if previous_submission_status is not None:
        payload["previous_submission_status"] = normalized_previous_status

    try:
        lambda_client = get_boto3_client("lambda", aws_keys)
        lambda_client.invoke(
            FunctionName=function_name,
            InvocationType="Event",
            Payload=json.dumps(payload).encode("utf-8"),
        )
    except (ClientError, BotoCoreError):
        logger.warning(
            "Could not request autoscaling for challenge %s.", challenge_pk
        )
        return False


def client_token_generator(challenge_pk):
    """
    Returns a 32 characters long client token to
    ensure idempotency with create_service boto3 requests.

    Parameters: None

    Returns:
    str: string of size 32 composed of digits and letters
    """
    remaining_chars = 32 - len(str(challenge_pk))
    random_char_string = "".join(
        random.choices(string.ascii_letters + string.digits, k=remaining_chars)
    )
    client_token = f"{str(challenge_pk)}{random_char_string}"

    return client_token


def register_task_def_by_challenge_pk(client, queue_name, challenge):
    """
    Registers the task definition of the worker for a challenge,
    before creating a service.

    Parameters:
    client (boto3.client): the client used for making requests to ECS.
    queue_name (str):
        queue_name is the queue field of the Challenge model used
        in many parameters of the task def.
    challenge (<class 'challenges.models.Challenge'>):
        The challenge object for whom the task definition is being registered.

    Returns:
    dict: A dict of the task definition and its ARN if successful,
        and an error dictionary if not
    """
    execution_role_arn = COMMON_SETTINGS_DICT["EXECUTION_ROLE_ARN"]

    if not execution_role_arn:
        message = (
            "Please ensure that the "
            "TASK_EXECUTION_ROLE_ARN is appropriately passed as an environment varible."
        )
        return {
            "Error": message,
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
        }

    if challenge.task_def_arn:
        message = f"Error. Task definition already registered for challenge {challenge.pk}."
        return {
            "Error": message,
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
        }

    ensure_challenge_worker_python_version(challenge)

    definition, error_response = build_task_definition_dict(
        challenge, queue_name
    )
    if error_response:
        return error_response

    for log_group_name, region in get_task_definition_log_groups(definition):
        set_log_group_retention(log_group_name, region)

    try:
        response = client.register_task_definition(**definition)
        if response["ResponseMetadata"]["HTTPStatusCode"] == HTTPStatus.OK:
            task_def_arn = response["taskDefinition"]["taskDefinitionArn"]
            challenge.task_def_arn = task_def_arn
            challenge.save(update_fields=["task_def_arn"])
        return response
    except ClientError as e:
        logger.exception(e)
        return e.response


@_guard_worker_change
def refresh_task_definition_for_challenge(
    challenge,
    commit_id=None,
    force_redeploy=True,
    client=None,
    *,
    update_stopped=False,
):
    """
    Re-register the ECS task definition for a challenge with updated images.

    Deregisters the previous task definition revision after registering a new one,
    and optionally forces the ECS service to redeploy.
    """
    return _with_current_worker(
        challenge,
        _refresh_task_definition,
        commit_id=commit_id,
        force_redeploy=force_redeploy,
        client=client,
        update_stopped=update_stopped,
    )


def _refresh_task_definition(
    challenge, *, commit_id, force_redeploy, client, update_stopped
):
    if challenge.uses_ec2_worker or challenge.remote_evaluation:
        return {
            "skipped": True,
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.OK},
        }

    if not challenge.task_def_arn:
        message = (
            f"Error. No active task definition registered for challenge "
            f"{challenge.pk}."
        )
        return {
            "Error": message,
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
        }

    if client is None:
        client = get_boto3_client("ecs", aws_keys)

    previous_task_def_arn = challenge.task_def_arn

    image_settings = get_image_settings_for_challenge(challenge, commit_id)
    definition, error_response = build_task_definition_dict(
        challenge, challenge.queue, image_settings=image_settings
    )
    if error_response:
        return error_response

    try:
        response = client.register_task_definition(**definition)
        if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
            return response

        task_def_arn = response["taskDefinition"]["taskDefinitionArn"]
        challenge.task_def_arn = task_def_arn
        update_fields = ["task_def_arn"]
        resolved_worker_image = image_settings["WORKER_IMAGE"]
        if (
            challenge.worker_image_url
            and "@sha256:" not in resolved_worker_image
            and is_evalai_managed_submission_worker_image(
                challenge.worker_image_url
            )
        ):
            if challenge.worker_image_url != resolved_worker_image:
                challenge.worker_image_url = resolved_worker_image
                update_fields.append("worker_image_url")
        challenge.save(update_fields=update_fields)

        try:
            deregister_response = client.deregister_task_definition(
                taskDefinition=previous_task_def_arn
            )
            if (
                deregister_response["ResponseMetadata"]["HTTPStatusCode"]
                != HTTPStatus.OK
            ):
                logger.warning(
                    "Failed to deregister old task definition %s: %s",
                    previous_task_def_arn,
                    deregister_response,
                )
        except ClientError as e:
            logger.warning(
                "Failed to deregister old task definition %s: %s",
                previous_task_def_arn,
                e,
            )

        if (
            force_redeploy
            and challenge.workers is not None
            and (challenge.workers > 0 or update_stopped)
        ):
            return service_manager(
                client,
                challenge,
                num_of_tasks=challenge.workers,
                force_new_deployment=True,
            )
        return response
    except ClientError as e:
        logger.exception(e)
        return e.response


def refresh_worker_task_definitions(
    queryset=None, commit_id=None, dry_run=False
):
    """
    Refresh ECS task definitions for active Fargate-managed challenges.
    """
    from django.utils import timezone

    from .models import Challenge

    if queryset is None:
        queryset = Challenge.objects.filter(
            approved_by_admin=True,
            task_def_arn__isnull=False,
            uses_ec2_worker=False,
            remote_evaluation=False,
            end_date__gt=timezone.now(),
        ).exclude(task_def_arn="")

    if settings.DEBUG:
        failures = []
        for challenge in queryset:
            failures.append(
                {
                    "message": (
                        "Worker task definitions cannot be refreshed on AWS "
                        "ECS in development environment"
                    ),
                    "challenge_pk": challenge.pk,
                }
            )
        return {"count": 0, "failures": failures}

    count = 0
    failures = []

    if dry_run:
        for challenge in queryset:
            count += 1
        return {"count": count, "failures": failures}

    client = get_boto3_client("ecs", aws_keys)

    for challenge in queryset:
        response = refresh_task_definition_for_challenge(
            challenge, commit_id=commit_id, client=client
        )
        if response.get("skipped"):
            continue

        if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
            failures.append(
                {
                    "message": response.get(
                        "Error", "Failed to refresh worker task definition."
                    ),
                    "challenge_pk": challenge.pk,
                }
            )
            continue
        count += 1

    return {"count": count, "failures": failures}


@_guard_worker_change
def create_service_by_challenge_pk(
    client, challenge, client_token, *, pending_start=None
):
    """
    Creates the worker service for a challenge, and sets the number of workers to one.

    Parameters:
    client (boto3.client): the client used for making requests to ECS
    challenge (<class 'challenges.models.Challenge'>):
        The challenge object  for whom the task definition is being registered.
    client_token (str): The client token generated by client_token_generator()

    Returns:
    dict: The response returned by the create_service method from boto3.
        If unsuccesful, returns an error dictionary
    """

    queue_name = challenge.queue
    service_name = get_ecs_service_name(queue_name)
    if (
        challenge.workers is None
    ):  # Verify if the challenge is new (i.e, service not yet created.).
        if challenge.task_def_arn == "" or challenge.task_def_arn is None:
            response = register_task_def_by_challenge_pk(
                client, queue_name, challenge
            )
            if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
                return response
        task_def_arn = challenge.task_def_arn
        if getattr(challenge, "use_fargate_spot", False):
            definition = {
                "cluster": COMMON_SETTINGS_DICT["CLUSTER"],
                "serviceName": service_name,
                "taskDefinition": task_def_arn,
                "desiredCount": 1,
                "clientToken": client_token,
                "platformVersion": "LATEST",
                "capacityProviderStrategy": get_capacity_provider_strategy(
                    challenge
                ),
                "networkConfiguration": {
                    "awsvpcConfiguration": {
                        "subnets": [
                            VPC_DICT["SUBNET_1"],
                            VPC_DICT["SUBNET_2"],
                        ],
                        "securityGroups": [VPC_DICT["SUBNET_SECURITY_GROUP"]],
                        "assignPublicIp": WORKER_ASSIGN_PUBLIC_IP,
                    }
                },
                "schedulingStrategy": "REPLICA",
                "deploymentController": {"type": "ECS"},
                "deploymentConfiguration": {
                    "deploymentCircuitBreaker": {
                        "enable": True,
                        "rollback": False,
                    }
                },
                "tags": [
                    {"key": "challenge_pk", "value": str(challenge.pk)},
                    {"key": "managed_by", "value": "evalai"},
                ],
                "propagateTags": "SERVICE",
            }
        else:
            definition = service_definition.format(
                CLUSTER=COMMON_SETTINGS_DICT["CLUSTER"],
                service_name=service_name,
                task_def_arn=task_def_arn,
                client_token=client_token,
                challenge_pk=str(challenge.pk),
                assign_public_ip=WORKER_ASSIGN_PUBLIC_IP,
                **VPC_DICT,
            )
            definition = load_aws_api_kwargs(definition)
        try:
            if pending_start is not None:
                previous = _prepare_code_upload_create(
                    client, challenge, definition, pending_start
                )
                if previous is not None:
                    return previous
                # The pending-start owner records creation and retries setup.
                return client.create_service(**definition)
            response = client.create_service(**definition)
            if response["ResponseMetadata"]["HTTPStatusCode"] == HTTPStatus.OK:
                challenge.workers = 1
                challenge.save(update_fields=["workers"])
                clear_observed_worker_error(challenge)
                # Set up auto-scaling and schedule cleanup
                scaling = setup_auto_scaling_for_service(challenge)
                scheduled = schedule_challenge_cleanup(challenge)
                if scaling is False or scheduled is False:
                    # Submissions and admin starts can also create a service
                    # outside a renewal job. Persist their remaining work.
                    from jobs.challenge_updates import request_update

                    request_update(challenge.pk, "end_date", replace=False)
                    return {
                        "Error": "Service created. Worker setup is pending.",
                        "ResponseMetadata": {
                            "HTTPStatusCode": HTTPStatus.SERVICE_UNAVAILABLE
                        },
                    }
            return response
        except ClientError as e:
            logger.warning(
                "Could not create service for challenge %s.", challenge.pk
            )
            return e.response
    else:
        message = (
            f"Worker service for challenge {challenge.pk} already exists. "
            "Please scale, stop or delete."
        )
        return {
            "Error": message,
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
        }


def _is_inactive_task_definition_error(error):
    """Return True when ECS rejects an update due to a deregistered task definition."""
    if isinstance(error, ClientError):
        error_response = error.response
    else:
        error_response = error
    error_code = error_response.get("Error", {}).get("Code")
    error_message = error_response.get("Error", {}).get("Message", "")
    return error_code == "ClientException" and (
        "TaskDefinition is inactive" in error_message
    )


def _get_ecs_service_task_definition_arn(client, service_name):
    """Return the task definition ARN currently attached to an ECS service."""
    response = client.describe_services(
        cluster=COMMON_SETTINGS_DICT["CLUSTER"],
        services=[service_name],
    )
    services = response.get("services", [])
    if not services:
        return None
    service = services[0]
    if service.get("status") == "INACTIVE":
        return None
    return service.get("taskDefinition")


def _sync_challenge_task_def_from_service(client, challenge, service_name):
    """
    Align challenge.task_def_arn with the ECS service's active task definition.

    Returns True when the challenge record was updated.
    """
    try:
        service_task_def_arn = _get_ecs_service_task_definition_arn(
            client, service_name
        )
    except ClientError as e:
        logger.warning(
            "Failed to fetch active task definition for service %s: %s",
            service_name,
            e,
        )
        return False
    if not service_task_def_arn:
        return False
    if challenge.task_def_arn == service_task_def_arn:
        return False
    logger.warning(
        "Syncing stale task_def_arn for challenge %s from %s to %s",
        challenge.pk,
        challenge.task_def_arn,
        service_task_def_arn,
    )
    challenge.task_def_arn = service_task_def_arn
    challenge.save(update_fields=["task_def_arn"])
    return True


def _build_update_service_kwargs(
    service_name, task_def_arn, num_of_tasks, force_new_deployment
):
    kwargs = update_service_args.format(
        CLUSTER=COMMON_SETTINGS_DICT["CLUSTER"],
        service_name=service_name,
        task_def_arn=task_def_arn,
        force_new_deployment=force_new_deployment,
        num_of_tasks=num_of_tasks,
    )
    return load_aws_api_kwargs(kwargs)


def update_service_by_challenge_pk(
    client, challenge, num_of_tasks, force_new_deployment=False
):
    """
    Updates the worker service for a challenge, and scales the number of workers to num_of_tasks.

    Parameters:
    client (boto3.client): the client used for making requests to ECS
    challenge (<class 'challenges.models.Challenge'>): The challenge object  for whom the task definition is being registered.
    num_of_tasks (int): Number of workers to scale to for the challenge.
    force_new_deployment (bool): Set True (mainly for restarting) to force ECS to
        redeploy tasks using the current task definition revision. This does not
        change the container image unless the task definition was updated.

    Returns:
    dict: The response returned by the update_service method from boto3. If unsuccesful, returns an error dictionary
    """

    queue_name = challenge.queue
    service_name = get_ecs_service_name(queue_name)
    task_def_arn = challenge.task_def_arn

    if force_new_deployment:
        kwargs = _build_update_service_kwargs(
            service_name, task_def_arn, num_of_tasks, force_new_deployment
        )
    else:
        # Scale/stop without sending taskDefinition so stale DB ARNs do not
        # block worker management when the ECS service still has an active one.
        kwargs = scale_service_args.format(
            CLUSTER=COMMON_SETTINGS_DICT["CLUSTER"],
            service_name=service_name,
            num_of_tasks=num_of_tasks,
        )
        kwargs = load_aws_api_kwargs(kwargs)

    try:
        response = client.update_service(**kwargs)
    except ClientError as e:
        if force_new_deployment and _is_inactive_task_definition_error(e):
            if _sync_challenge_task_def_from_service(
                client, challenge, service_name
            ):
                kwargs = _build_update_service_kwargs(
                    service_name,
                    challenge.task_def_arn,
                    num_of_tasks,
                    force_new_deployment,
                )
                try:
                    response = client.update_service(**kwargs)
                    if (
                        response["ResponseMetadata"]["HTTPStatusCode"]
                        == HTTPStatus.OK
                    ):
                        challenge.workers = num_of_tasks
                        challenge.save(update_fields=["workers"])
                    return response
                except ClientError as retry_error:
                    logger.exception(retry_error)
                    return retry_error.response
        logger.exception(e)
        return e.response

    if response["ResponseMetadata"]["HTTPStatusCode"] == HTTPStatus.OK:
        challenge.workers = num_of_tasks
        challenge.save(update_fields=["workers"])
        if not force_new_deployment:
            _sync_challenge_task_def_from_service(
                client, challenge, service_name
            )
    return response


@_guard_worker_change
def delete_service_by_challenge_pk(challenge):
    """
    Deletes the workers service of a challenge.

    Before deleting, it scales down the number of workers in the service to 0,
    then proceeds to delete the service.

    Parameters:
    challenge (<class 'challenges.models.Challenge'>):
        The challenge object for whom the task definition is being registered.

    Returns:
    dict: The response returned by the delete_service method from boto3
    """
    client = get_boto3_client("ecs", aws_keys)
    stored = challenge.task_def_arn
    queue_name = challenge.queue
    service_name = get_ecs_service_name(queue_name)
    kwargs = delete_service_args.format(
        CLUSTER=COMMON_SETTINGS_DICT["CLUSTER"],
        service_name=service_name,
        force=True,
    )
    kwargs = load_aws_api_kwargs(kwargs)
    try:
        # Clean up auto-scaling and EventBridge schedule before deleting
        cleanup_auto_scaling_for_service(challenge)

        if challenge.workers != 0:
            response = update_service_by_challenge_pk(
                client, challenge, 0, False
            )
            if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
                # If service doesn't exist, proceed to delete anyway (will be
                # handled gracefully)
                error_code = response.get("Error", {}).get("Code")
                if error_code != "ServiceNotFoundException":
                    return response

        response = client.delete_service(**kwargs)
    except ClientError as exc:
        if (
            exc.response.get("Error", {}).get("Code")
            != "ServiceNotFoundException"
        ):
            logger.warning(
                "Could not delete service for challenge %s.", challenge.pk
            )
            return exc.response
        response = {"ResponseMetadata": {"HTTPStatusCode": HTTPStatus.OK}}

    if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
        return response
    challenge.workers = None
    # Scaling may have synchronized another revision. Deletion can also
    # report a final attachment that raced the last read. Preserve both for
    # the expiry job even if retirement of the stored revision fails.
    detached = [
        revision
        for revision in (
            challenge.task_def_arn,
            response.get("service", {}).get("taskDefinition"),
        )
        if revision != stored
        and _same_worker_family(challenge, stored, revision)
    ]
    if stored and stored != challenge.task_def_arn:
        challenge.task_def_arn = stored
        challenge.save(update_fields=["workers", "task_def_arn"])
    else:
        challenge.save(update_fields=["workers"])
    result = retire_worker_definition(challenge, client) or response
    if detached:
        return {**result, "detached": detached}
    return result


def _same_worker_family(challenge, stored, attached):
    if not stored or not attached or not challenge.queue:
        return False
    family, _, revision = stored.rpartition(":")
    other, _, version = attached.rpartition(":")
    expected = sanitize_ecs_resource_name(challenge.queue)
    return (
        family == other
        and family.startswith("arn:")
        and family.endswith(f":task-definition/{expected}")
        and re.fullmatch("[1-9][0-9]*", revision) is not None
        and re.fullmatch("[1-9][0-9]*", version) is not None
    )


def _retire_detached(challenge, revisions, client=None):
    """Return only definitions whose retirement still needs confirmation."""
    return [
        revision
        for revision in dict.fromkeys(revisions)
        if revision != challenge.task_def_arn
        and _retire_definition(challenge, revision, client)
    ]


def _observed_service(client, challenge):
    """An empty mapping means confirmed absence. None means unknown."""
    try:
        result = client.describe_services(
            cluster=COMMON_SETTINGS_DICT["CLUSTER"],
            services=[get_ecs_service_name(challenge.queue)],
            include=["TAGS"],
        )
    except (BotoCoreError, ClientError):
        return None
    services, failures = result.get("services", []), result.get("failures", [])
    if (
        not services
        and len(failures) == 1
        and failures[0].get("reason") == "MISSING"
    ):
        return {}
    if len(services) != 1 or failures:
        return None
    service = services[0]
    if service.get("status") == "INACTIVE":
        return {}
    if _owns_worker_service(challenge, service) and service.get(
        "taskDefinition"
    ):
        return service
    return None


def retry_retirement(challenge, pending):
    if settings.DEBUG or not challenge.queue:
        return False
    client = get_boto3_client("ecs", aws_keys)
    service = _observed_service(client, challenge)
    if service is None:
        return False
    # The challenge may have been renewed since deletion. Never retire
    # the definition used by a replacement or its in-flight deployments.
    protected = {service.get("taskDefinition"), challenge.task_def_arn}
    protected.update(
        d.get("taskDefinition") for d in service.get("deployments", [])
    )
    revisions = pending.retiring_task_definitions
    if protected.intersection(revisions):
        return False
    remaining = _retire_detached(challenge, revisions, client)
    if remaining:
        pending.retiring_task_definitions = remaining
        pending.save(update_fields=["retiring_task_definitions"])
        return False
    return True


def retire_worker_definition(challenge, client=None):
    """Keep the previous revision for a retry until ECS confirms retirement."""
    if not challenge.task_def_arn:
        return None
    failure = _retire_definition(challenge, challenge.task_def_arn, client)
    if failure:
        return failure
    challenge.task_def_arn = ""
    challenge.save(update_fields=["task_def_arn"])
    return None


def _retire_definition(challenge, revision, client):
    if settings.DEBUG:
        return {
            "Error": "Worker management disabled.",
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
        }
    if client is None:
        client = get_boto3_client("ecs", aws_keys)
    try:
        client.deregister_task_definition(taskDefinition=revision)
    except BotoCoreError:
        return {
            "Error": "Worker definition retirement is unconfirmed.",
            "ResponseMetadata": {
                "HTTPStatusCode": HTTPStatus.SERVICE_UNAVAILABLE
            },
        }
    except ClientError as exc:
        if not _is_inactive_task_definition_error(exc) and (
            exc.response.get("Error", {}).get("Code")
            != "TaskDefinitionNotFound"
        ):
            logger.warning(
                "Could not retire worker definition for challenge %s.",
                challenge.pk,
            )
            return exc.response
    return None


def _owns_worker_service(challenge, service):
    tags = {tag["key"]: tag["value"] for tag in service.get("tags", [])}
    return (
        service.get("status") == "ACTIVE"
        and tags.get("managed_by") == "evalai"
        and tags.get("challenge_pk") == str(challenge.pk)
    )


def reconcile_worker_service(challenge, *, renewing=True, pending=None):
    """Reconcile ECS writes that may have outlived a rolled-back transaction."""
    if settings.DEBUG:
        return True
    if not challenge.queue:
        return False
    client = get_boto3_client("ecs", aws_keys)
    name = get_ecs_service_name(challenge.queue)
    try:
        result = client.describe_services(
            cluster=COMMON_SETTINGS_DICT["CLUSTER"],
            services=[name],
            include=["TAGS"],
        )
    except ClientError as exc:
        if (
            exc.response.get("Error", {}).get("Code")
            != "ServiceNotFoundException"
        ):
            return False
        result = {"failures": [{"reason": "MISSING"}]}
    services = result.get("services", [])
    failures = result.get("failures", [])
    if len(services) == 1 and not failures:
        service = services[0]
        if service.get("status") == "ACTIVE":
            if not _owns_worker_service(challenge, service):
                return False
            if not renewing and challenge.task_def_arn:
                # Bulk refresh can register a new revision without attaching
                # it to a stopped service. Only retire siblings of the stored
                # definition and only after the owned service is deleted.
                attached = service.get("taskDefinition")
                if attached != challenge.task_def_arn:
                    if pending is None or not _same_worker_family(
                        challenge, challenge.task_def_arn, attached
                    ):
                        return False
                    if attached not in pending.retiring_task_definitions:
                        pending.retiring_task_definitions.append(attached)
                if challenge.workers is None:
                    challenge.workers = service["desiredCount"]
                    challenge.save(update_fields=["workers"])
                return True
            # An interrupted teardown may have removed scaling before the
            # service was deleted. Reapply the current policy on renewal.
            if renewing:
                if setup_auto_scaling_for_service(challenge) is False:
                    return False
                # Registering the target can move the desired count inside
                # the configured bounds. Recheck identity and capacity.
                result = client.describe_services(
                    cluster=COMMON_SETTINGS_DICT["CLUSTER"],
                    services=[name],
                    include=["TAGS"],
                )
                services = result.get("services", [])
                if result.get("failures") or len(services) != 1:
                    return False
                service = services[0]
                if not _owns_worker_service(challenge, service):
                    return False
                # The service read may still predate registration. Leave
                # this renewal pending until ECS reports a count in range.
                minimum, maximum = _ecs_worker_bounds(challenge)
                if not minimum <= service["desiredCount"] <= maximum:
                    return False
            if challenge.workers is None:
                # Adopt a service that survived a transaction rollback.
                challenge.workers = service["desiredCount"]
                challenge.task_def_arn = service["taskDefinition"]
                challenge.save(update_fields=["workers", "task_def_arn"])
            elif challenge.workers != service["desiredCount"]:
                # A rollout or recovery owns any pending definition change.
                challenge.workers = service["desiredCount"]
                challenge.save(update_fields=["workers"])
            return True
        if service.get("status") != "INACTIVE":
            return False
    elif (
        services
        or len(failures) != 1
        or failures[0].get("reason") != "MISSING"
    ):
        return False

    if challenge.workers is not None:
        if not renewing:
            # Finish the existing deletion path, including log cleanup.
            return True
        # The old definition may already be inactive after an interrupted
        # teardown. Finish retirement before recreating with a fresh revision.
        if retire_worker_definition(challenge, client):
            return False
        challenge.workers = None
        challenge.save(update_fields=["workers"])
    elif renewing and challenge.task_def_arn:
        # A previous retirement may have succeeded just before rollback.
        # Preserve a valid dormant revision, including a pinned image.
        try:
            definition = client.describe_task_definition(
                taskDefinition=challenge.task_def_arn
            )["taskDefinition"]
        except ClientError as exc:
            if (
                exc.response.get("Error", {}).get("Code")
                != "TaskDefinitionNotFound"
            ):
                return False
        else:
            if definition.get("taskDefinitionArn") != challenge.task_def_arn:
                return False
            if definition.get("status") == "ACTIVE":
                return True
            if definition.get("status") not in {
                "INACTIVE",
                "DELETE_IN_PROGRESS",
            }:
                return False
        challenge.task_def_arn = ""
        challenge.save(update_fields=["task_def_arn"])
    return True


@_guard_worker_change
def service_manager(
    client,
    challenge,
    num_of_tasks=None,
    force_new_deployment=False,
    *,
    adjust_ceiling=False,
):
    """
    This method determines if the challenge is new or not,
    and accordingly calls <update or create>_by_challenge_pk.

    Called by: Start, Stop & Scale methods for multiple workers.

    Parameters:
    client (boto3.client): the client used for making requests to ECS.
    challenge (<class 'challenges.models.Challenge'>):
        The challenge object for whom the task definition is being registered.
    num_of_tasks: The number of workers to scale to (relevant only if the challenge is not new).
                  default: None

    Returns:
    dict: The response returned by the respective functions
        update_service_by_challenge_pk or create_service_by_challenge_pk
    """
    if adjust_ceiling:
        return _with_current_worker(
            challenge, _scale_service, client=client, num_of_tasks=num_of_tasks
        )
    return _with_current_worker(
        challenge,
        _manage_service,
        client=client,
        num_of_tasks=num_of_tasks,
        force_new_deployment=force_new_deployment,
    )


def _with_current_worker(challenge, change, **options):
    """Own the worker from the first revision read through attachment."""
    from .models import Challenge

    if not isinstance(challenge, Challenge) or not challenge.pk:
        return change(challenge=challenge, **options)
    with worker_change(challenge.pk) as acquired:
        current = (
            Challenge.objects.filter(
                pk=challenge.pk, workers=challenge.workers
            ).first()
            if acquired
            else None
        )
        if current is None:
            return {
                "Error": "Worker settings changed or are busy. Retry the operation.",
                "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.CONFLICT},
            }
        result = change(challenge=current, **options)
        # Keep the caller's diagnostic snapshot for the conditional clear.
        for field in (
            "workers",
            "max_ecs_workers",
            "task_def_arn",
            "worker_image_url",
            "worker_python_version",
        ):
            setattr(challenge, field, getattr(current, field))
        return result


_UNCHANGED_CEILING = object()  # Older challenges can have a null ceiling.


def _manage_service(
    client,
    challenge,
    num_of_tasks,
    force_new_deployment=False,
    *,
    previous_ceiling=_UNCHANGED_CEILING,
):
    if challenge.workers is not None:
        response = update_service_by_challenge_pk(
            client, challenge, num_of_tasks, force_new_deployment
        )
        # Handle ServiceNotFoundException: ECS service was deleted (e.g. after
        # AWS key rotation) but DB still has workers set. Sync state and
        # either create the service (start/restart) or treat stop as success.
        error_code = response.get("Error", {}).get("Code")
        if error_code == "ServiceNotFoundException":
            if num_of_tasks == 0:
                challenge.workers = 0
                challenge.save(update_fields=["workers"])
                return {"ResponseMetadata": {"HTTPStatusCode": HTTPStatus.OK}}
            # num_of_tasks > 0: create the service
            challenge.workers = None
            # A guarded create rereads the challenge. Persist the limit
            # already applied to the provider with the missing-service state.
            fields = ["workers"]
            if previous_ceiling is not _UNCHANGED_CEILING:
                fields.append("max_ecs_workers")
            challenge.save(update_fields=fields)
            client_token = client_token_generator(challenge.pk)
            response = create_service_by_challenge_pk(
                client, challenge, client_token
            )
            if (
                num_of_tasks is not None
                and num_of_tasks > 1
                and response["ResponseMetadata"]["HTTPStatusCode"]
                == HTTPStatus.OK
            ):
                # A new service starts at one. Restore the requested count.
                response = update_service_by_challenge_pk(
                    client, challenge, num_of_tasks
                )
            if (
                previous_ceiling is not _UNCHANGED_CEILING
                and response["ResponseMetadata"]["HTTPStatusCode"]
                != HTTPStatus.OK
            ):
                challenge.max_ecs_workers = previous_ceiling
                challenge.save(update_fields=["max_ecs_workers"])
        return response
    else:
        client_token = client_token_generator(challenge.pk)
        response = create_service_by_challenge_pk(
            client, challenge, client_token
        )
        return response


def stop_ec2_instance(challenge):
    """
    Stop the EC2 instance associated with a challenge if status checks are ready.

    Args:
        challenge (Challenge): The challenge for which the EC2 instance needs to be stopped.

    Returns:
        dict: A dictionary containing the status and message of the stop operation.
    """
    target_instance_id = challenge.ec2_instance_id

    ec2 = get_boto3_client("ec2", aws_keys)
    status_response = ec2.describe_instance_status(
        InstanceIds=[target_instance_id]
    )

    if status_response["InstanceStatuses"]:
        instance_status = status_response["InstanceStatuses"][0]
        system_status = instance_status["SystemStatus"]["Status"]
        instance_status_check = instance_status["InstanceStatus"]["Status"]

        if system_status == "ok" and instance_status_check == "ok":
            instance_state = instance_status["InstanceState"]["Name"]

            if instance_state == "running":
                try:
                    response = ec2.stop_instances(
                        InstanceIds=[target_instance_id]
                    )
                    message = f"Instance for challenge {challenge.pk} successfully stopped."
                    return {
                        "response": response,
                        "message": message,
                    }
                except ClientError as e:
                    logger.exception(e)
                    return {
                        "error": e.response,
                    }
            else:
                message = (
                    f"Instance for challenge {challenge.pk} is not running. "
                    "Please ensure the instance is running."
                )
                return {
                    "error": message,
                }
        else:
            message = (
                f"Instance status checks are not ready for challenge {challenge.pk}. "
                "Please wait for the status checks to pass."
            )
            return {
                "error": message,
            }
    else:
        message = (
            f"Instance for challenge {challenge.pk} not found. "
            "Please ensure the instance exists."
        )
        return {
            "error": message,
        }


def describe_ec2_instance(challenge):
    """
    Describe the EC2 instance associated with a challenge.

    Args:
        challenge (Challenge): The challenge for which the EC2 instance description is needed.

    Returns:
        dict: A dictionary containing the status and message of the operation.
    """
    target_instance_id = challenge.ec2_instance_id
    try:
        ec2 = get_boto3_client("ec2", aws_keys)
        response = ec2.describe_instances(InstanceIds=[target_instance_id])

        instances = [
            instance
            for reservation in response["Reservations"]
            for instance in reservation["Instances"]
        ]
        instance = instances[0]
        return {"message": instance}
    except Exception as e:
        logger.exception(e)
        return {
            "error": e.response,
        }


def start_ec2_instance(challenge):
    """
    Start the EC2 instance associated with a challenge.

    Args:
        challenge (Challenge): The challenge for which the EC2 instance needs to be started.

    Returns:
        dict: A dictionary containing the status and message of the start operation.
    """

    target_instance_id = challenge.ec2_instance_id

    ec2 = get_boto3_client("ec2", aws_keys)
    response = ec2.describe_instances(InstanceIds=[target_instance_id])

    instances = [
        instance
        for reservation in response["Reservations"]
        for instance in reservation["Instances"]
    ]

    if instances:
        instance = instances[0]
        instance_id = instance["InstanceId"]
        if instance["State"]["Name"] == "stopped":
            try:
                response = ec2.start_instances(InstanceIds=[instance_id])
                message = f"Instance for challenge {challenge.pk} successfully started."
                return {
                    "response": response,
                    "message": message,
                }
            except ClientError as e:
                logger.exception(e)
                return {
                    "error": e.response,
                }
        else:
            message = (
                f"Instance for challenge {challenge.pk} is running. "
                "Please ensure the instance is stopped."
            )
            return {
                "error": message,
            }
    else:
        message = (
            f"Instance for challenge {challenge.pk} not found. "
            "Please ensure the instance exists."
        )
        return {
            "error": message,
        }


def restart_ec2_instance(challenge):
    """
    Reboot the EC2 instance associated with a challenge.

    Args:
        challenge (Challenge): The challenge for which the EC2 instance needs to be restarted.

    Returns:
        dict: A dictionary containing the status and message of the reboot operation.
    """

    target_instance_id = challenge.ec2_instance_id

    ec2 = get_boto3_client("ec2", aws_keys)

    try:
        response = ec2.reboot_instances(InstanceIds=[target_instance_id])
        message = (
            f"Instance for challenge {challenge.pk} successfully restarted."
        )
        return {
            "response": response,
            "message": message,
        }
    except ClientError as e:
        logger.exception(e)
        return {
            "error": e.response,
        }


def terminate_ec2_instance(challenge):
    """
    Terminate the EC2 instance associated with a challenge.

    Args:
        challenge (Challenge): The challenge for which the EC2 instance needs to be terminated.

    Returns:
        dict: A dictionary containing the status and message of the terminated operation.
    """

    target_instance_id = challenge.ec2_instance_id

    ec2 = get_boto3_client("ec2", aws_keys)

    try:
        response = ec2.terminate_instances(InstanceIds=[target_instance_id])
        challenge.ec2_instance_id = ""
        challenge.save()
        message = (
            f"Instance for challenge {challenge.pk} successfully terminated."
        )
        return {
            "response": response,
            "message": message,
        }
    except ClientError as e:
        logger.exception(e)
        return {
            "error": e.response,
        }


def create_ec2_instance(
    challenge,
    ec2_storage=None,
    worker_instance_type=None,
    worker_image_url=None,
):
    """
    Create the EC2 instance associated with a challenge.

    Args:
        challenge (Challenge): The challenge for which the EC2 instance needs to be created.

    Returns:
        dict: A dictionary containing the status and message of the creation operation.
    """

    target_instance_id = challenge.ec2_instance_id
    if target_instance_id:
        return {
            "error": f"Challenge {challenge.pk} has existing EC2 instance ID. "
            "Please ensure there is no existing associated instance before trying to create one."
        }
    if not _has_permanent_keys(aws_keys):
        return {"error": WORKER_KEYS_MISSING}

    ec2 = get_boto3_client("ec2", aws_keys)

    with open("/code/scripts/deployment/deploy_ec2_worker.sh") as f:
        ec2_worker_script = f.read()

    if ec2_storage:
        challenge.ec2_storage = ec2_storage

    if worker_instance_type:
        challenge.worker_instance_type = worker_instance_type

    if worker_image_url:
        challenge.worker_image_url = worker_image_url
    else:
        challenge.worker_image_url = (
            ""
            if challenge.worker_image_url is None
            else challenge.worker_image_url
        )

    worker_python_version = ensure_challenge_worker_python_version(challenge)

    variables = {
        "AWS_ACCOUNT_ID": aws_keys["AWS_ACCOUNT_ID"],
        "AWS_ACCESS_KEY_ID": aws_keys["AWS_ACCESS_KEY_ID"],
        "AWS_SECRET_ACCESS_KEY": aws_keys["AWS_SECRET_ACCESS_KEY"],
        "AWS_REGION": aws_keys["AWS_REGION"],
        "PK": str(challenge.pk),
        "QUEUE": challenge.queue,
        "ENVIRONMENT": settings.ENVIRONMENT,
        "CUSTOM_WORKER_IMAGE": challenge.worker_image_url,
        "WORKER_PYTHON_VERSION": worker_python_version,
    }

    for key, value in variables.items():
        ec2_worker_script = ec2_worker_script.replace("${" + key + "}", value)

    instance_name = f"Worker-Instance-{settings.ENVIRONMENT}-{challenge.pk}"
    blockDeviceMappings = [
        {
            "DeviceName": "/dev/sda1",
            "Ebs": {
                "DeleteOnTermination": True,
                "VolumeSize": challenge.ec2_storage,  # TODO: Make this customizable
                "VolumeType": "gp2",
            },
        },
    ]

    try:
        response = ec2.run_instances(
            BlockDeviceMappings=blockDeviceMappings,
            ImageId="ami-0747bdcabd34c712a",  # TODO: Make this customizable
            InstanceType=challenge.worker_instance_type,
            MinCount=1,
            MaxCount=1,
            SubnetId=VPC_DICT["SUBNET_1"],
            KeyName="cloudcv_2016",  # TODO: Remove hardcoding
            TagSpecifications=[
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "Name", "Value": instance_name},
                    ],
                }
            ],
            UserData=ec2_worker_script,
        )
        challenge.uses_ec2_worker = True
        challenge.ec2_instance_id = response["Instances"][0]["InstanceId"]
        challenge.save()
        message = (
            f"Instance for challenge {challenge.pk} successfully created."
        )
        return {
            "response": response,
            "message": message,
        }
    except ClientError as e:
        logger.exception(e)
        return {
            "error": e.response,
        }


def update_sqs_retention_period(challenge):
    """
    Update the SQS retention period for a challenge.

    Args:
        challenge (Challenge): The challenge for which the SQS retention period is to be updated.

    Returns:
        dict: A dictionary containing the status and message of the operation.
    """
    sqs_retention_period = str(challenge.sqs_retention_period)
    try:
        sqs = get_boto3_client("sqs", aws_keys)
        queue_url = sqs.get_queue_url(QueueName=challenge.queue)["QueueUrl"]
        response = sqs.set_queue_attributes(
            QueueUrl=queue_url,
            Attributes={"MessageRetentionPeriod": sqs_retention_period},
        )
        return {"message": response}
    except Exception as e:
        logger.exception(e)
        return {
            "error": str(e),
        }


def start_workers(queryset):
    """
    The function called by the admin action method to start all the selected workers.

    Calls the service_manager method. Before calling, checks if all the workers are incactive.

    Parameters:
    queryset (<class 'django.db.models.query.QuerySet'>): The queryset of selected challenges in the django admin page.

    Returns:
    dict: keys-> 'count': the number of workers successfully started.
                 'failures': a dict of all the failures with their error messages and the challenge pk
    """
    if settings.DEBUG:
        failures = []
        for challenge in queryset:
            failures.append(
                {
                    "message": "Workers cannot be started on AWS ECS service in development environment",
                    "challenge_pk": challenge.pk,
                }
            )
        return {"count": 0, "failures": failures}

    client = get_boto3_client("ecs", aws_keys)
    count = 0
    failures = []
    for challenge in queryset:
        if (challenge.workers == 0) or (challenge.workers is None):
            previous_error = challenge.evaluation_module_error
            response = service_manager(
                client, challenge=challenge, num_of_tasks=1
            )
            if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
                failures.append(
                    {
                        "message": response["Error"],
                        "challenge_pk": challenge.pk,
                    }
                )
                continue
            # Clear any OOM or evaluation module error on successful start
            if challenge.evaluation_module_error == previous_error:
                clear_observed_worker_error(challenge)
            count += 1
        else:
            response = "Please select challenge with inactive workers only."
            failures.append(
                {"message": response, "challenge_pk": challenge.pk}
            )
    return {"count": count, "failures": failures}


def stop_workers(queryset):
    """
    The function called by the admin action method to stop all the selected workers.

    Calls the service_manager method. Before calling, verifies that the challenge is not new, and is active.

    Parameters:
    queryset (<class 'django.db.models.query.QuerySet'>): The queryset of selected challenges in the django admin page.

    Returns:
    dict: keys-> 'count': the number of workers successfully stopped.
                 'failures': a dict of all the failures with their error messages and the challenge pk
    """
    if settings.DEBUG:
        failures = []
        for challenge in queryset:
            failures.append(
                {
                    "message": "Workers cannot be stopped on AWS ECS service in development environment",
                    "challenge_pk": challenge.pk,
                }
            )
        return {"count": 0, "failures": failures}

    client = get_boto3_client("ecs", aws_keys)
    count = 0
    failures = []
    for challenge in queryset:
        if (challenge.workers is not None) and (challenge.workers > 0):
            response = service_manager(
                client, challenge=challenge, num_of_tasks=0
            )
            if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
                failures.append(
                    {
                        "message": response["Error"],
                        "challenge_pk": challenge.pk,
                    }
                )
                continue
            count += 1
        else:
            response = "Please select challenges with active workers only."
            failures.append(
                {"message": response, "challenge_pk": challenge.pk}
            )
    return {"count": count, "failures": failures}


def _scale_snapshot(challenge):
    return {
        "queue": challenge.queue,
        "definition": challenge.task_def_arn,
        "workers": challenge.workers,
        "ceiling": challenge.max_ecs_workers,
    }


def _confirmed_count(service, challenge):
    if (
        service
        and challenge.task_def_arn
        and service["taskDefinition"] == challenge.task_def_arn
        and type(service.get("desiredCount")) is int
        and service["desiredCount"] >= 0
    ):
        return service["desiredCount"]
    return None


def _reconcile_scale_timeout(client, challenge, num_of_tasks, previous):
    """Do not compensate an ambiguous write from an immediately stale read."""
    service = _observed_service(client, challenge)
    if (
        challenge.workers is not None
        and _confirmed_count(service, challenge) == num_of_tasks
    ):
        challenge.workers = num_of_tasks
        challenge.save(update_fields=["workers"])
        return {"ResponseMetadata": {"HTTPStatusCode": HTTPStatus.OK}}

    from jobs.challenge_updates import defer_scale

    defer_scale(
        challenge.pk,
        {
            "requested": num_of_tasks,
            "previous_ceiling": previous,
            "snapshot": _scale_snapshot(challenge),
        },
    )
    return {
        "Error": "Worker count unconfirmed. Reconciliation is pending.",
        "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.SERVICE_UNAVAILABLE},
    }


def retry_scale(challenge, pending):
    """Confirm the original scale or compensate its bounds, never replay a stale count."""
    from django.utils import timezone
    from jobs.challenge_updates import request_update

    request = pending.scale_request
    if _scale_snapshot(challenge) != request["snapshot"]:
        # A later worker change owns the new state.
        return True
    if (
        settings.DEBUG
        or not challenge.queue
        or challenge.remote_evaluation
        or challenge.uses_ec2_worker
    ):
        return False
    service = _observed_service(get_boto3_client("ecs", aws_keys), challenge)
    if service is None:
        return False
    count = _confirmed_count(service, challenge)
    if service and count is None:
        return False
    if count != request["requested"]:
        # Give a timed-out write a full sweep interval to become visible.
        if pending.requested_at > timezone.now() - timedelta(minutes=5):
            return False
        if challenge.max_ecs_workers != request["previous_ceiling"]:
            challenge.max_ecs_workers = request["previous_ceiling"]
            if service and not setup_auto_scaling_for_service(challenge):
                return False
    if challenge.workers is None and service:
        # A timed-out create may still need scaling and cleanup setup.
        request_update(challenge.pk, "end_date", replace=False)
    challenge.workers = count
    challenge.save(update_fields=["workers", "max_ecs_workers"])
    return True


def _scale_service(client, challenge, num_of_tasks):
    # Set the ceiling on the locked, reloaded challenge. Recovery must use
    # that same limit if ECS loses the service between the two operations.
    previous = challenge.max_ecs_workers
    changed = num_of_tasks > 0 and num_of_tasks != previous
    if changed:
        challenge.max_ecs_workers = num_of_tasks
        if not setup_auto_scaling_for_service(challenge):
            challenge.max_ecs_workers = previous
            return {
                "Error": "Failed to update auto-scaling configuration. Workers were not scaled.",
                "ResponseMetadata": {
                    "HTTPStatusCode": HTTPStatus.SERVICE_UNAVAILABLE
                },
            }
    options = {"previous_ceiling": previous} if changed else {}
    try:
        response = _manage_service(
            client, challenge=challenge, num_of_tasks=num_of_tasks, **options
        )
    except BotoCoreError:
        # Keep the bounds already installed on the provider until the
        # outcome of the update (including a replacement) is known.
        if changed:
            challenge.save(update_fields=["max_ecs_workers"])
        return _reconcile_scale_timeout(
            client, challenge, num_of_tasks, previous
        )
    if changed:
        if response["ResponseMetadata"]["HTTPStatusCode"] == HTTPStatus.OK:
            challenge.save(update_fields=["max_ecs_workers"])
        else:
            challenge.max_ecs_workers = previous
            if not setup_auto_scaling_for_service(challenge):
                logger.error(
                    "Failed to restore auto-scaling ceiling for "
                    "challenge %s; AWS bounds may be inconsistent.",
                    challenge.pk,
                )
    return response


def scale_workers(queryset, num_of_tasks):
    """
    The function called by the admin action method to scale all the selected workers.

    Checks whether the requested capacity differs before taking worker ownership.

    Scaling to a non-zero count also moves the Application Auto Scaling ceiling
    to match. The scale-up policy uses ExactCapacity, so leaving a stale ceiling
    behind would let the next queue-depth alarm override the requested count in
    whichever direction the ceiling disagrees.

    Parameters:
    queryset (<class 'django.db.models.query.QuerySet'>): The queryset of selected challenges in the django admin page.

    Returns:
    dict: keys-> 'count': the number of workers successfully started.
                 'failures': a dict of all the failures with their error messages and the challenge pk
    """
    if settings.DEBUG:
        failures = []
        for challenge in queryset:
            failures.append(
                {
                    "message": "Workers cannot be scaled on AWS ECS service in development environment",
                    "challenge_pk": challenge.pk,
                }
            )
        return {"count": 0, "failures": failures}

    client = get_boto3_client("ecs", aws_keys)
    count = 0
    failures = []
    for challenge in queryset:
        if challenge.workers is None:
            response = "Please start worker(s) before scaling."
            failures.append(
                {"message": response, "challenge_pk": challenge.pk}
            )
            continue
        if num_of_tasks == challenge.workers:
            response = f"Please scale to a different number. Challenge has {num_of_tasks} worker(s)."
            failures.append(
                {"message": response, "challenge_pk": challenge.pk}
            )
            continue
        response = service_manager(
            client,
            challenge=challenge,
            num_of_tasks=num_of_tasks,
            adjust_ceiling=True,
        )
        if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
            failures.append(
                {"message": response["Error"], "challenge_pk": challenge.pk}
            )
            continue
        count += 1
    return {"count": count, "failures": failures}


@_guard_worker_change
def scale_resources(challenge, worker_cpu_cores, worker_memory):
    """
    The function called by scale_resources_by_challenge_pk to send the AWS ECS request to update the resources used by
    a challenge's workers.

    Registers a new task definition with updated resources and deregisters the
    previous task definition after the new revision is saved.

    Parameters:
    challenge (): The challenge object for whom the task definition is being registered.
    worker_cpu_cores (int): vCPU (1 CPU core = 1024 vCPU) that should be assigned to workers.
    worker_memory (int): The amount of memory (MB) that should be assigned to each worker.

    Returns:
    dict: keys-> 'count': the number of workers successfully started.
                 'failures': a dict of all the failures with their error messages and the challenge pk
    """

    client = get_boto3_client("ecs", aws_keys)

    if (
        challenge.worker_cpu_cores == worker_cpu_cores
        and challenge.worker_memory == worker_memory
    ):
        return {
            "Success": True,
            "Message": "Worker not modified",
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.OK},
        }

    if not challenge.task_def_arn:
        message = f"Error. No active task definition registered for the challenge {challenge.pk}."
        return {
            "Error": message,
            "ResponseMetadata": {"HTTPStatusCode": HTTPStatus.BAD_REQUEST},
        }

    previous_task_def_arn = challenge.task_def_arn

    image_settings = get_image_settings_for_challenge(challenge)
    task_def, error_response = build_task_definition_dict(
        challenge,
        challenge.queue,
        image_settings=image_settings,
        worker_cpu_cores=worker_cpu_cores,
        worker_memory=worker_memory,
    )
    if error_response:
        return error_response

    try:
        response = client.register_task_definition(**task_def)
        if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
            return response

        challenge.worker_cpu_cores = worker_cpu_cores
        challenge.worker_memory = worker_memory
        task_def_arn = response["taskDefinition"]["taskDefinitionArn"]

        challenge.task_def_arn = task_def_arn
        challenge.save()
        force_new_deployment = False
        service_name = get_ecs_service_name(challenge.queue)
        num_of_tasks = challenge.workers
        kwargs = update_service_args.format(
            CLUSTER=COMMON_SETTINGS_DICT["CLUSTER"],
            service_name=service_name,
            task_def_arn=task_def_arn,
            num_of_tasks=num_of_tasks,
            force_new_deployment=force_new_deployment,
        )
        kwargs = load_aws_api_kwargs(kwargs)
        response = client.update_service(**kwargs)

        try:
            deregister_response = client.deregister_task_definition(
                taskDefinition=previous_task_def_arn
            )
            if (
                deregister_response["ResponseMetadata"]["HTTPStatusCode"]
                != HTTPStatus.OK
            ):
                logger.warning(
                    "Failed to deregister old task definition %s: %s",
                    previous_task_def_arn,
                    deregister_response,
                )
        except ClientError as e:
            logger.warning(
                "Failed to deregister old task definition %s: %s",
                previous_task_def_arn,
                e,
            )

        return response
    except ClientError as e:
        logger.exception(e)
        return e.response


def delete_workers(queryset, *, pending=None):
    """
    The function called by the admin action method to delete all the selected workers.

    Calls the delete_service_by_challenge_pk method. Before calling, verifies that the challenge is not new.

    Parameters:
    queryset (<class 'django.db.models.query.QuerySet'>): The queryset of selected challenges in the django admin page.

    Returns:
    dict: keys-> 'count': the number of workers successfully stopped.
                 'failures': a dict of all the failures with their error messages and the challenge pk
    """
    if settings.DEBUG:
        failures = []
        for challenge in queryset:
            failures.append(
                {
                    "message": "Workers cannot be deleted on AWS ECS service in development environment",
                    "challenge_pk": challenge.pk,
                }
            )
        return {"count": 0, "failures": failures}

    count = 0
    failures = []
    for challenge in queryset:
        if challenge.workers is not None:
            response = delete_service_by_challenge_pk(challenge=challenge)
            if challenge.workers is None:
                revisions = list(response.get("detached", []))
                if pending and pending.retiring_task_definitions:
                    revisions = pending.retiring_task_definitions + revisions
                    pending.retiring_task_definitions = []
                    pending.save(update_fields=["retiring_task_definitions"])
                remaining = _retire_detached(challenge, revisions)
                if remaining:
                    from jobs.challenge_updates import defer_retirement

                    # Admin deletes and expiry share the independent retry.
                    defer_retirement(challenge.pk, remaining)
            if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
                failures.append(
                    {
                        "message": response["Error"],
                        "challenge_pk": challenge.pk,
                    }
                )
                continue
            count += 1
            log_group_name = get_log_group_name(challenge.pk)
            delete_log_group(log_group_name)
        else:
            response = "Please select challenges with active workers only."
            failures.append(
                {"message": response, "challenge_pk": challenge.pk}
            )
    return {"count": count, "failures": failures}


def restart_workers(queryset):
    """
    The function called by the admin action method to restart all the selected workers.

    Calls the service_manager method. Before calling, verifies that the challenge worker(s) is(are) active.

    Parameters:
    queryset (<class 'django.db.models.query.QuerySet'>): The queryset of selected challenges in the django admin page.

    Returns:
    dict: keys-> 'count': the number of workers successfully stopped.
                 'failures': a dict of all the failures with their error messages and the challenge pk
    """
    if settings.DEBUG:
        failures = []
        for challenge in queryset:
            failures.append(
                {
                    "message": "Workers cannot be restarted on AWS ECS service in development environment",
                    "challenge_pk": challenge.pk,
                }
            )
        return {"count": 0, "failures": failures}

    client = get_boto3_client("ecs", aws_keys)
    count = 0
    failures = []
    for challenge in queryset:
        if (challenge.workers is not None) and (challenge.workers > 0):
            response = refresh_task_definition_for_challenge(
                challenge, client=client
            )
            if response.get("skipped"):
                failures.append(
                    {
                        "message": (
                            "Worker task definition refresh is not supported "
                            "for this challenge type."
                        ),
                        "challenge_pk": challenge.pk,
                    }
                )
                continue
            if response["ResponseMetadata"]["HTTPStatusCode"] != HTTPStatus.OK:
                failures.append(
                    {
                        "message": response.get(
                            "Error", "Failed to restart worker."
                        ),
                        "challenge_pk": challenge.pk,
                    }
                )
                continue
            # Clear any OOM or evaluation module error on successful restart
            clear_observed_worker_error(challenge)
            count += 1
        else:
            response = "Please select challenges with active workers only."
            failures.append(
                {"message": response, "challenge_pk": challenge.pk}
            )
    return {"count": count, "failures": failures}


def _file_content_changed(old_field, new_field):
    """Compare two Django FileField values by content hash, not path.

    Returns True if the file content actually changed, False if identical.
    Handles cases where one or both fields are empty/missing.
    """
    if bool(old_field) != bool(new_field):
        return True
    if not old_field and not new_field:
        return False
    try:
        old_field.seek(0)
        old_hash = hashlib.md5(old_field.read()).hexdigest()
        old_field.seek(0)
        new_field.seek(0)
        new_hash = hashlib.md5(new_field.read()).hexdigest()
        new_field.seek(0)
        return old_hash != new_hash
    except Exception:
        return True


def restart_workers_signal_callback(sender, instance, field_name, **kwargs):
    """Record a single restart for a change in worker input content."""
    if settings.DEBUG:
        return
    fields = kwargs.get("update_fields")
    if fields is not None and field_name not in fields:
        return
    previous = getattr(instance, f"_original_{field_name}")
    current = getattr(instance, field_name)
    setattr(instance, f"_original_{field_name}", current)
    # Unchanged fields can still refer to unavailable storage. Only read
    # file contents when the model actually received a replacement.
    if previous is current or not _file_content_changed(previous, current):
        return

    from jobs.challenge_updates import request_update

    challenge = (
        instance.challenge if field_name == "test_annotation" else instance
    )
    if challenge.workers not in (None, 0):
        request_update(challenge.pk, "restart")


def get_logs_from_cloudwatch(
    log_group_name,
    log_stream_prefix,
    start_time,
    end_time,
    pattern,
    limit,
    *,
    extra_secrets=(),
):
    """
    To fetch logs of a container from cloudwatch within a specific time frame.
    """
    if settings.DEBUG:
        return [
            "The worker logs in the development environment are available on the terminal. Please use docker-compose logs -f worker to view the logs."
        ]
    redact = WorkerLogRedactor(extra_secrets)
    params = {
        "logGroupName": log_group_name,
        "logStreamNamePrefix": log_stream_prefix,
        "startTime": start_time,
        "endTime": end_time,
        "filterPattern": pattern,
        "limit": limit,
    }
    logs = []
    try:
        client = get_boto3_client("logs", aws_keys)
        while True:
            response = client.filter_log_events(**params)
            logs.extend(
                redact(event["message"]) for event in response["events"]
            )
            if not response.get("nextToken"):
                return logs
            params["nextToken"] = response["nextToken"]
    except Exception as exc:
        response = getattr(exc, "response", None)
        error = response.get("Error") if isinstance(response, dict) else None
        if (
            isinstance(error, dict)
            and error.get("Code") == "ResourceNotFoundException"
        ):
            return logs
        # SDK exceptions can include credentials or signed request details.
        logger.error("Worker log retrieval failed (%s)", type(exc).__name__)
        return ["Unable to retrieve worker logs."]


def get_task_definition_log_groups(definition):
    """
    Return the (log group, region) pairs a task definition's containers log to.

    The awslogs driver writes to the group and region named in each
    container's log configuration, which need not be the region EvalAI's own
    AWS clients use, so retention has to be set there.
    """
    log_groups = []
    for container in definition.get("containerDefinitions", []):
        log_configuration = container.get("logConfiguration") or {}
        if log_configuration.get("logDriver") != "awslogs":
            continue
        options = log_configuration.get("options") or {}
        log_group = (
            options.get("awslogs-group"),
            options.get("awslogs-region"),
        )
        if all(log_group) and log_group not in log_groups:
            log_groups.append(log_group)
    return log_groups


def set_log_group_retention(log_group_name, region):
    """
    Create a worker log group if it does not exist, and set its retention.

    The ECS awslogs driver creates the group when the first task starts, with
    no retention, so its logs would otherwise be kept and billed forever.
    Creating it first means it has a retention period from the start.

    Errors are logged, not raised: a log group without retention must never
    stop a challenge's workers from being set up.
    """
    if settings.DEBUG:
        return
    client = get_boto3_client("logs", {**aws_keys, "AWS_REGION": region})
    if client is None:
        return
    try:
        try:
            client.create_log_group(logGroupName=log_group_name)
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceAlreadyExistsException":
                raise
        client.put_retention_policy(
            logGroupName=log_group_name,
            retentionInDays=settings.CHALLENGE_WORKER_LOG_RETENTION_DAYS,
        )
    except (ClientError, BotoCoreError) as e:
        logger.warning("Worker log retention failed (%s)", type(e).__name__)


def delete_log_group(log_group_name):
    if settings.DEBUG:
        pass
    else:
        try:
            client = get_boto3_client("logs", aws_keys)
            client.delete_log_group(logGroupName=log_group_name)
        except Exception:
            logger.warning("Could not delete the worker log group.")


def get_nodegroup_name_for_challenge(challenge_obj):
    """
    Build the deterministic nodegroup name for a challenge.

    The name is derived from the challenge rather than stored, so recreating a
    nodegroup reuses the same name and leaves
    ChallengeEvaluationCluster.nodegroup_name (which autoscaling targets) valid.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
    Returns:
        {str} -- nodegroup name
    """
    environment_suffix = "{}-{}".format(challenge_obj.pk, settings.ENVIRONMENT)
    return "{}-{}-nodegroup".format(
        challenge_obj.title.replace(" ", "-")[:20], environment_suffix
    )


# A Spot challenge also gets an On-Demand nodegroup, held at zero nodes, for
# the submissions Spot cannot run: the worker moves a submission there when
# its Job has used up its Spot disruptions, or has waited too long with no
# Spot node up. The autoscale Lambda scales it like the main nodegroup.
ON_DEMAND_FALLBACK_NODEGROUP_SUFFIX = "-on-demand"
EKS_NODEGROUP_NAME_MAX_LENGTH = 63
# A fallback sync's calls to EKS, including its waits to delete the old
# fallback (under up to two names) and for the new one to become ACTIVE,
# end by one deadline: its task's soft time limit, less a margin for its
# calls to the database. Its EKS client gives up on a request, retries
# included, within FALLBACK_EKS_REQUEST_MAX_SECONDS, and no request starts
# with less time than that left.
FALLBACK_SYNC_MARGIN_SECONDS = 5 * 60
FALLBACK_NODEGROUP_POLL_SECONDS = 30
FALLBACK_EKS_CLIENT_CONFIG = Config(
    connect_timeout=10,
    read_timeout=30,
    retries={"total_max_attempts": 3, "mode": "standard"},
)
FALLBACK_EKS_REQUEST_MAX_SECONDS = 3 * 60


# A fallback sync that finds another one running for the same challenge
# tries again this often, for longer than one can hold it.
FALLBACK_SYNC_RETRY_SECONDS = 60
FALLBACK_SYNC_MAX_RETRIES = 60


class FallbackSyncBusy(Exception):
    """Another fallback sync of the same challenge is running."""


def _get_fallback_sync_soft_time_limit():
    """Return a fallback sync task's soft time limit, in seconds."""
    soft_time_limit = getattr(settings, "CELERY_TASK_SOFT_TIME_LIMIT", None)
    return soft_time_limit or 25 * 60


def get_fallback_sync_deadline():
    """Return the time.monotonic() by which a fallback sync's calls end."""
    budget = (
        _get_fallback_sync_soft_time_limit() - FALLBACK_SYNC_MARGIN_SECONDS
    )
    return time.monotonic() + max(budget, 0)


def _has_time_for_request(deadline):
    """Return True if an EKS request started now ends by deadline."""
    return deadline - time.monotonic() >= FALLBACK_EKS_REQUEST_MAX_SECONDS


def _get_nodegroup_status(client, cluster_name, nodegroup_name):
    """
    Return a nodegroup's status, such as ACTIVE, or None if it is gone.

    Raises:
        ClientError, BotoCoreError: when EKS cannot be asked
    """
    try:
        return client.describe_nodegroup(
            clusterName=cluster_name, nodegroupName=nodegroup_name
        )["nodegroup"]["status"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            return None
        raise


def _wait_for_nodegroup(
    client, cluster_name, nodegroup_name, wanted, deadline
):
    """
    Poll a nodegroup until its status is wanted, or it is gone if wanted is
    None, ending by deadline.

    Returns:
        {str or None} -- None once it is as wanted, or why not: a status it
            does not leave by itself, such as CREATE_FAILED or
            DELETE_FAILED, an error from EKS, or running out of time
    """
    while True:
        if not _has_time_for_request(deadline):
            return "no time was left to check it"
        try:
            status = _get_nodegroup_status(
                client, cluster_name, nodegroup_name
            )
        except (ClientError, BotoCoreError, KeyError) as e:
            logger.exception(e)
            return "could not check it: {}".format(e)
        if status == wanted:
            return None
        if status is None:
            return "it no longer exists"
        if status.endswith("_FAILED") or status == "DEGRADED":
            return "it is {}".format(status)
        remaining = deadline - time.monotonic()
        if remaining < (
            FALLBACK_NODEGROUP_POLL_SECONDS + FALLBACK_EKS_REQUEST_MAX_SECONDS
        ):
            return "it was still {} when time ran out".format(status)
        time.sleep(FALLBACK_NODEGROUP_POLL_SECONDS)


def get_on_demand_fallback_nodegroup_name(nodegroup_name):
    """
    Return the name of the On-Demand fallback nodegroup for a nodegroup.

    Arguments:
        nodegroup_name {str} -- name of the challenge's main nodegroup
    Returns:
        {str} -- the main name, shortened if needed, plus the suffix. It is
            never the main name itself.
    """
    suffix = ON_DEMAND_FALLBACK_NODEGROUP_SUFFIX
    keep = EKS_NODEGROUP_NAME_MAX_LENGTH - len(suffix)
    fallback_name = nodegroup_name[:keep] + suffix
    if fallback_name == nodegroup_name:
        # A main name of the full length that already ends in the suffix:
        # change the character before the suffix instead.
        other = "1" if nodegroup_name[keep - 1] == "0" else "0"
        fallback_name = nodegroup_name[: keep - 1] + other + suffix
    return fallback_name


def is_on_demand_fallback_enabled(challenge_obj):
    """
    Return True if a challenge should have an On-Demand fallback nodegroup.

    That is a challenge on Spot. The fallback nodegroup starts with no
    nodes, and only the node autoscale Lambda adds them, so without the
    Lambda a submission moved there would never run: the fallback is then
    off and Spot works as before.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
    Returns:
        {bool}
    """
    return challenge_obj.worker_capacity_type == "SPOT" and bool(
        _resolve_eks_node_autoscale_lambda_function_name()
    )


def get_on_demand_fallback_nodegroup(challenge_obj, lock=False):
    """
    Return the name of the On-Demand fallback nodegroup a challenge's
    submissions can move to, or None.

    A challenge has one only while it should (see
    is_on_demand_fallback_enabled) and EvalAI has created it and marked it
    ready. Until then, as when creating it failed, or for a challenge that
    was on Spot before the fallback existed, its submissions stay on Spot.
    It stops being ready as soon as it is to be replaced or deleted, even if
    that then fails. The autoscale Lambda scales every recorded fallback, so
    the worker moves submissions only to a nodegroup the Lambda scales.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
        lock {bool} -- lock the challenge's cluster row, in the transaction
            that records a move: a sync stops moves by updating that row,
            so it waits for the move to commit, and a move after it sees
            that the fallback is not ready
    Returns:
        {str or None}
    """
    if not is_on_demand_fallback_enabled(challenge_obj):
        return None
    name, ready = get_fallback_nodegroup_state(challenge_obj.pk, lock=lock)
    return name if ready else None


def get_fallback_nodegroup_state(challenge_pk, lock=False):
    """
    Return a challenge's recorded On-Demand fallback nodegroup and whether
    it is ready, from one read of its cluster row.

    Arguments:
        challenge_pk {int} -- challenge primary key
        lock {bool} -- see get_on_demand_fallback_nodegroup
    Returns:
        {tuple} -- (name or None, ready)
    """
    from .models import ChallengeEvaluationCluster

    rows = ChallengeEvaluationCluster.objects.filter(challenge_id=challenge_pk)
    if lock:
        rows = rows.select_for_update()
    return (
        rows.values_list(
            "fallback_nodegroup_name", "fallback_nodegroup_ready"
        ).first()
    ) or (None, False)


def get_recorded_fallback_nodegroup_name(challenge_pk):
    """
    Return the On-Demand fallback nodegroup recorded for a challenge, or None.

    It is recorded once created and until EKS takes its deletion, whether
    or not the challenge is still on Spot or the fallback is ready, so that
    the autoscale Lambda can still scale it down.
    """
    from .models import ChallengeEvaluationCluster

    return (
        ChallengeEvaluationCluster.objects.filter(challenge_id=challenge_pk)
        .values_list("fallback_nodegroup_name", flat=True)
        .first()
    )


def _record_fallback_nodegroup(challenge_pk, only_for_sync=None, **fields):
    """Record fallback fields, such as fallback_nodegroup_name or
    fallback_nodegroup_ready, for a challenge's On-Demand fallback nodegroup.

    Arguments:
        only_for_sync {uuid.UUID} -- record only if this sync still holds
            the challenge's fallback (see _claim_fallback_sync)
    Returns:
        {bool} -- False if the database could not be updated, the challenge
            has no evaluation cluster to record it on, or the sync no longer
            holds its fallback
    """
    from .models import ChallengeEvaluationCluster

    rows = ChallengeEvaluationCluster.objects.filter(challenge_id=challenge_pk)
    if only_for_sync is not None:
        rows = rows.filter(fallback_sync_id=only_for_sync)
    try:
        updated = rows.update(**fields)
    except DatabaseError as e:
        logger.exception(e)
        return False
    if updated == 0:
        logger.error(
            "Challenge %s has no evaluation cluster to record %s on%s.",
            challenge_pk,
            fields,
            ", or the sync no longer holds its fallback"
            if only_for_sync
            else "",
        )
        return False
    return True


def get_worker_instance_types(challenge_obj):
    """
    Return the instance types for a challenge's EKS nodegroup.

    worker_instance_type comes first, then worker_extra_instance_types in
    order, without blanks or duplicates.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
    Returns:
        {list} -- instance type names
    """
    candidates = [challenge_obj.worker_instance_type]
    extra = challenge_obj.worker_extra_instance_types
    if isinstance(extra, str):
        candidates.extend(extra.split(","))
    instance_types = []
    for instance_type in candidates:
        if isinstance(instance_type, str):
            instance_type = instance_type.strip()
        if instance_type and instance_type not in instance_types:
            instance_types.append(instance_type)
    return instance_types


def get_initial_nodegroup_scaling_config(challenge_obj):
    """
    Return the scalingConfig for a challenge's new EKS nodegroup.

    With the node autoscale Lambda configured, the nodegroup starts with no
    nodes. The Lambda adds a node as soon as a submission arrives and removes
    it once no submission needs it, so starting at the challenge's minimum and
    desired sizes only kept a GPU node running, idle, until the first
    submission. Without the Lambda nothing would ever add a node, so the
    challenge's own sizes are used.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
    Returns:
        {dict} -- minSize, maxSize and desiredSize
    """
    max_size = challenge_obj.max_worker_instance
    if _resolve_eks_node_autoscale_lambda_function_name():
        return {"minSize": 0, "maxSize": max_size, "desiredSize": 0}
    return {
        "minSize": challenge_obj.min_worker_instance,
        "maxSize": max_size,
        "desiredSize": challenge_obj.desired_worker_instance,
    }


# Cilium's operator removes this taint from a node once the Cilium agent on
# it is ready. See settings.EKS_NODEGROUP_CILIUM_NOT_READY_TAINT.
CILIUM_NOT_READY_TAINT = {
    "key": "node.cilium.io/agent-not-ready",
    "value": "true",
    "effect": "NO_EXECUTE",
}


def _client_accepts_parameter(client, operation_name, parameter):
    """
    Return whether the installed botocore knows an API parameter.

    botocore rejects parameters missing from its service model before sending
    the request, so a feature newer than the pinned botocore must be left out
    rather than fail the whole call.
    """
    try:
        input_shape = client.meta.service_model.operation_model(
            operation_name
        ).input_shape
    except (BotoCoreError, OperationNotFoundError, AttributeError):
        return False
    members = getattr(input_shape, "members", None)
    return isinstance(members, dict) and parameter in members


def create_nodegroup_for_challenge(
    client,
    challenge_obj,
    cluster_name,
    nodegroup_name,
    instance_types=None,
    on_demand_fallback=False,
    wait=True,
    deadline=None,
):
    """
    Issue the create_nodegroup call for a challenge and record the name.

    Shared by initial cluster setup and by recreation after an immutable
    nodegroup field changes, so both paths always send the same argument set.

    Arguments:
        client -- boto3 EKS client authenticated for the challenge
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
        cluster_name {str} -- name of eks cluster
        nodegroup_name {str} -- name of the nodegroup to create
        instance_types {list} -- the instance types to use, if not all of the
            challenge's (see get_usable_worker_instance_types)
        on_demand_fallback {bool} -- create the challenge's On-Demand
            fallback nodegroup instead: On-Demand capacity, and no nodes
            until the autoscale Lambda adds them. Its name is recorded by
            sync_on_demand_fallback_nodegroup, not here
        wait {bool} -- wait for it to become ACTIVE before returning
        deadline {float} -- a time.monotonic() by which the create request
            must end, if any (see get_fallback_sync_deadline)
    Returns:
        {dict or None} -- the create_nodegroup response, or None when the
            nodegroup was not created. A nodegroup that was created but did
            not reach ACTIVE within the waiter's budget still returns the
            response, because it exists and must not be treated as absent.
    """
    from .models import ChallengeEvaluationCluster

    cluster_meta = get_code_upload_setup_meta_for_challenge(challenge_obj.pk)
    create_kwargs = {
        "clusterName": cluster_name,
        "nodegroupName": nodegroup_name,
        "scalingConfig": get_initial_nodegroup_scaling_config(challenge_obj),
        "diskSize": challenge_obj.worker_disk_size,
        "subnets": [cluster_meta["SUBNET_1"], cluster_meta["SUBNET_2"]],
        "instanceTypes": instance_types
        or get_worker_instance_types(challenge_obj),
        "amiType": challenge_obj.worker_ami_type,
        "nodeRole": cluster_meta["EKS_NODEGROUP_ROLE_ARN"],
        "capacityType": challenge_obj.worker_capacity_type or "ON_DEMAND",
    }
    if on_demand_fallback:
        create_kwargs["capacityType"] = "ON_DEMAND"
        create_kwargs["scalingConfig"] = {
            "minSize": 0,
            "maxSize": max(1, challenge_obj.max_worker_instance or 1),
            "desiredSize": 0,
        }
    if settings.EKS_NODEGROUP_CILIUM_NOT_READY_TAINT:
        create_kwargs["taints"] = [CILIUM_NOT_READY_TAINT]
    if settings.EKS_NODEGROUP_NODE_REPAIR:
        if _client_accepts_parameter(
            client, "CreateNodegroup", "nodeRepairConfig"
        ):
            create_kwargs["nodeRepairConfig"] = {"enabled": True}
        else:
            logger.warning(
                "botocore %s does not support nodeRepairConfig, so nodegroup "
                "%s for challenge %s is created without node auto repair. "
                "Upgrade boto3 and botocore to turn it on.",
                botocore.__version__,
                nodegroup_name,
                challenge_obj.pk,
            )
    if deadline is not None and not _has_time_for_request(deadline):
        logger.error(
            "No time was left to create nodegroup %s for challenge %s.",
            nodegroup_name,
            challenge_obj.pk,
        )
        return None
    try:
        response = client.create_nodegroup(**create_kwargs)
        logger.info("Nodegroup create: {}".format(response))
    except ClientError as e:
        logger.exception(e)
        return None

    # Record the name so autoscaling targets this nodegroup explicitly.
    if not on_demand_fallback:
        try:
            ChallengeEvaluationCluster.objects.filter(
                challenge_id=challenge_obj.pk
            ).update(nodegroup_name=nodegroup_name)
        except DatabaseError as e:
            logger.exception(e)

    if not wait:
        return response

    try:
        waiter = client.get_waiter("nodegroup_active")
        waiter.wait(clusterName=cluster_name, nodegroupName=nodegroup_name)
    except (ClientError, BotoCoreError) as e:
        # WaiterError is a BotoCoreError. Letting it escape would skip the
        # caller's error handling entirely; returning None would be worse
        # still, since the nodegroup does exist and the caller would report it
        # as missing and may delete it on the next attempt.
        logger.exception(e)
        logger.warning(
            "Nodegroup %s for challenge %s was created but has not reached "
            "ACTIVE yet. Treating it as created.",
            nodegroup_name,
            challenge_obj.pk,
        )

    return response


def _delete_fallback_nodegroup(client, cluster_name, fallback_name, deadline):
    """
    Delete an On-Demand fallback nodegroup and wait until it is gone.

    Returns:
        {tuple} -- whether it is known to be gone, and what went wrong, or
            None once it is gone. A deletion that EKS took but that has not
            finished, or that failed (DELETE_FAILED), is not gone.
    """
    if not _has_time_for_request(deadline):
        return False, "No time was left to delete nodegroup {}.".format(
            fallback_name
        )
    try:
        client.delete_nodegroup(
            clusterName=cluster_name, nodegroupName=fallback_name
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            return True, None
        logger.exception(e)
        return False, "Could not delete nodegroup {}: {}".format(
            fallback_name, e
        )
    except BotoCoreError as e:
        logger.exception(e)
        return False, "Could not delete nodegroup {}: {}".format(
            fallback_name, e
        )
    error = _wait_for_nodegroup(
        client, cluster_name, fallback_name, None, deadline
    )
    if error:
        return False, (
            "Nodegroup {} was not deleted in time, or its deletion "
            "failed: {}".format(fallback_name, error)
        )
    return True, None


def _claim_fallback_sync(challenge_pk, sync_id):
    """
    Make sync_id the one fallback sync running for a challenge, and stop
    moves to its fallback.

    The claim lasts until the sync releases it, or for the task's soft time
    limit, by which a sync that was stopped has certainly ended.

    Returns:
        {bool} -- False if the challenge has no evaluation cluster, or the
            database could not be updated
    Raises:
        FallbackSyncBusy: when another sync holds the claim
    """
    from django.utils import timezone

    from .models import ChallengeEvaluationCluster

    now = timezone.now()
    rows = ChallengeEvaluationCluster.objects.filter(challenge_id=challenge_pk)
    try:
        claimed = rows.filter(
            Q(fallback_sync_expires_at__isnull=True)
            | Q(fallback_sync_expires_at__lte=now)
        ).update(
            fallback_sync_id=sync_id,
            fallback_sync_expires_at=now
            + timedelta(seconds=_get_fallback_sync_soft_time_limit()),
            fallback_nodegroup_ready=False,
        )
        if claimed:
            return True
        exists = rows.exists()
    except DatabaseError as e:
        logger.exception(e)
        return False
    if exists:
        raise FallbackSyncBusy(
            "Another sync of challenge {}'s fallback is running.".format(
                challenge_pk
            )
        )
    logger.error("Challenge %s has no evaluation cluster.", challenge_pk)
    return False


def _release_fallback_sync(challenge_pk, sync_id):
    """End sync_id's claim on a challenge's fallback, if it still holds it."""
    from .models import ChallengeEvaluationCluster

    try:
        ChallengeEvaluationCluster.objects.filter(
            challenge_id=challenge_pk, fallback_sync_id=sync_id
        ).update(fallback_sync_expires_at=None)
    except DatabaseError as e:
        logger.exception(e)


def sync_on_demand_fallback_nodegroup(
    client,
    challenge_obj,
    cluster_name,
    nodegroup_name,
    instance_types=None,
    configured_instance_types=None,
    ec2_client=None,
    deadline=None,
):
    """
    Give a challenge an On-Demand fallback nodegroup if, and only if, it
    needs one.

    Called after the main nodegroup is created or recreated. An existing
    fallback nodegroup is deleted first: it was built from the challenge's
    old instance types, AMI and disk size, which cannot be changed in place.
    A new one is created when the challenge runs on Spot (see
    is_on_demand_fallback_enabled). Deleting it terminates any submission
    running on it, as recreating the main nodegroup does.

    The fallback's name is recorded on the challenge's cluster once created,
    and cleared once EKS takes its deletion, which also terminates its
    nodes. The autoscale Lambda scales it while it is recorded, so one that
    could not be deleted is still scaled down. Submissions move to it only
    while it is also ready (see get_on_demand_fallback_nodegroup): from its
    creation, once EKS reports it ACTIVE, until the next sync starts, so
    that none moves to a fallback that is being deleted, or may be, and a
    fallback that could not be created leaves them on Spot.

    Its calls to EKS, waits included, end by one deadline within its task's
    soft time limit (see get_fallback_sync_deadline), given a client built
    with FALLBACK_EKS_CLIENT_CONFIG. The new fallback is recorded as soon
    as EKS takes its creation, before waiting for it. Run it with
    sync_on_demand_fallback_nodegroup_task, so that it does not hold up the
    main nodegroup's setup or recreation.

    Arguments:
        client -- boto3 EKS client authenticated for the challenge
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
        cluster_name {str} -- name of eks cluster
        nodegroup_name {str} -- name of the challenge's main nodegroup
        instance_types {list} -- the instance types to use, if not all of the
            challenge's (see _choose_fallback_instance_types)
        configured_instance_types {list} -- the challenge's instance types
            that instance_types was chosen from
        ec2_client -- boto3 EC2 client authenticated for the challenge, to
            choose instance_types again from the challenge's current types
        deadline {float} -- the time.monotonic() by which its calls end;
            by default, its task's soft time limit from now
    Returns:
        {str or None} -- what went wrong, or None on success
    Raises:
        FallbackSyncBusy: when another sync of the challenge's fallback is
            running, so that this one is to be tried again later
    """
    if deadline is None:
        deadline = get_fallback_sync_deadline()
    challenge_pk = challenge_obj.pk
    # One sync of a challenge's fallback at a time: one that started
    # earlier would otherwise delete, or mark ready, the fallback that this
    # one replaces.
    sync_id = uuid.uuid4()
    if not _claim_fallback_sync(challenge_pk, sync_id):
        return "Could not stop moves to the fallback of challenge {}.".format(
            challenge_pk
        )
    try:
        # Read the challenge, and choose the instance types, only now: the
        # sync that held the claim before may have followed a change made
        # after this one was queued, or after it last read the challenge.
        challenge_obj = _read_challenge_for_fallback_sync(challenge_pk)
        if challenge_obj is None:
            return "Could not read challenge {}.".format(challenge_pk)
        instance_types = _choose_fallback_instance_types(
            challenge_obj,
            instance_types,
            configured_instance_types,
            ec2_client,
            deadline,
        )
        return _replace_fallback_nodegroup(
            client,
            challenge_obj,
            cluster_name,
            nodegroup_name,
            instance_types,
            sync_id,
            deadline,
        )
    finally:
        _release_fallback_sync(challenge_pk, sync_id)


def _read_challenge_for_fallback_sync(challenge_pk):
    """Return the challenge as it is now, or None if it cannot be read."""
    from .models import Challenge

    try:
        return Challenge.objects.get(pk=challenge_pk)
    except (Challenge.DoesNotExist, DatabaseError) as e:
        logger.exception(e)
        return None


def _choose_fallback_instance_types(
    challenge_obj,
    instance_types,
    configured_instance_types,
    ec2_client,
    deadline,
):
    """
    Return the instance types a fallback sync uses, or None for all of the
    challenge's.

    The challenge's setup chooses the usable ones among its types, and
    queues the sync with them. Those stay while the challenge's types are
    the ones they were chosen from. If the host has changed them since, or
    the sync was queued without saying what they were chosen from, they are
    chosen again from the current ones, as the setup does, so that a sync
    queued before a change cannot bring back the old hardware.
    """
    if instance_types is None:
        return None
    if configured_instance_types is not None and get_worker_instance_types(
        challenge_obj
    ) == list(configured_instance_types):
        return instance_types
    logger.info(
        "Choosing the On-Demand fallback's instance types of challenge %s "
        "again from its current ones: they may have changed since its sync "
        "was queued.",
        challenge_obj.pk,
    )
    return get_usable_worker_instance_types(
        challenge_obj, ec2_client, deadline=deadline
    )


def _replace_fallback_nodegroup(
    client,
    challenge_obj,
    cluster_name,
    nodegroup_name,
    instance_types,
    sync_id,
    deadline,
):
    """
    The body of sync_on_demand_fallback_nodegroup, run while sync_id holds
    the challenge's fallback. Every write is conditional on that claim.

    Returns:
        {str or None} -- what went wrong, or None on success
    """
    fallback_name = get_on_demand_fallback_nodegroup_name(nodegroup_name)
    try:
        recorded = get_recorded_fallback_nodegroup_name(challenge_obj.pk)
    except DatabaseError as e:
        logger.exception(e)
        return (
            "Could not read the fallback nodegroup of challenge {}: {}".format(
                challenge_obj.pk, e
            )
        )
    if not _has_time_for_request(deadline):
        return "No time was left to list the nodegroups of cluster {}.".format(
            cluster_name
        )
    try:
        existing = client.list_nodegroups(clusterName=cluster_name).get(
            "nodegroups", []
        )
    except (ClientError, BotoCoreError) as e:
        logger.exception(e)
        return "Could not list nodegroups: {}".format(e)

    # The recorded fallback was named after the main nodegroup it was made
    # with, which may since have been replaced under another name. The name
    # for this main nodegroup is deleted too, in case one was made but not
    # recorded.
    for name in dict.fromkeys((recorded, fallback_name)):
        # Never the main nodegroup, even if a fallback was recorded under
        # its name.
        if not name or name not in existing or name == nodegroup_name:
            continue
        gone, error = _delete_fallback_nodegroup(
            client, cluster_name, name, deadline
        )
        if gone and name == recorded:
            if not _record_fallback_nodegroup(
                challenge_obj.pk,
                only_for_sync=sync_id,
                fallback_nodegroup_name=None,
            ):
                return (
                    "Deleting nodegroup {}, but could not record it.".format(
                        name
                    )
                )
            recorded = None
        if error:
            return error
        logger.info(
            "Deleted On-Demand fallback nodegroup %s of challenge %s.",
            name,
            challenge_obj.pk,
        )
    if recorded and not _record_fallback_nodegroup(
        challenge_obj.pk, only_for_sync=sync_id, fallback_nodegroup_name=None
    ):
        # Recorded, but no longer on the cluster, or the main nodegroup.
        return "Could not record that nodegroup {} is gone.".format(recorded)

    if not is_on_demand_fallback_enabled(challenge_obj):
        return None

    if not _has_time_for_request(deadline):
        return "No time was left to create nodegroup {}.".format(fallback_name)
    try:
        response = create_nodegroup_for_challenge(
            client,
            challenge_obj,
            cluster_name,
            fallback_name,
            instance_types=instance_types,
            on_demand_fallback=True,
            wait=False,
            deadline=deadline,
        )
    except BotoCoreError as e:
        # The request did not reach EKS, or its answer was lost. If EKS did
        # create the nodegroup, recreating deletes it before trying again.
        logger.exception(e)
        return "Could not create nodegroup {}: {}".format(fallback_name, e)
    if response is None:
        return "Could not create nodegroup {}.".format(fallback_name)
    # It exists, so the autoscale Lambda scales it from now on, but no
    # submission moves to it until EKS reports it ACTIVE: one that failed
    # to be created (CREATE_FAILED) could never run them.
    if not _record_fallback_nodegroup(
        challenge_obj.pk,
        only_for_sync=sync_id,
        fallback_nodegroup_name=fallback_name,
    ):
        return "Created nodegroup {}, but could not record it.".format(
            fallback_name
        )
    wait_error = _wait_for_nodegroup(
        client, cluster_name, fallback_name, "ACTIVE", deadline
    )
    if wait_error:
        return "Nodegroup {} is not ACTIVE: {}.".format(
            fallback_name, wait_error
        )
    if not _record_fallback_nodegroup(
        challenge_obj.pk, only_for_sync=sync_id, fallback_nodegroup_ready=True
    ):
        return "Could not record that nodegroup {} is ready.".format(
            fallback_name
        )
    logger.info(
        "Created On-Demand fallback nodegroup %s for challenge %s.",
        fallback_name,
        challenge_obj.pk,
    )
    return None


@app.task(bind=True, max_retries=FALLBACK_SYNC_MAX_RETRIES)
def sync_on_demand_fallback_nodegroup_task(
    self,
    challenge_pk,
    nodegroup_name,
    instance_types=None,
    configured_instance_types=None,
):
    """
    Run sync_on_demand_fallback_nodegroup for a challenge in its own task.

    The main nodegroup's setup and recreation queue it once the main
    nodegroup is there, so that neither waits for the fallback, and each has
    its own task time limit. While another sync of the challenge's fallback
    runs, it tries again every FALLBACK_SYNC_RETRY_SECONDS.

    Arguments:
        challenge_pk {int} -- challenge primary key
        nodegroup_name {str} -- name of the challenge's main nodegroup
        instance_types {list} -- the instance types to use, if not all of the
            challenge's
        configured_instance_types {list} -- the challenge's instance types
            (see get_worker_instance_types) that instance_types was chosen
            from
    Returns:
        {dict} -- {"message": ...} on success, {"error": ...} otherwise
    """
    from .utils import get_aws_credentials_for_challenge

    # One deadline for everything the task does, from its start.
    deadline = get_fallback_sync_deadline()
    challenge, cluster = _get_challenge_cluster(challenge_pk)
    if challenge is None:
        return {
            "error": "Challenge {} has no evaluation cluster.".format(
                challenge_pk
            )
        }
    credentials = get_aws_credentials_for_challenge(challenge_pk)
    client = get_boto3_client(
        "eks", credentials, config=FALLBACK_EKS_CLIENT_CONFIG
    )
    if client is None:
        message = "Could not build an EKS client for challenge {}.".format(
            challenge_pk
        )
        logger.error(message)
        return {"error": message}
    # For choosing instance_types again, if the challenge's have changed
    # (see _choose_fallback_instance_types), with the EKS client's bounds.
    ec2_client = (
        get_boto3_client("ec2", credentials, config=FALLBACK_EKS_CLIENT_CONFIG)
        if instance_types is not None
        else None
    )
    try:
        error = sync_on_demand_fallback_nodegroup(
            client,
            challenge,
            cluster.name,
            nodegroup_name,
            instance_types=instance_types,
            configured_instance_types=configured_instance_types,
            ec2_client=ec2_client,
            deadline=deadline,
        )
    except FallbackSyncBusy as e:
        logger.info("%s Trying again later.", e)
        try:
            raise self.retry(countdown=FALLBACK_SYNC_RETRY_SECONDS)
        except MaxRetriesExceededError:
            # Out of retries: the sync holding the claim never ended, so
            # this one ends here and reports that.
            error = "{} It did not end in time.".format(e)
    if error:
        message = (
            "Challenge {} has no ready On-Demand fallback nodegroup: {} Its "
            "Spot submissions cannot move to On-Demand until the 'Recreate "
            "EKS nodegroup' admin action succeeds.".format(challenge_pk, error)
        )
        logger.error(message)
        return {"error": message}
    message = (
        "Synced the On-Demand fallback nodegroup of challenge {}.".format(
            challenge_pk
        )
    )
    logger.info(message)
    return {"message": message}


def start_on_demand_fallback_sync(
    challenge_pk,
    nodegroup_name,
    instance_types=None,
    configured_instance_types=None,
):
    """
    Queue sync_on_demand_fallback_nodegroup_task.

    Returns:
        {str or None} -- what went wrong, or None once it is queued
    """
    try:
        sync_on_demand_fallback_nodegroup_task.delay(
            challenge_pk,
            nodegroup_name,
            instance_types,
            configured_instance_types,
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
        # Whatever the broker raises: the main nodegroup is in place, and
        # only the fallback is missing.
        logger.exception(e)
        return "Could not queue the On-Demand fallback sync: {}".format(e)
    return None


@app.task
def create_eks_nodegroup(challenge, cluster_name):
    """
    Creates a nodegroup when a EKS cluster is created by the EvalAI admin
    Arguments:
        instance {<class 'django.db.models.query.QuerySet'>} -- instance of the model calling the post hook
        cluster_name {str} -- name of eks cluster
    """
    from .models import Challenge
    from .utils import get_aws_credentials_for_challenge

    for obj in serializers.deserialize("json", challenge):
        challenge_obj = obj.object

    # The serialized challenge is a snapshot taken when approved_by_admin
    # flipped, and cluster setup takes many minutes. Re-read the worker
    # configuration so an edit made in that window is not silently dropped:
    # the post_save hook cannot recreate a nodegroup that does not exist yet,
    # so this is the only place that edit can still be applied.
    try:
        challenge_obj = Challenge.objects.get(pk=challenge_obj.pk)
    except (Challenge.DoesNotExist, DatabaseError) as e:
        logger.exception(e)

    nodegroup_name = get_nodegroup_name_for_challenge(challenge_obj)
    challenge_aws_keys = get_aws_credentials_for_challenge(challenge_obj.pk)
    client = get_boto3_client("eks", challenge_aws_keys)
    configured_instance_types = get_worker_instance_types(challenge_obj)
    instance_types = configured_instance_types
    if len(instance_types) > 1:
        instance_types = get_usable_worker_instance_types(
            challenge_obj, get_boto3_client("ec2", challenge_aws_keys)
        )
    response = create_nodegroup_for_challenge(
        client,
        challenge_obj,
        cluster_name,
        nodegroup_name,
        instance_types=instance_types,
    )
    if response is None:
        return

    # The main nodegroup works, so setup carries on whatever happens to
    # the fallback: Spot submissions still run, and none moves to On-Demand
    # until the fallback is ready.
    fallback_error = start_on_demand_fallback_sync(
        challenge_obj.pk,
        nodegroup_name,
        instance_types=instance_types,
        configured_instance_types=configured_instance_types,
    )
    if fallback_error:
        logger.error(
            "Challenge %s has no On-Demand fallback nodegroup: %s Use the "
            "'Recreate EKS nodegroup' admin action to retry.",
            challenge_obj.pk,
            fallback_error,
        )

    construct_and_send_eks_cluster_creation_mail(challenge_obj)
    request_code_upload_start(challenge_obj.pk)


def request_code_upload_start(challenge_id):
    """Persist only the last provisioning step before attempting ECS."""
    from .models import PendingWorkerStart

    PendingWorkerStart.objects.get_or_create(challenge_id=challenge_id)
    _start_code_upload_service(challenge_id)


def retry_code_upload_starts(revision, *, timeout=None):
    """Try each start once during deploy, or a small batch on a timer."""
    from django.utils import timezone

    from .models import PendingWorkerStart, WorkerDeployment

    deployment = WorkerDeployment.latest()
    # Outstanding holds can keep a deployment open. Each start still
    # checks the current receipt and hold under its own worker lock.
    if not deployment or deployment.commit_id != revision:
        return set()
    ids = (
        PendingWorkerStart.objects.filter(
            challenge__is_disabled=False,
            challenge__end_date__gt=timezone.now(),
        )
        .order_by("last_attempt", "pk")
        .values_list("challenge_id", flat=True)
    )
    deadline = None if timeout is None else time.monotonic() + timeout
    if deadline is None:
        ids = ids[:10]
    attempted = set()
    for challenge_id in ids:
        if deadline is not None and time.monotonic() >= deadline:
            break
        attempted.add(challenge_id)
        _start_code_upload_service(challenge_id)
    return attempted


def _start_code_upload_service(challenge_id):
    from django.utils import timezone

    from .models import Challenge, PendingWorkerRollout, PendingWorkerStart

    # Rotate busy workers to the back of the batch as well.
    PendingWorkerStart.objects.filter(challenge_id=challenge_id).update(
        last_attempt=timezone.now()
    )
    with worker_change(challenge_id) as acquired:
        if not acquired:
            return
        pending = (
            PendingWorkerStart.objects.select_related("challenge")
            .filter(challenge_id=challenge_id)
            .first()
        )
        if not pending:
            return
        challenge = pending.challenge
        if (
            not challenge.is_docker_based
            or challenge.uses_ec2_worker
            or challenge.remote_evaluation
            or not challenge.approved_by_admin
        ):
            pending.delete()
            return
        if (
            challenge.is_disabled
            or not challenge.end_date
            or challenge.end_date <= timezone.now()
            or PendingWorkerRollout.requires_verification(challenge_id)
        ):
            return
        creating = challenge.workers is None
        if not creating and not pending.create_fingerprint:
            # Duplicate provisioning of a service this request never created.
            pending.delete()
            return
        try:
            if creating:
                client = get_boto3_client("ecs", aws_keys)
                if client is None:
                    return
                response = create_service_by_challenge_pk(
                    client,
                    challenge,
                    pending.request_id.hex,
                    pending_start=pending,
                )
                if (
                    response["ResponseMetadata"]["HTTPStatusCode"]
                    != HTTPStatus.OK
                ):
                    return
                # Adoption already recorded the service's actual count.
                # Persist a fresh creation before trying either setup call.
                if Challenge.objects.filter(
                    pk=challenge_id, workers__isnull=True
                ).update(workers=1):
                    clear_observed_worker_error(challenge)

            current = Challenge.objects.filter(
                pk=challenge_id,
                workers__isnull=False,
                is_disabled=False,
                approved_by_admin=True,
                end_date__gt=timezone.now(),
            ).first()
            if current is None or PendingWorkerRollout.requires_verification(
                challenge_id
            ):
                return
            if setup_auto_scaling_for_service(current) is False:
                return
            schedule = (
                schedule_challenge_cleanup
                if creating
                else update_challenge_cleanup_schedule
            )
            if schedule(current) is False:
                return
        except (BotoCoreError, ClientError):
            logger.warning(
                "Worker start deferred for challenge %s.", challenge_id
            )
            return
        # A disable or expiry during the call must keep the request for
        # reactivation. Never clear a newer request after a retry.
        PendingWorkerStart.objects.filter(
            pk=challenge_id,
            request_id=pending.request_id,
            challenge__is_disabled=False,
            challenge__end_date__gt=timezone.now(),
            challenge__workers__isnull=False,
        ).delete()


def _prepare_code_upload_create(client, challenge, definition, pending):
    """Bind retries to the final ECS request, after definition registration."""
    from django.utils import timezone

    from .models import Challenge, PendingWorkerRollout

    eligible = Challenge.objects.filter(
        pk=challenge.pk,
        queue=challenge.queue,
        task_def_arn=challenge.task_def_arn,
        workers__isnull=True,
        is_disabled=False,
        approved_by_admin=True,
        is_docker_based=True,
        remote_evaluation=False,
        uses_ec2_worker=False,
        use_fargate_spot=challenge.use_fargate_spot,
    )
    # The initial value is the request ID. Derive the final clientToken
    # only once the actual task definition and network settings are known.
    identity = uuid.uuid5(
        pending.request_id, json.dumps(definition, sort_keys=True)
    ).hex
    name = definition["serviceName"]
    if pending.create_fingerprint and pending.create_fingerprint != identity:
        # A previous response may have been lost before another deployment
        # replaced the definition. Do not create over an existing service.
        result = client.describe_services(
            cluster=definition["cluster"],
            services=[pending.service_name],
            include=["TAGS"],
        )
        services = result.get("services", [])
        failures = result.get("failures", [])
        if services:
            if failures or len(services) != 1 or pending.service_name != name:
                return _worker_change_conflict()
            service = services[0]
            tags = {
                item["key"]: item["value"] for item in service.get("tags", [])
            }
            if (
                service.get("status") != "ACTIVE"
                or service.get("taskDefinition") != challenge.task_def_arn
                or tags.get("managed_by") != "evalai"
                or tags.get("challenge_pk") != str(challenge.pk)
                or not eligible.filter(end_date__gt=timezone.now()).exists()
            ):
                return _worker_change_conflict()
            if not eligible.filter(end_date__gt=timezone.now()).update(
                workers=service["desiredCount"]
            ):
                return _worker_change_conflict()
            challenge.workers = service["desiredCount"]
            clear_observed_worker_error(challenge)
            return {"ResponseMetadata": {"HTTPStatusCode": HTTPStatus.OK}}
        if len(failures) != 1 or failures[0].get("reason") != "MISSING":
            return _worker_change_conflict()
    if pending.create_fingerprint != identity:
        pending.create_fingerprint = identity
        pending.service_name = name
        pending.save(update_fields=["create_fingerprint", "service_name"])
    definition["clientToken"] = identity
    if (
        PendingWorkerRollout.requires_verification(challenge.pk)
        or not eligible.filter(end_date__gt=timezone.now()).exists()
    ):
        return _worker_change_conflict()
    return None


def validate_eks_nodegroup_config(challenge_obj, eks_client, cluster_name):
    """
    Check a challenge's nodegroup configuration before it is applied to AWS.

    Recreating a nodegroup deletes the existing one first, so an invalid
    configuration would leave the challenge with no capacity at all. Every
    problem that can be detected up front is detected here instead.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
        eks_client -- boto3 EKS client authenticated for the challenge
        cluster_name {str} -- name of eks cluster
    Returns:
        {list} -- human readable problems, empty when the config is usable
    """
    from .utils import get_aws_credentials_for_challenge

    errors = []

    if not challenge_obj.worker_instance_type:
        errors.append("worker_instance_type is empty.")
    else:
        instance_types = get_worker_instance_types(challenge_obj)
        credentials = get_aws_credentials_for_challenge(challenge_obj.pk)
        ec2_client = get_boto3_client("ec2", credentials)
        for instance_type in instance_types:
            error = _instance_type_offering_error(ec2_client, instance_type)
            if error:
                errors.append(error)
        if len(instance_types) > 1:
            errors.extend(
                _validate_extra_instance_types(
                    challenge_obj, ec2_client, instance_types[1:]
                )
            )
        errors.extend(
            _worker_quota_errors(
                challenge_obj,
                ec2_client,
                get_boto3_client("service-quotas", credentials),
            )
        )

    if challenge_obj.worker_capacity_type not in ("ON_DEMAND", "SPOT"):
        errors.append(
            "worker_capacity_type must be ON_DEMAND or SPOT, not {}.".format(
                challenge_obj.worker_capacity_type
            )
        )

    ami_type = challenge_obj.worker_ami_type
    if ami_type not in settings.EKS_SUPPORTED_AMI_TYPES:
        errors.append("Unknown worker_ami_type {}.".format(ami_type))
    else:
        if (
            not challenge_obj.cpu_only_jobs
            and ami_type not in settings.EKS_GPU_AMI_TYPES
        ):
            errors.append(
                "AMI type {} has no GPU driver, but cpu_only_jobs is "
                "disabled.".format(ami_type)
            )
        try:
            cluster_version = eks_client.describe_cluster(name=cluster_name)[
                "cluster"
            ]["version"]
            if ami_type.startswith("AL2_") and _version_at_least(
                cluster_version, settings.EKS_AL2_REMOVED_IN_VERSION
            ):
                errors.append(
                    "AMI type {} is not available on Kubernetes {}. Use an "
                    "AL2023 or Bottlerocket AMI type.".format(
                        ami_type, cluster_version
                    )
                )
        except (ClientError, BotoCoreError, KeyError) as e:
            logger.exception(e)
            errors.append("Could not read cluster version: {}".format(e))

    disk_size = challenge_obj.worker_disk_size
    if not isinstance(disk_size, int) or disk_size <= 0:
        errors.append("worker_disk_size must be a positive integer.")

    errors.extend(_validate_nodegroup_scaling(challenge_obj))

    return errors


def _instance_type_offering_error(ec2_client, instance_type):
    """Return why an instance type can't be used in the region, or None."""
    try:
        offerings = ec2_client.describe_instance_type_offerings(
            LocationType="region",
            Filters=[{"Name": "instance-type", "Values": [instance_type]}],
        )
    except (ClientError, BotoCoreError) as e:
        logger.exception(e)
        return "Could not verify instance type {}: {}".format(instance_type, e)
    if not offerings.get("InstanceTypeOfferings"):
        return "Instance type {} is not offered in this region.".format(
            instance_type
        )
    return None


def get_usable_worker_instance_types(challenge_obj, ec2_client, deadline=None):
    """
    Return the challenge's instance types, leaving out unusable extra types.

    Used when a challenge's first nodegroup is created. Unlike a recreate,
    there is no existing nodegroup to protect, and refusing would leave the
    challenge without capacity or a worker. So an extra type that the region
    does not offer, that does not match the AMI type's architecture, or that
    has no NVIDIA GPU while cpu_only_jobs is off, is left out with an error
    logged, as is one that could not be checked. worker_instance_type is
    always kept, as before extra types existed.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
        ec2_client -- boto3 EC2 client authenticated for the challenge, or
            None if get_boto3_client could not create one
        deadline {float} -- for a fallback sync, the time.monotonic() by
            which its calls end: a type that there is no time left to check
            is left out, as one that could not be checked
    Returns:
        {list} -- worker_instance_type, then the usable extra types
    """
    instance_types = get_worker_instance_types(challenge_obj)
    usable = instance_types[:1]
    if len(instance_types) > 1 and ec2_client is None:
        logger.error(
            "Leaving instance types %s out of the new nodegroup of challenge "
            "%s: there is no EC2 client to check them with.",
            ", ".join(instance_types[1:]),
            challenge_obj.pk,
        )
        return usable
    for instance_type in instance_types[1:]:
        # Each type takes two EC2 requests.
        if (
            deadline is not None
            and deadline - time.monotonic()
            < 2 * FALLBACK_EKS_REQUEST_MAX_SECONDS
        ):
            logger.error(
                "Leaving instance type %s out of the new nodegroup of "
                "challenge %s: no time was left to check it.",
                instance_type,
                challenge_obj.pk,
            )
            continue
        problems = [
            error
            for error in [
                _instance_type_offering_error(ec2_client, instance_type)
            ]
            if error
        ]
        problems.extend(
            _validate_extra_instance_types(
                challenge_obj, ec2_client, [instance_type]
            )
        )
        if problems:
            logger.error(
                "Leaving instance type %s out of the new nodegroup of "
                "challenge %s: %s",
                instance_type,
                challenge_obj.pk,
                " ".join(problems),
            )
        else:
            usable.append(instance_type)
    return usable


# Service Quotas codes of the EC2 vCPU quotas. AWS counts Spot and On-Demand
# vCPUs against separate quotas, one per class of instance families, and the
# codes are the same in every account.
EC2_VCPU_QUOTA_CODES = {
    "SPOT": {
        "Standard": "L-34B43A08",
        "G": "L-3819A6DF",
        "P": "L-7212CCBC",
        "F": "L-88CF9481",
        "Inf": "L-B5D1601B",
        "X": "L-E3A00192",
        "DL": "L-85EED4F7",
        "Trn": "L-6B0D517C",
    },
    "ON_DEMAND": {
        "Standard": "L-1216C47A",
        "G": "L-DB2E81BA",
        "P": "L-417A185B",
        "F": "L-74FC7D96",
        "Inf": "L-1945791B",
        "X": "L-7295265B",
        "DL": "L-6E869C2A",
        "Trn": "L-2C3B7624",
        "HPC": "L-F7808C92",
        "HighMem": "L-43DA4232",
    },
}

# Family prefixes longer than one letter, matched before the first letter
# alone decides: dl1 is DL but d3 is Standard, inf2 is Inf but i4i is
# Standard. Mac instances run only on dedicated hosts and have no quota here.
_LONG_FAMILY_PREFIX_QUOTA_CLASSES = (
    ("dl", "DL"),
    ("inf", "Inf"),
    ("trn", "Trn"),
    ("hpc", "HPC"),
    ("vt", "G"),
    ("mac", None),
)
_FIRST_LETTER_QUOTA_CLASSES = {
    "g": "G",
    "p": "P",
    "f": "F",
    "x": "X",
    "u": "HighMem",
}
_STANDARD_FAMILY_LETTERS = "acdhimrtz"


def _instance_quota_class(instance_type):
    """
    Return the class of EC2 vCPU quota an instance type counts against.

    Arguments:
        instance_type {str} -- e.g. g4dn.xlarge
    Returns:
        {str or None} -- a key of EC2_VCPU_QUOTA_CODES' inner dicts, or None
            for a family this does not know
    """
    family = (instance_type or "").split(".", 1)[0].lower()
    prefix = re.match(r"[a-z]*", family).group(0)
    for long_prefix, quota_class in _LONG_FAMILY_PREFIX_QUOTA_CLASSES:
        if prefix.startswith(long_prefix):
            return quota_class
    first_letter = prefix[:1]
    if first_letter and first_letter in _STANDARD_FAMILY_LETTERS:
        return "Standard"
    return _FIRST_LETTER_QUOTA_CLASSES.get(first_letter)


def _read_ec2_quota(quotas_client, quota_code):
    """
    Return an EC2 quota's (name, value), or None when it cannot be read.

    A quota whose applied value Service Quotas does not hold is read from its
    default instead.
    """
    try:
        try:
            quota = quotas_client.get_service_quota(
                ServiceCode="ec2", QuotaCode=quota_code
            )["Quota"]
        except ClientError as e:
            if e.response["Error"]["Code"] != "NoSuchResourceException":
                raise
            quota = quotas_client.get_aws_default_service_quota(
                ServiceCode="ec2", QuotaCode=quota_code
            )["Quota"]
    except (ClientError, BotoCoreError, KeyError, TypeError) as e:
        logger.warning(
            "Could not read EC2 quota %s, so it was not checked: %s",
            quota_code,
            e,
        )
        return None
    value = quota.get("Value")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return quota.get("QuotaName") or quota_code, value


def _worker_quota_errors(challenge_obj, ec2_client, quotas_client):
    """
    Check that the AWS account's vCPU quota lets a node of each type start.

    A nodegroup whose instance type the account's quota does not cover is
    created without error, but none of its nodes ever start: on a Spot
    challenge whose Spot GPU quota was 0, every submission waited for a node
    until it moved to On-Demand. Only a definite shortfall is reported. A
    quota or instance type this cannot read, for instance because the
    challenge's credentials may not read quotas, is logged and passed.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
        ec2_client -- boto3 EC2 client authenticated for the challenge
        quotas_client -- boto3 Service Quotas client, the same
    Returns:
        {list} -- human readable problems, empty when none were found
    """
    capacity_type = challenge_obj.worker_capacity_type or "ON_DEMAND"
    quota_codes = EC2_VCPU_QUOTA_CODES.get(capacity_type, {})
    instance_types = get_worker_instance_types(challenge_obj)
    if not instance_types or ec2_client is None or quotas_client is None:
        return []
    try:
        described = ec2_client.describe_instance_types(
            InstanceTypes=instance_types
        )["InstanceTypes"]
        vcpus = {}
        for details in described:
            count = (details.get("VCpuInfo") or {}).get("DefaultVCpus")
            if isinstance(count, int) and not isinstance(count, bool):
                vcpus[details.get("InstanceType")] = count
    except (ClientError, BotoCoreError, KeyError, TypeError) as e:
        logger.warning(
            "Could not read the vCPUs of %s, so their quota was not "
            "checked: %s",
            ", ".join(instance_types),
            e,
        )
        return []

    capacity_label = "Spot" if capacity_type == "SPOT" else "On-Demand"
    quotas = {}
    errors = []
    for instance_type in instance_types:
        quota_code = quota_codes.get(_instance_quota_class(instance_type))
        needed = vcpus.get(instance_type)
        if not quota_code or not needed:
            continue
        if quota_code not in quotas:
            quotas[quota_code] = _read_ec2_quota(quotas_client, quota_code)
        if quotas[quota_code] is None:
            continue
        quota_name, quota_value = quotas[quota_code]
        if quota_value < needed:
            errors.append(
                "No {} {} node can start: it needs {} vCPUs, and this AWS "
                'account\'s quota "{}" ({}) in {} allows {:g}. Request an '
                "increase in Service Quotas first.".format(
                    capacity_label,
                    instance_type,
                    needed,
                    quota_name,
                    quota_code,
                    quotas_client.meta.region_name,
                    quota_value,
                )
            )
    return errors


def get_worker_quota_errors(challenge_obj):
    """
    Check a challenge's worker settings against its AWS account's quotas.

    For a form to call before the settings are saved: see
    _worker_quota_errors. The credentials, and so the account and region,
    are the ones challenge_obj carries, which may not be saved yet either.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge
            instance carrying the settings to check
    Returns:
        {list} -- human readable problems, empty when none were found
    """
    from .utils import get_aws_credentials_from_challenge

    credentials = get_aws_credentials_from_challenge(challenge_obj)
    return _worker_quota_errors(
        challenge_obj,
        get_boto3_client("ec2", credentials),
        get_boto3_client("service-quotas", credentials),
    )


def _validate_extra_instance_types(challenge_obj, ec2_client, instance_types):
    """
    Check that extra instance types can run on the nodegroup's AMI.

    CreateNodegroup rejects instance types whose architecture does not match
    the AMI type, and recreating a nodegroup deletes the old one first, so the
    mismatch must be caught here. A type without an NVIDIA GPU would also
    start nodes that GPU submissions can never be scheduled on.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
        ec2_client -- boto3 EC2 client authenticated for the challenge
        instance_types {list} -- the extra instance types to check
    Returns:
        {list} -- human readable problems, empty when the types are usable
    """
    ami_type = challenge_obj.worker_ami_type or ""
    architecture = "arm64" if "ARM_64" in ami_type else "x86_64"
    try:
        described = ec2_client.describe_instance_types(
            InstanceTypes=instance_types
        )["InstanceTypes"]
    except (ClientError, BotoCoreError, KeyError) as e:
        logger.exception(e)
        return [
            "Could not verify worker_extra_instance_types {}: {}".format(
                ", ".join(instance_types), e
            )
        ]

    errors = []
    by_name = {item.get("InstanceType"): item for item in described}
    for instance_type in instance_types:
        details = by_name.get(instance_type)
        if details is None:
            errors.append(
                "Instance type {} was not found.".format(instance_type)
            )
            continue
        architectures = details.get("ProcessorInfo", {}).get(
            "SupportedArchitectures", []
        )
        if architecture not in architectures:
            errors.append(
                "Instance type {} does not support {}, which AMI type {} "
                "needs.".format(instance_type, architecture, ami_type)
            )
        # Submissions request nvidia.com/gpu, which only an NVIDIA GPU
        # provides: an AMD one, as on g4ad, would never run them.
        gpus = (details.get("GpuInfo") or {}).get("Gpus") or []
        has_nvidia_gpu = any(
            (gpu.get("Manufacturer") or "").upper() == "NVIDIA" for gpu in gpus
        )
        if not challenge_obj.cpu_only_jobs and not has_nvidia_gpu:
            errors.append(
                "Instance type {} has no NVIDIA GPU, but cpu_only_jobs is "
                "disabled.".format(instance_type)
            )
    return errors


def _validate_nodegroup_scaling(challenge_obj):
    """
    Check the scaling bounds CreateNodegroup will be given.

    All three fields are nullable on the model and nothing stops an admin
    saving a minimum above the maximum. Left unchecked, an invalid combination
    passes validation, the live nodegroup is deleted, and only then does
    CreateNodegroup reject it, leaving the challenge with no workers at all.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
    Returns:
        {list} -- human readable problems, empty when the bounds are usable
    """
    errors = []
    bounds = {}
    for field in settings.EKS_NODEGROUP_SCALING_FIELDS:
        value = getattr(challenge_obj, field)
        # bool is an int subclass, and True would silently become 1.
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            errors.append("{} must be a non-negative integer.".format(field))
        else:
            bounds[field] = value

    if len(bounds) != len(settings.EKS_NODEGROUP_SCALING_FIELDS):
        return errors

    min_size = bounds["min_worker_instance"]
    max_size = bounds["max_worker_instance"]
    desired_size = bounds["desired_worker_instance"]

    if max_size < 1:
        errors.append("max_worker_instance must be at least 1.")
    if min_size > max_size:
        errors.append(
            "min_worker_instance ({}) cannot exceed max_worker_instance "
            "({}).".format(min_size, max_size)
        )
    if not min_size <= desired_size <= max_size:
        errors.append(
            "desired_worker_instance ({}) must be between "
            "min_worker_instance ({}) and max_worker_instance ({}).".format(
                desired_size, min_size, max_size
            )
        )

    return errors


def _version_at_least(version, minimum):
    """
    Compare two dotted Kubernetes version strings.

    Arguments:
        version {str} -- version reported by EKS, e.g. "1.36"
        minimum {str} -- version to compare against, e.g. "1.33"
    Returns:
        {bool} -- True when version >= minimum, False when unparseable
    """
    try:
        parsed = tuple(int(part) for part in str(version).split(".")[:2])
        floor = tuple(int(part) for part in str(minimum).split(".")[:2])
    except (TypeError, ValueError):
        return False
    return parsed >= floor


def _get_challenge_cluster(challenge_pk):
    """
    Resolve the challenge and its evaluation cluster for a sync task.

    Arguments:
        challenge_pk {int} -- challenge primary key
    Returns:
        {tuple} -- (challenge, cluster), or (None, None) when the challenge
            has no evaluation cluster
    """
    from .models import ChallengeEvaluationCluster

    try:
        cluster = ChallengeEvaluationCluster.objects.select_related(
            "challenge"
        ).get(challenge_id=challenge_pk)
    except ChallengeEvaluationCluster.DoesNotExist:
        logger.info(
            "Challenge %s has no evaluation cluster yet. Skipping nodegroup "
            "sync.",
            challenge_pk,
        )
        return None, None
    except DatabaseError as e:
        logger.exception(e)
        return None, None

    return cluster.challenge, cluster


def _resolve_nodegroup_name(client, challenge_pk, cluster):
    """
    Find the name of a challenge's live nodegroup.

    nodegroup_name is nullable and was only added recently, so clusters
    provisioned before then have none recorded. The name cannot be re-derived
    from the challenge, because it embeds the title as it was at creation time:
    a renamed challenge would derive a name that matches nothing, delete
    nothing, and then create a second nodegroup alongside the live one.
    Ask AWS instead.

    Arguments:
        client -- boto3 EKS client authenticated for the challenge
        challenge_pk {int} -- challenge primary key
        cluster {<class 'apps.challenges.models.ChallengeEvaluationCluster'>}
    Returns:
        {str or None} -- nodegroup name, or None when it cannot be pinned down
    """
    from .models import ChallengeEvaluationCluster

    if cluster.nodegroup_name:
        # A recorded name can still be wrong: the nodegroup may have been
        # replaced by hand under a different name. Trusting it blindly would
        # make every sync fail on describe_nodegroup until someone edited the
        # database, so confirm it exists and re-resolve when it does not.
        try:
            client.describe_nodegroup(
                clusterName=cluster.name,
                nodegroupName=cluster.nodegroup_name,
            )
            return cluster.nodegroup_name
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceNotFoundException":
                logger.exception(e)
                return None
            logger.warning(
                "Recorded nodegroup %s no longer exists on cluster %s for "
                "challenge %s. Re-resolving from AWS.",
                cluster.nodegroup_name,
                cluster.name,
                challenge_pk,
            )
        except BotoCoreError as e:
            logger.exception(e)
            return None

    try:
        nodegroups = client.list_nodegroups(clusterName=cluster.name).get(
            "nodegroups", []
        )
    except (ClientError, BotoCoreError) as e:
        logger.exception(e)
        return None
    # A Spot challenge's On-Demand fallback nodegroup is never the main one.
    if cluster.fallback_nodegroup_name:
        nodegroups = [
            name
            for name in nodegroups
            if name != cluster.fallback_nodegroup_name
        ]

    if not nodegroups:
        # Also the state during initial cluster setup, before
        # create_eks_nodegroup has run. Nothing to replace yet.
        logger.info(
            "Cluster %s for challenge %s has no nodegroup yet. Skipping.",
            cluster.name,
            challenge_pk,
        )
        return None

    if len(nodegroups) > 1:
        logger.error(
            "Cluster %s for challenge %s has %s nodegroups and none recorded. "
            "Refusing to guess which one to replace.",
            cluster.name,
            challenge_pk,
            len(nodegroups),
        )
        return None

    nodegroup_name = nodegroups[0]
    try:
        # Only over the name it was resolved from: provisioning or a
        # recreate may have recorded a newer one while AWS was asked.
        ChallengeEvaluationCluster.objects.filter(
            pk=cluster.pk, nodegroup_name=cluster.nodegroup_name
        ).update(nodegroup_name=nodegroup_name)
    except DatabaseError as e:
        logger.exception(e)

    return nodegroup_name


# The AWS error an Auto Scaling activity's status message names, as in
# "Could not launch Spot Instances. MaxSpotInstanceCountExceeded - Max spot
# instance count exceeded. Launching EC2 instance failed."
_SCALING_ACTIVITY_ERROR_CODE = re.compile(r"\b([A-Z][A-Za-z]+) - ")

# The AWS error of a Spot launch refused because the account's Spot vCPU
# quota for the instance family is used up, or 0. Unlike a shortage of spare
# capacity, it does not pass by waiting.
SPOT_QUOTA_ERROR_CODE = "MaxSpotInstanceCountExceeded"
# Errors AWS gives both for a used-up quota and for a lack of capacity, so
# they tell neither: on challenge 2319, with a Spot quota of 0, launches
# failed with UnfulfillableCapacity and MaxSpotInstanceCountExceeded by turns.
_AMBIGUOUS_SPOT_ERROR_CODES = frozenset(["UnfulfillableCapacity"])

# The most pages of an Auto Scaling group's activities read at once, of up to
# 100 each: far more than a nodegroup records in the half hour the alert
# task reads back.
_MAX_SCALING_ACTIVITY_PAGES = 5


def _read_scaling_activities(autoscaling_client, group_name, since):
    """
    Return an Auto Scaling group's activities back to a time, or None.

    AWS lists them newest first, in pages that may hold fewer than asked for
    while more remain, so pages are read until one reaches back before
    `since` or none is left. None when they go on past
    _MAX_SCALING_ACTIVITY_PAGES pages.
    """
    activities = []
    request = {"AutoScalingGroupName": group_name, "MaxRecords": 100}
    for _ in range(_MAX_SCALING_ACTIVITY_PAGES):
        page = autoscaling_client.describe_scaling_activities(**request)
        activities.extend(page["Activities"])
        oldest = (
            page["Activities"][-1].get("StartTime")
            if page["Activities"]
            else None
        )
        if not page.get("NextToken") or (oldest and oldest < since):
            return activities
        request["NextToken"] = page["NextToken"]
    return None


def _launch_failed(activity):
    """
    Return whether an Auto Scaling launch activity failed.

    AWS marks a failed launch Failed or Cancelled, with the cause in its
    status message. A cancelled one counts only when that message names an
    AWS error: a cancellation alone does not say why.
    """
    status = activity.get("StatusCode")
    return status == "Failed" or (
        status == "Cancelled"
        and bool(
            _SCALING_ACTIVITY_ERROR_CODE.search(
                activity.get("StatusMessage") or ""
            )
        )
    )


def get_failed_spot_launches(challenge_obj, since):
    """
    Return a challenge's failed Spot node launches since a time, or None.

    A Spot nodegroup whose nodes cannot start fails quietly: its submissions
    wait for a node and then move to On-Demand, one by one. When an AWS
    account's Spot GPU quota was 0, every launch failed for hours before
    anyone noticed. This reads the launch attempts of the challenge's main
    nodegroup, as Auto Scaling recorded them.

    Arguments:
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
        since {datetime} -- aware; earlier launch attempts are ignored
    Returns:
        {dict or None} -- None when the main nodegroup is not on Spot, when
            its latest launch attempt since `since` did not fail or there was
            none, or when the attempts cannot be read. Otherwise:
            count {int} -- failed attempts since the last successful one
            first_failed_at {datetime} -- when the first of them started
            reason {str} -- the latest one's status message
            error_codes {list} -- the AWS error codes they name, sorted
            quota_refused {bool or None} -- whether the latest of them that
                tells a used-up quota from a lack of capacity names the quota
                (SPOT_QUOTA_ERROR_CODE). When none of them tells: False if a
                launch succeeded before them, which shows the quota allowed
                a node since any earlier refusal; otherwise None
            quota_reason {str} -- that failure's status message, which names
                the quota error, when quota_refused; otherwise ""
    """
    return read_spot_launch_failures(challenge_obj, since)[1]


def read_spot_launch_failures(challenge_obj, since):
    """
    Read a challenge's failed Spot node launches, and whether they settle
    anything.

    Returns:
        {tuple} -- (conclusive, failures). failures is as
            get_failed_spot_launches returns it. conclusive is False when the
            launches say nothing either way: they could not be read (no
            cluster or a database error looking for it, credentials, an AWS
            error, no main nodegroup or Auto Scaling group found, or more
            activities than are read), or none was attempted since `since`,
            or the latest is still in progress or was cancelled for no
            stated error. A
            caller then keeps what it knew. With conclusive, None means the
            latest launch succeeded or the nodegroup is not on Spot.
    """
    from .utils import get_aws_credentials_for_challenge

    if settings.DEBUG:
        return False, None
    challenge, cluster = _get_challenge_cluster(challenge_obj.pk)
    if challenge is None:
        # Also what a database error gives. A challenge with no cluster has
        # no Spot launches to have recorded anything about, and what it had
        # expires.
        return False, None
    credentials = get_aws_credentials_for_challenge(challenge_obj.pk)
    eks_client = get_boto3_client("eks", credentials)
    autoscaling_client = get_boto3_client("autoscaling", credentials)
    if eks_client is None or autoscaling_client is None:
        return False, None
    nodegroup_name = _resolve_nodegroup_name(
        eks_client, challenge_obj.pk, cluster
    )
    if nodegroup_name is None:
        return False, None
    try:
        nodegroup = eks_client.describe_nodegroup(
            clusterName=cluster.name, nodegroupName=nodegroup_name
        )["nodegroup"]
        if nodegroup.get("capacityType") != "SPOT":
            return True, None
        groups = (nodegroup.get("resources") or {}).get(
            "autoScalingGroups"
        ) or []
        if not groups:
            return False, None
        activities = _read_scaling_activities(
            autoscaling_client, groups[0]["name"], since
        )
    except (ClientError, BotoCoreError, KeyError) as e:
        logger.warning(
            "Could not read the Spot node launches of challenge %s: %s",
            challenge_obj.pk,
            e,
        )
        return False, None
    if activities is None:
        logger.warning(
            "Too many scaling activities to read the Spot node launches of "
            "challenge %s.",
            challenge_obj.pk,
        )
        return False, None

    launches = sorted(
        (
            activity
            for activity in activities
            if (activity.get("Description") or "").startswith("Launching")
            and activity.get("StartTime")
            and activity["StartTime"] >= since
        ),
        key=lambda activity: activity["StartTime"],
    )
    if not launches:
        return False, None
    if launches[-1].get("StatusCode") == "Successful":
        return True, None
    if not _launch_failed(launches[-1]):
        return False, None
    failed = []
    succeeded = False
    for activity in launches:
        if activity.get("StatusCode") == "Successful":
            failed = []
            succeeded = True
        elif _launch_failed(activity):
            failed.append(activity)
    error_codes = set()
    quota_refused = None
    quota_reason = ""
    for activity in reversed(failed):
        message = activity.get("StatusMessage") or ""
        codes = set(_SCALING_ACTIVITY_ERROR_CODE.findall(message))
        error_codes.update(codes)
        telling = codes - _AMBIGUOUS_SPOT_ERROR_CODES
        if quota_refused is None and telling:
            quota_refused = SPOT_QUOTA_ERROR_CODE in telling
            if quota_refused:
                quota_reason = message
    if quota_refused is None and succeeded:
        quota_refused = False
    return True, {
        "count": len(failed),
        "first_failed_at": failed[0]["StartTime"],
        "reason": failed[-1].get("StatusMessage") or "",
        "error_codes": sorted(error_codes),
        "quota_refused": quota_refused,
        "quota_reason": quota_reason,
    }


_SPOT_QUOTA_EXCEEDED_KEY = "spot-quota-exceeded-{}"
# Three runs of the task that records it, so a late run does not let it
# lapse. Each run that still finds the refused launch within the task's
# lookback (30 minutes) records it again, so a refusal stands until up to 45
# minutes after it unless a run sees it end: no evidence since says
# otherwise. A successful launch, or a failure that tells a lack of capacity,
# clears it on the next run. It is counted from when the launches were read,
# not from when the record was written, so a slow or stalled run cannot
# stretch it.
SPOT_QUOTA_EXCEEDED_TTL_SECONDS = 15 * 60


def record_spot_launch_failures(challenge_pk, failures, observed_at):
    """
    Keep whether the Spot quota stops a challenge's Spot nodes from starting.

    The code-upload worker reads it through the challenge API (see
    get_spot_quota_exceeded) and then moves waiting submissions to On-Demand
    at once, rather than after SPOT_CAPACITY_WAIT_SECONDS each. Only call it
    with conclusive launches (see read_spot_launch_failures). None, or
    failures whose quota_refused is False (the latest telling one is a lack
    of capacity, or none tells and a launch succeeded before them), clear
    it; failures whose quota_refused is None leave it as it was.

    The record keeps when its launches were read. A reading older than that
    is not recorded, so a run that read the launches and then stalled cannot
    write over what a later run found. And it is read as current only for
    SPOT_QUOTA_EXCEEDED_TTL_SECONDS from then (see get_spot_quota_exceeded),
    so such a run cannot make an old refusal current again, wherever it
    stalled, even once a later run's record has expired.

    Arguments:
        challenge_pk {int} -- challenge primary key
        failures {dict or None} -- as get_failed_spot_launches returns them
        observed_at {datetime} -- when the launches were read
    """
    if failures and failures["quota_refused"] is None:
        return
    key = _SPOT_QUOTA_EXCEEDED_KEY.format(challenge_pk)
    recorded = cache.get(key)
    if recorded and recorded["observed_at"] > observed_at:
        return
    reason = None
    if failures and failures["quota_refused"]:
        # The message of the failure that showed the refusal, not of the
        # latest one: a later failure may carry no message, and the worker
        # reads an empty one as no refusal.
        reason = failures["quota_reason"] or SPOT_QUOTA_ERROR_CODE
    # A cleared refusal is written too, not deleted, so that its time still
    # turns away an older reading.
    cache.set(
        key,
        {"reason": reason, "observed_at": observed_at},
        SPOT_QUOTA_EXCEEDED_TTL_SECONDS,
    )


def get_spot_quota_exceeded(challenge_pk):
    """
    Return AWS's message refusing a challenge's Spot launches for its quota.

    Returns:
        {str or None} -- the latest refused launch's status message, or None
            when no launch was recently refused for the quota, or when the
            record cannot be read
    """
    from django.utils import timezone

    try:
        recorded = cache.get(_SPOT_QUOTA_EXCEEDED_KEY.format(challenge_pk))
        if not recorded or timezone.now() - recorded[
            "observed_at"
        ] >= timedelta(seconds=SPOT_QUOTA_EXCEEDED_TTL_SECONDS):
            return None
        return recorded["reason"]
    except Exception:  # pylint: disable=broad-exception-caught
        # The challenge queue API, which every worker polls, reads this:
        # an unreadable record is no evidence, and the worker then keeps the
        # usual Spot wait, rather than the whole response failing.
        logger.exception(
            "Could not read the Spot quota record of challenge %s.",
            challenge_pk,
        )
        return None


@app.task(bind=True, max_retries=settings.EKS_NODEGROUP_SYNC_MAX_RETRIES)
def recreate_eks_nodegroup(self, challenge_pk):
    """
    Replace a challenge's EKS nodegroup so immutable config changes take effect.

    instanceTypes, amiType and diskSize cannot be changed on an existing
    managed nodegroup, so editing those fields on the challenge has no effect
    on AWS until the nodegroup is recreated. The configuration is validated
    before the old nodegroup is deleted, because deletion is not reversible.

    Deleting the nodegroup terminates any nodes currently running submissions.

    Arguments:
        challenge_pk {int} -- challenge primary key
    Returns:
        {dict} -- {"message": ...} on success, {"error": ...} otherwise
    """
    from .utils import get_aws_credentials_for_challenge

    challenge, cluster = _get_challenge_cluster(challenge_pk)
    if challenge is None:
        return {"error": "No nodegroup to recreate."}

    cluster_name = cluster.name
    client = get_boto3_client(
        "eks", get_aws_credentials_for_challenge(challenge_pk)
    )
    nodegroup_name = _resolve_nodegroup_name(client, challenge_pk, cluster)
    if nodegroup_name is None:
        return {"error": "No nodegroup to recreate."}

    # A nodegroup that is not ACTIVE is being created, updated or deleted by
    # someone else, most likely the initial setup_eks_cluster chain still in
    # flight. Deleting it here would make create_eks_nodegroup fail on a
    # duplicate name and skip starting the code-upload worker.
    try:
        status = client.describe_nodegroup(
            clusterName=cluster_name, nodegroupName=nodegroup_name
        )["nodegroup"]["status"]
    except (ClientError, BotoCoreError, KeyError) as e:
        logger.exception(e)
        return {"error": str(e)}

    if status != "ACTIVE":
        # Most often the initial setup_eks_cluster chain is still building this
        # nodegroup. Giving up here would drop the edit for good: the callback
        # has already refreshed its snapshots, so saving the same value again
        # dispatches nothing. Retry until the nodegroup settles instead.
        message = (
            "Nodegroup {} for challenge {} is {}, not ACTIVE. Retrying "
            "recreate.".format(nodegroup_name, challenge_pk, status)
        )
        logger.warning(message)
        try:
            self.retry(countdown=settings.EKS_NODEGROUP_SYNC_RETRY_SECONDS)
        except MaxRetriesExceededError:
            logger.error(
                "Nodegroup %s for challenge %s never became ACTIVE. Its "
                "worker configuration change was not applied; use the "
                "'Recreate EKS nodegroup' admin action to retry.",
                nodegroup_name,
                challenge_pk,
            )
        return {"error": message}

    errors = validate_eks_nodegroup_config(challenge, client, cluster_name)
    if errors:
        message = (
            "Refusing to recreate nodegroup {} for challenge {}. The existing "
            "nodegroup was left untouched. Problems: {}".format(
                nodegroup_name, challenge_pk, "; ".join(errors)
            )
        )
        logger.error(message)
        return {"error": message}

    logger.warning(
        "Recreating nodegroup %s for challenge %s. Any submissions running on "
        "its nodes will be terminated.",
        nodegroup_name,
        challenge_pk,
    )

    try:
        client.delete_nodegroup(
            clusterName=cluster_name, nodegroupName=nodegroup_name
        )
        client.get_waiter("nodegroup_deleted").wait(
            clusterName=cluster_name, nodegroupName=nodegroup_name
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            logger.exception(e)
            return {"error": str(e)}
        # Nothing to delete; fall through and create the nodegroup.
        logger.info("Nodegroup %s did not exist. Creating it.", nodegroup_name)
    except BotoCoreError as e:
        # Covers WaiterError when deletion outlasts the poll budget. Creating
        # over a half-deleted nodegroup would fail, so stop here.
        logger.exception(e)
        return {"error": str(e)}

    response = create_nodegroup_for_challenge(
        client, challenge, cluster_name, nodegroup_name
    )
    if response is None:
        message = (
            "Deleted nodegroup {} for challenge {} but could not recreate it. "
            "The challenge has no worker capacity until this is "
            "resolved.".format(nodegroup_name, challenge_pk)
        )
        logger.error(message)
        return {"error": message}

    fallback_error = start_on_demand_fallback_sync(
        challenge_pk, nodegroup_name
    )
    if fallback_error:
        message = (
            "Recreated nodegroup {} for challenge {}, but not its On-Demand "
            "fallback nodegroup: {} Spot submissions cannot move to "
            "On-Demand until the nodegroup is recreated again.".format(
                nodegroup_name, challenge_pk, fallback_error
            )
        )
        logger.error(message)
        return {"error": message}

    message = (
        "Recreated nodegroup {} for challenge {}. Its On-Demand fallback "
        "nodegroup is synced separately.".format(nodegroup_name, challenge_pk)
    )
    logger.info(message)
    return {"message": message}


@app.task(bind=True, max_retries=settings.EKS_NODEGROUP_SYNC_MAX_RETRIES)
def update_eks_nodegroup_scaling(self, challenge_pk):
    """
    Push a challenge's scaling bounds to its existing EKS nodegroup.

    Unlike instance type, scaling config is mutable, so this needs no
    recreation. Only the bounds are pushed: the live desiredSize is preserved,
    because the autoscale Lambda owns it and will have raised it for pending
    submissions. Sending the challenge's stored desired_worker_instance instead
    would shrink a busy nodegroup and kill running submissions.

    maxSize is the durable field here, since the Lambda caps scale-up at the
    challenge's max_worker_instance.

    Arguments:
        challenge_pk {int} -- challenge primary key
    Returns:
        {dict} -- {"message": ...} on success, {"error": ...} otherwise
    """
    from .utils import get_aws_credentials_for_challenge

    challenge, cluster = _get_challenge_cluster(challenge_pk)
    if challenge is None:
        return {"error": "No nodegroup to update."}

    cluster_name = cluster.name
    client = get_boto3_client(
        "eks", get_aws_credentials_for_challenge(challenge_pk)
    )
    nodegroup_name = _resolve_nodegroup_name(client, challenge_pk, cluster)
    if nodegroup_name is None:
        return {"error": "No nodegroup to update."}

    min_size = challenge.min_worker_instance
    max_size = challenge.max_worker_instance
    try:
        nodegroup = client.describe_nodegroup(
            clusterName=cluster_name, nodegroupName=nodegroup_name
        )["nodegroup"]
        status = nodegroup["status"]
        # Keep whatever the Lambda last decided, but inside the new bounds so
        # AWS does not reject the update.
        desired_size = min(
            max(int(nodegroup["scalingConfig"]["desiredSize"]), min_size),
            max_size,
        )
    except (ClientError, BotoCoreError, KeyError, TypeError, ValueError) as e:
        logger.exception(e)
        return {"error": str(e)}

    if status != "ACTIVE":
        # Same window as recreate_eks_nodegroup: the snapshots are already
        # refreshed, so dropping this would lose the edit permanently.
        message = (
            "Nodegroup {} for challenge {} is {}, not ACTIVE. Retrying "
            "scaling update.".format(nodegroup_name, challenge_pk, status)
        )
        logger.warning(message)
        try:
            self.retry(countdown=settings.EKS_NODEGROUP_SYNC_RETRY_SECONDS)
        except MaxRetriesExceededError:
            logger.error(
                "Nodegroup %s for challenge %s never became ACTIVE. Its "
                "scaling change was not applied; use the 'Recreate EKS "
                "nodegroup' admin action to retry.",
                nodegroup_name,
                challenge_pk,
            )
        return {"error": message}

    try:
        client.update_nodegroup_config(
            clusterName=cluster_name,
            nodegroupName=nodegroup_name,
            scalingConfig={
                "minSize": min_size,
                "maxSize": max_size,
                "desiredSize": desired_size,
            },
        )
    except (ClientError, BotoCoreError) as e:
        logger.exception(e)
        return {"error": str(e)}

    message = (
        "Updated scaling config for nodegroup {} of challenge {}.".format(
            nodegroup_name, challenge_pk
        )
    )
    logger.info(message)
    return {"message": message}


def _queue_after_commit(task, challenge_pk):
    """
    Queue a nodegroup task once the save that called for it is committed.

    The task reads the challenge back from the database. Queued from inside
    the save's transaction (the admin wraps every change in one), it can
    start before the commit and read the row as it was: a challenge just
    saved as Spot then had its nodegroup recreated On-Demand. A save that
    rolls back queues nothing. With no transaction open, the task is queued
    at once.

    Arguments:
        task -- the Celery task to queue
        challenge_pk {int} -- challenge primary key, its only argument
    """
    transaction.on_commit(lambda: task.delay(challenge_pk))


def eks_nodegroup_config_change_callback(instance):
    """
    Dispatch nodegroup work when a challenge's worker configuration changes.

    Called from the Challenge post_save hook. Immutable fields require a full
    recreate; scaling fields only need an update. When both changed, the
    recreate already applies the new scaling config, so only it is dispatched.

    Arguments:
        instance {<class 'apps.challenges.models.Challenge'>} -- challenge instance
    Returns:
        {str or None} -- the action dispatched, for logging and tests
    """
    from base.utils import is_model_field_changed

    if settings.DEBUG or settings.TEST:
        return None

    if not instance.is_docker_based or instance.remote_evaluation:
        return None

    immutable_changed = [
        field
        for field in settings.EKS_NODEGROUP_IMMUTABLE_FIELDS
        if is_model_field_changed(instance, field)
    ]
    scaling_changed = [
        field
        for field in settings.EKS_NODEGROUP_SCALING_FIELDS
        if is_model_field_changed(instance, field)
    ]

    if not immutable_changed and not scaling_changed:
        return None

    for field in (
        settings.EKS_NODEGROUP_IMMUTABLE_FIELDS
        + settings.EKS_NODEGROUP_SCALING_FIELDS
    ):
        setattr(
            instance, "_original_{}".format(field), getattr(instance, field)
        )

    if immutable_changed:
        logger.info(
            "Challenge %s changed %s. Recreating its EKS nodegroup.",
            instance.pk,
            ", ".join(immutable_changed),
        )
        _queue_after_commit(recreate_eks_nodegroup, instance.pk)
        return "recreate"

    logger.info(
        "Challenge %s changed %s. Updating its EKS nodegroup scaling.",
        instance.pk,
        ", ".join(scaling_changed),
    )
    _queue_after_commit(update_eks_nodegroup_scaling, instance.pk)
    return "scale"


def setup_eks_autoscale_cross_account_role(iam_client, challenge_obj):
    """
    Provision the role the autoscale Lambda assumes in a challenge's own AWS
    account.

    Challenges using host credentials run their EKS cluster in the host's
    account, so the Lambda's own execution role cannot reach the nodegroup.
    Without this role every such challenge silently fails to scale with an
    AccessDeniedException on eks:ListNodegroups.

    This is best-effort: failures are logged but never abort cluster setup,
    since the cluster itself is still usable without autoscaling.

    Arguments:
        iam_client -- boto3 IAM client authenticated with the host's credentials
        challenge_obj {<class 'apps.challenges.models.Challenge'>} -- challenge instance
    Returns:
        {str or None} -- ARN of the cross-account role, or None when skipped
    """
    if not challenge_obj.use_host_credentials:
        # Same-account challenges are reachable with the Lambda's own role.
        return None

    lambda_role_arn = settings.EKS_AUTOSCALE_LAMBDA_ROLE_ARN
    if not lambda_role_arn:
        logger.warning(
            "EKS_AUTOSCALE_LAMBDA_ROLE_ARN is not configured. Skipping "
            "cross-account autoscale role creation for challenge %s. EKS "
            "node autoscaling will not work for this challenge until the "
            "role is created manually.",
            challenge_obj.pk,
        )
        return None

    role_name = settings.EKS_AUTOSCALE_CROSS_ACCOUNT_ROLE_NAME
    trust_relation = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"AWS": lambda_role_arn},
                "Action": "sts:AssumeRole",
            }
        ],
    }

    try:
        response = iam_client.create_role(
            RoleName=role_name,
            Description="EvalAI cross-account EKS nodegroup autoscaling role",
            AssumeRolePolicyDocument=json.dumps(trust_relation),
        )
        role_arn = response["Role"]["Arn"]
        waiter = iam_client.get_waiter("role_exists")
        waiter.wait(RoleName=role_name)
    except ClientError as e:
        if e.response["Error"]["Code"] != "EntityAlreadyExists":
            logger.exception(e)
            return None
        # The role is shared across all challenges in a host account, so it
        # already existing is the common case. Refresh its trust policy so a
        # rotated Lambda role ARN does not leave the role unusable.
        try:
            iam_client.update_assume_role_policy(
                RoleName=role_name,
                PolicyDocument=json.dumps(trust_relation),
            )
            role_arn = iam_client.get_role(RoleName=role_name)["Role"]["Arn"]
        except (ClientError, BotoCoreError) as err:
            logger.exception(err)
            return None
    except BotoCoreError as e:
        # Covers WaiterError, which the role_exists waiter raises when IAM's
        # eventual consistency outlasts the poll budget. It is not a
        # ClientError, so without this the exception would escape a function
        # documented as best-effort.
        logger.exception(e)
        return None

    try:
        iam_client.put_role_policy(
            RoleName=role_name,
            PolicyName=settings.EKS_AUTOSCALE_CROSS_ACCOUNT_POLICY_NAME,
            PolicyDocument=json.dumps(
                settings.EKS_AUTOSCALE_CROSS_ACCOUNT_POLICY_DOCUMENT
            ),
        )
    except (ClientError, BotoCoreError) as e:
        logger.exception(e)
        return None

    logger.info(
        "Cross-account autoscale role ready for challenge %s: %s",
        challenge_obj.pk,
        role_arn,
    )
    return role_arn


@app.task
def setup_eks_cluster(challenge):
    """
    Creates EKS and NodeGroup ARN roles

    Arguments:
        instance {<class 'django.db.models.query.QuerySet'>} -- instance of the model calling the post hook
    """
    from .models import ChallengeEvaluationCluster
    from .serializers import ChallengeEvaluationClusterSerializer
    from .utils import get_aws_credentials_for_challenge

    for obj in serializers.deserialize("json", challenge):
        challenge_obj = obj.object
    challenge_aws_keys = get_aws_credentials_for_challenge(challenge_obj.pk)
    client = get_boto3_client("iam", challenge_aws_keys)
    environment_suffix = "{}-{}".format(challenge_obj.pk, settings.ENVIRONMENT)
    eks_role_name = "evalai-code-upload-eks-role-{}".format(environment_suffix)
    eks_arn_role = None
    try:
        response = client.create_role(
            RoleName=eks_role_name,
            Description="Amazon EKS cluster role with managed policy",
            AssumeRolePolicyDocument=json.dumps(
                settings.EKS_CLUSTER_TRUST_RELATION
            ),
        )
        eks_arn_role = response["Role"]["Arn"]
    except ClientError as e:
        logger.exception(e)
        return
    waiter = client.get_waiter("role_exists")
    waiter.wait(RoleName=eks_role_name)

    try:
        # Attach AWS managed EKS cluster policy to the role
        response = client.attach_role_policy(
            RoleName=eks_role_name,
            PolicyArn=settings.EKS_CLUSTER_POLICY,
        )
    except ClientError as e:
        logger.exception(e)
        return

    node_group_role_name = "evalai-code-upload-nodegroup-role-{}".format(
        environment_suffix
    )
    node_group_arn_role = None
    try:
        response = client.create_role(
            RoleName=node_group_role_name,
            Description="Amazon EKS node group role with managed policy",
            AssumeRolePolicyDocument=json.dumps(
                settings.EKS_NODE_GROUP_TRUST_RELATION
            ),
        )
        node_group_arn_role = response["Role"]["Arn"]
    except ClientError as e:
        logger.exception(e)
        return
    waiter = client.get_waiter("role_exists")
    waiter.wait(RoleName=node_group_role_name)

    task_execution_policies = settings.EKS_NODE_GROUP_POLICIES
    for policy_arn in task_execution_policies:
        try:
            # Attach AWS managed EKS worker node policy to the role
            response = client.attach_role_policy(
                RoleName=node_group_role_name,
                PolicyArn=policy_arn,
            )
        except ClientError as e:
            logger.exception(e)
            return

    # Create custom ECR all access policy and attach to node_group_role
    ecr_all_access_policy_name = "AWS-ECR-Full-Access-{}".format(
        environment_suffix
    )
    ecr_all_access_policy_arn = None
    try:
        response = client.create_policy(
            PolicyName=ecr_all_access_policy_name,
            PolicyDocument=json.dumps(settings.ECR_ALL_ACCESS_POLICY_DOCUMENT),
        )
        ecr_all_access_policy_arn = response["Policy"]["Arn"]
        waiter = client.get_waiter("policy_exists")
        waiter.wait(PolicyArn=ecr_all_access_policy_arn)
        # Attach custom ECR policy
        response = client.attach_role_policy(
            RoleName=node_group_role_name, PolicyArn=ecr_all_access_policy_arn
        )
    except ClientError as e:
        logger.exception(e)
        return

    # Provision the role the autoscale Lambda assumes for host-credential
    # challenges. Best-effort: never blocks cluster setup. The broad catch is
    # deliberate — the cluster and its persisted config matter far more than
    # an optional autoscaling role, so no failure mode here may reach the
    # ChallengeEvaluationCluster save and subnet creation below.
    try:
        setup_eks_autoscale_cross_account_role(client, challenge_obj)
    except Exception as e:
        logger.exception(e)

    try:
        challenge_evaluation_cluster = ChallengeEvaluationCluster.objects.get(
            challenge=challenge_obj
        )
        serializer = ChallengeEvaluationClusterSerializer(
            challenge_evaluation_cluster,
            data={
                "eks_arn_role": eks_arn_role,
                "node_group_arn_role": node_group_arn_role,
                "ecr_all_access_policy_arn": ecr_all_access_policy_arn,
            },
            partial=True,
        )
        if serializer.is_valid():
            serializer.save()
        # Create eks cluster vpc and subnets
        create_eks_cluster_subnets.delay(challenge)
    except Exception as e:
        logger.exception(e)
        return


@app.task
def create_eks_cluster_subnets(challenge):
    """
    Creates EKS and NodeGroup ARN roles

    Arguments:
        instance {<class 'django.db.models.query.QuerySet'>} -- instance of the model calling the post hook
    """
    from .models import ChallengeEvaluationCluster
    from .serializers import ChallengeEvaluationClusterSerializer
    from .utils import get_aws_credentials_for_challenge

    for obj in serializers.deserialize("json", challenge):
        challenge_obj = obj.object
    challenge_aws_keys = get_aws_credentials_for_challenge(challenge_obj.pk)
    environment_suffix = "{}-{}".format(challenge_obj.pk, settings.ENVIRONMENT)
    client = get_boto3_client("ec2", challenge_aws_keys)
    vpc_ids = []
    try:
        response = client.create_vpc(CidrBlock=challenge_obj.vpc_cidr)
        vpc_ids.append(response["Vpc"]["VpcId"])
    except ClientError as e:
        logger.exception(e)
        return

    waiter = client.get_waiter("vpc_available")
    waiter.wait(VpcIds=vpc_ids)

    # Create internet gateway and attach to vpc
    try:
        # Enable DNS resolution for VPC
        response = client.modify_vpc_attribute(
            EnableDnsHostnames={"Value": True}, VpcId=vpc_ids[0]
        )

        response = client.create_internet_gateway()
        internet_gateway_id = response["InternetGateway"]["InternetGatewayId"]
        client.attach_internet_gateway(
            InternetGatewayId=internet_gateway_id, VpcId=vpc_ids[0]
        )

        # Create and attach route table
        response = client.create_route_table(VpcId=vpc_ids[0])
        route_table_id = response["RouteTable"]["RouteTableId"]
        client.create_route(
            DestinationCidrBlock="0.0.0.0/0",
            GatewayId=internet_gateway_id,
            RouteTableId=route_table_id,
        )

        # Create subnets
        subnet_ids = []
        response = client.create_subnet(
            CidrBlock=challenge_obj.subnet_1_cidr,
            AvailabilityZone="us-east-1a",
            VpcId=vpc_ids[0],
        )
        subnet_1_id = response["Subnet"]["SubnetId"]
        subnet_ids.append(subnet_1_id)

        response = client.create_subnet(
            CidrBlock=challenge_obj.subnet_2_cidr,
            AvailabilityZone="us-east-1b",
            VpcId=vpc_ids[0],
        )
        subnet_2_id = response["Subnet"]["SubnetId"]
        subnet_ids.append(subnet_2_id)

        waiter = client.get_waiter("subnet_available")
        waiter.wait(SubnetIds=subnet_ids)

        # Creating managed node group needs subnets to auto assign ip v4
        for subnet_id in subnet_ids:
            response = client.modify_subnet_attribute(
                MapPublicIpOnLaunch={
                    "Value": True,
                },
                SubnetId=subnet_id,
            )

        # Associate route table with subnets
        response = client.associate_route_table(
            RouteTableId=route_table_id,
            SubnetId=subnet_1_id,
        )

        response = client.associate_route_table(
            RouteTableId=route_table_id,
            SubnetId=subnet_2_id,
        )

        # Create security group
        response = client.create_security_group(
            GroupName="EvalAI code upload challenge",
            Description="EvalAI code upload challenge worker group",
            VpcId=vpc_ids[0],
        )
        security_group_id = response["GroupId"]

        response = client.create_security_group(
            GroupName="evalai-code-upload-challenge-efs-{}".format(
                environment_suffix
            ),
            Description="EKS nodegroup EFS",
            VpcId=vpc_ids[0],
        )
        efs_security_group_id = response["GroupId"]

        response = client.authorize_security_group_ingress(
            GroupId=efs_security_group_id,
            IpPermissions=[
                {
                    "FromPort": 2049,
                    "IpProtocol": "tcp",
                    "IpRanges": [
                        {
                            "CidrIp": challenge_obj.vpc_cidr,
                        },
                    ],
                    "ToPort": 2049,
                }
            ],
        )

        # Create EFS
        efs_client = get_boto3_client("efs", challenge_aws_keys)
        efs_creation_token = str(uuid.uuid4())[:64]
        response = efs_client.create_file_system(
            CreationToken=efs_creation_token,
        )
        efs_id = response["FileSystemId"]

        challenge_evaluation_cluster = ChallengeEvaluationCluster.objects.get(
            challenge=challenge_obj
        )
        serializer = ChallengeEvaluationClusterSerializer(
            challenge_evaluation_cluster,
            data={
                "vpc_id": vpc_ids[0],
                "internet_gateway_id": internet_gateway_id,
                "route_table_id": route_table_id,
                "security_group_id": security_group_id,
                "subnet_1_id": subnet_1_id,
                "subnet_2_id": subnet_2_id,
                "efs_security_group_id": efs_security_group_id,
                "efs_id": efs_id,
                "efs_creation_token": efs_creation_token,
            },
            partial=True,
        )
        if serializer.is_valid():
            serializer.save()
        # Create eks cluster
        create_eks_cluster.delay(challenge)
    except ClientError as e:
        logger.exception(e)
        return


@app.task
def create_eks_cluster(challenge):
    """
    Called when Challenge is approved by the EvalAI admin
    calls the create_eks_nodegroup function

    Arguments:
        sender {type} -- model field called the post hook
        instance {<class 'django.db.models.query.QuerySet'>} -- instance of the model calling the post hook
    """
    from .models import ChallengeEvaluationCluster
    from .serializers import ChallengeEvaluationClusterSerializer
    from .utils import get_aws_credentials_for_challenge

    for obj in serializers.deserialize("json", challenge):
        challenge_obj = obj.object
    environment_suffix = "{}-{}".format(challenge_obj.pk, settings.ENVIRONMENT)
    cluster_name = "{}-{}-cluster".format(
        challenge_obj.title.replace(" ", "-"), environment_suffix
    )
    if challenge_obj.approved_by_admin and challenge_obj.is_docker_based:
        challenge_aws_keys = get_aws_credentials_for_challenge(
            challenge_obj.pk
        )
        client = get_boto3_client("eks", challenge_aws_keys)
        cluster_meta = get_code_upload_setup_meta_for_challenge(
            challenge_obj.pk
        )
        try:
            response = client.create_cluster(
                name=cluster_name,
                version="1.29",
                roleArn=cluster_meta["EKS_CLUSTER_ROLE_ARN"],
                resourcesVpcConfig={
                    "subnetIds": [
                        cluster_meta["SUBNET_1"],
                        cluster_meta["SUBNET_2"],
                    ],
                    "securityGroupIds": [
                        cluster_meta["SUBNET_SECURITY_GROUP"]
                    ],
                },
            )
            waiter = client.get_waiter("cluster_active")
            waiter.wait(name=cluster_name)
            # creating kubeconfig
            cluster = client.describe_cluster(name=cluster_name)
            cluster_cert = cluster["cluster"]["certificateAuthority"]["data"]
            cluster_ep = cluster["cluster"]["endpoint"]
            cluster_config = {
                "apiVersion": "v1",
                "kind": "Config",
                "clusters": [
                    {
                        "cluster": {
                            "server": str(cluster_ep),
                            "certificate-authority-data": str(cluster_cert),
                        },
                        "name": "kubernetes",
                    }
                ],
                "contexts": [
                    {
                        "context": {"cluster": "kubernetes", "user": "aws"},
                        "name": "aws",
                    }
                ],
                "current-context": "aws",
                "preferences": {},
                "users": [
                    {
                        "name": "aws",
                        "user": {
                            "exec": {
                                "apiVersion": "client.authentication.k8s.io/v1alpha1",
                                "command": "heptio-authenticator-aws",
                                "args": ["token", "-i", cluster_name],
                            }
                        },
                    }
                ],
            }

            # Write in YAML.
            config_text = yaml.dump(cluster_config, default_flow_style=False)
            config_file = NamedTemporaryFile(delete=True)
            config_file.write(config_text.encode())
            challenge_evaluation_cluster = (
                ChallengeEvaluationCluster.objects.get(challenge=challenge_obj)
            )

            efs_client = get_boto3_client("efs", challenge_aws_keys)
            # Create mount targets for subnets
            mount_target_ids = []
            response = efs_client.create_mount_target(
                FileSystemId=challenge_evaluation_cluster.efs_id,
                SubnetId=challenge_evaluation_cluster.subnet_1_id,
                SecurityGroups=[
                    challenge_evaluation_cluster.efs_security_group_id
                ],
            )
            mount_target_ids.append(response["MountTargetId"])

            response = efs_client.create_mount_target(
                FileSystemId=challenge_evaluation_cluster.efs_id,
                SubnetId=challenge_evaluation_cluster.subnet_2_id,
                SecurityGroups=[
                    challenge_evaluation_cluster.efs_security_group_id
                ],
            )
            mount_target_ids.append(response["MountTargetId"])

            serializer = ChallengeEvaluationClusterSerializer(
                challenge_evaluation_cluster,
                data={
                    "name": cluster_name,
                    "cluster_endpoint": cluster_ep,
                    "cluster_ssl": cluster_cert,
                    "efs_mount_target_ids": mount_target_ids,
                },
                partial=True,
            )
            if serializer.is_valid():
                serializer.save()
            # Creating nodegroup
            create_eks_nodegroup.delay(challenge, cluster_name)
            return response
        except ClientError as e:
            logger.exception(e)
            return


def challenge_approval_callback(sender, instance, field_name, **kwargs):
    """This is to check if a challenge has been approved or disapproved since last time.

    On approval of a challenge, it launches a worker on Fargate.
    On disapproval, it scales down the workers to 0, and deletes the challenge's service on Fargate.

    Arguments:
        sender -- The model which initated this callback (Challenge)
        instance {<class 'django.db.models.query.QuerySet'>} -- instance of the model (a challenge object)
        field_name {str} -- The name of the field to check for a change (approved_by_admin)

    """
    prev = getattr(instance, "_original_{}".format(field_name))
    curr = getattr(instance, "{}".format(field_name))
    challenge = instance
    challenge._original_approved_by_admin = curr

    if (
        not challenge.is_docker_based
        and not challenge.uses_ec2_worker
        and challenge.remote_evaluation is False
    ):
        if curr and not prev:
            if not challenge.workers:
                response = start_workers([challenge])
                count, failures = response["count"], response["failures"]
                if not count:
                    logger.error(
                        "Worker for challenge {} couldn't start! Error: {}".format(
                            challenge.id, failures[0]["message"]
                        )
                    )
                else:
                    construct_and_send_worker_start_mail(challenge)

        if prev and not curr:
            if challenge.workers:
                response = delete_workers([challenge])
                count, failures = response["count"], response["failures"]
                if not count:
                    logger.error(
                        "Worker for challenge {} couldn't be deleted! Error: {}".format(
                            challenge.id, failures[0]["message"]
                        )
                    )


@app.task
def setup_ec2(challenge):
    """
    Creates EC2 instance for the challenge and spawns a worker container.

    Arguments:
        challenge {<class 'django.db.models.query.QuerySet'>} -- instance of the model calling the post hook
    """
    for obj in serializers.deserialize("json", challenge):
        challenge_obj = obj.object
    if challenge_obj.ec2_instance_id:
        return start_ec2_instance(challenge_obj)
    return create_ec2_instance(challenge_obj)


@app.task
def update_sqs_retention_period_task(challenge):
    """
    Updates sqs retention period for a challenge when the attribute is changed.

    Arguments:
        challenge {<class 'django.db.models.query.QuerySet'>} -- instance of the model calling the post hook
    """
    for obj in serializers.deserialize("json", challenge):
        challenge_obj = obj.object
    return update_sqs_retention_period(challenge_obj)
