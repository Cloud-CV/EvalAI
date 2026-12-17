"""Verify the images actually selected by a managed challenge's ECS service."""

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field

from base.utils import get_boto3_client
from botocore.config import Config

from . import aws_utils
from .aws_utils import (
    COMMON_SETTINGS_DICT,
    aws_keys,
    build_task_definition_dict,
    get_ecs_service_name,
    get_image_settings_for_challenge,
    is_evalai_managed_submission_worker_image,
    sanitize_ecs_resource_name,
)


class RolloutError(Exception):
    """An expected worker or its deployment could not be verified."""


def independently_managed(challenge):
    return (
        challenge.remote_evaluation
        or challenge.uses_ec2_worker
        or (
            bool(challenge.worker_image_url)
            and not is_evalai_managed_submission_worker_image(
                challenge.worker_image_url
            )
        )
    )


@dataclass(frozen=True)
class Target:
    service: str
    family: str
    definition: str
    images: dict
    dormant: bool
    inputs: bytes = field(repr=False)


def _digest(image):
    # BuildKit can publish an index including provenance attestations.
    # EvalAI's Fargate definitions use the default Linux x86-64 platform.
    manifest = json.loads(image["imageManifest"])
    if "manifests" in manifest:
        candidates = [
            entry["digest"]
            for entry in manifest["manifests"]
            if entry.get("platform", {}).get("os") == "linux"
            and entry["platform"].get("architecture") == "amd64"
        ]
        if len(candidates) != 1:
            raise RolloutError
        digest = candidates[0]
    else:
        digest = image["imageId"]["imageDigest"]
    if not re.fullmatch("sha256:[0-9a-f]{64}", digest):
        raise RolloutError
    return digest


def worker_config(challenge, destination):
    return (
        challenge.is_disabled,
        challenge.workers,
        challenge.ec2_instance_id,
        challenge.queue,
        challenge.use_host_sqs,
        challenge.queue_aws_region if challenge.use_host_sqs else None,
        destination,
        challenge.ephemeral_storage,
        challenge.worker_memory,
        challenge.worker_cpu_cores,
        challenge.task_def_arn,
        challenge.uses_ec2_worker,
        challenge.remote_evaluation,
        challenge.worker_image_url,
        challenge.worker_python_version,
        challenge.is_docker_based,
        challenge.is_static_dataset_code_upload,
    )


def confirmed_replacement(challenge, proposed, *, allow_original=False):
    """Read back a previously reserved replacement after a lost callback."""
    ecs = get_boto3_client(
        "ecs",
        aws_keys,
        config=Config(
            connect_timeout=3, read_timeout=5, retries={"max_attempts": 1}
        ),
    )
    response = ecs.describe_services(
        cluster=COMMON_SETTINGS_DICT["CLUSTER"],
        services=[get_ecs_service_name(challenge.queue)],
    )
    services = response.get("services", [])
    if response.get("failures") or len(services) != 1:
        raise RolloutError
    service = services[0]
    if service["status"] != "ACTIVE":
        raise RolloutError
    if allow_original and service["taskDefinition"] == challenge.task_def_arn:
        return None
    if service["taskDefinition"] != proposed:
        raise RolloutError
    definition = ecs.describe_task_definition(taskDefinition=proposed)[
        "taskDefinition"
    ]
    if definition["taskDefinitionArn"] != proposed:
        raise RolloutError
    return int(definition["memory"]), int(definition["cpu"])


class ManagedWorkers:
    def __init__(self, revision, *, ecs=None, ecr=None):
        self.revision = revision
        config = Config(
            connect_timeout=3, read_timeout=10, retries={"max_attempts": 2}
        )
        self.ecs = ecs or get_boto3_client("ecs", aws_keys, config=config)
        self.ecr = ecr or get_boto3_client("ecr", aws_keys, config=config)
        self.cluster = COMMON_SETTINGS_DICT["CLUSTER"]
        self.pinned = {}

    def _pin(self, image):
        if image not in self.pinned:
            name, tag = image.rsplit(":", 1)
            if tag != self.revision:
                raise RolloutError
            response = self.ecr.batch_get_image(
                repositoryName=name.split("/", 1)[1],
                imageIds=[{"imageTag": tag}],
            )
            if response.get("failures") or len(response["images"]) != 1:
                raise RolloutError
            self.pinned[image] = name + "@" + _digest(response["images"][0])
        return self.pinned[image]

    def _service(self, name):
        response = self.ecs.describe_services(
            cluster=self.cluster, services=[name]
        )
        failures = response.get("failures", [])
        services = response.get("services", [])
        if (
            not services
            and len(failures) == 1
            and failures[0]["reason"] == "MISSING"
        ):
            return None
        if failures or len(services) != 1 or services[0]["status"] != "ACTIVE":
            raise RolloutError
        return services[0]

    def start_absent(self, challenge, start):
        """Require both the intended service and its worker tasks to be absent."""
        name = get_ecs_service_name(challenge.queue)
        if start.service_name and start.service_name != name:
            return False
        if start.create_fingerprint and not start.service_name:
            return False
        if self._service(name) is not None:
            return False
        return not self._task_arns(
            family=sanitize_ecs_resource_name(challenge.queue)
        )

    def _definition(self, challenge):
        settings = get_image_settings_for_challenge(
            challenge, self.revision, rollout=True
        )
        definition, error = build_task_definition_dict(
            challenge, challenge.queue, image_settings=settings
        )
        if error:
            raise RolloutError
        # Rebuild the same effective inputs before release, including
        # related cluster settings. The digest is only compared in memory.
        encoded = json.dumps(definition, sort_keys=True).encode()
        return definition, hashlib.sha256(encoded).digest()

    def matches(self, challenge, target):
        _, inputs = self._definition(challenge)
        return inputs == target.inputs

    def deploy(self, challenge):
        if not challenge.queue or independently_managed(challenge):
            raise RolloutError
        name = get_ecs_service_name(challenge.queue)
        dormant = self._service(name) is None
        if dormant and challenge.workers not in (None, 0):
            raise RolloutError

        definition, inputs = self._definition(challenge)
        queue = sanitize_ecs_resource_name(challenge.queue)
        expected = set()
        if challenge.is_docker_based:
            expected.add(f"code_upload_worker_{queue}")
        if (
            not challenge.is_docker_based
            or challenge.is_static_dataset_code_upload
        ):
            expected.add(f"worker_{queue}")
        images = {}
        for container in definition["containerDefinitions"]:
            key = container["name"]
            if key not in expected or key in images:
                raise RolloutError
            images[key] = container["image"] = self._pin(container["image"])
        if set(images) != expected:
            raise RolloutError
        if not challenge.task_def_arn:
            for group, region in aws_utils.get_task_definition_log_groups(
                definition
            ):
                try:
                    aws_utils.set_log_group_retention(group, region)
                except Exception:
                    logging.getLogger(__name__).warning(
                        "Worker log retention could not be set."
                    )
        registered = self.ecs.register_task_definition(**definition)
        arn = registered["taskDefinition"]["taskDefinitionArn"]
        if not arn or arn == challenge.task_def_arn:
            raise RolloutError
        if not dormant:
            # Omit desiredCount so a scaled-to-zero service stays at zero.
            self.ecs.update_service(
                cluster=self.cluster,
                service=name,
                taskDefinition=arn,
                forceNewDeployment=True,
            )
        return Target(name, queue, arn, images, dormant, inputs)

    def _task_arns(self, **selector):
        pages = self.ecs.get_paginator("list_tasks").paginate(
            cluster=self.cluster, desiredStatus="RUNNING", **selector
        )
        tasks = set()
        received = False
        for page in pages:
            if not isinstance(page.get("taskArns"), list):
                raise RolloutError
            tasks.update(page["taskArns"])
            received = True
        if not received:
            raise RolloutError
        return tasks

    def ready(self, target):
        service = self._service(target.service)
        if service is None:
            # A never-started service will use the newly pinned definition
            # on its first launch. A disappearing live service is a failure.
            if not target.dormant:
                raise RolloutError
            return not self._task_arns(family=target.family)
        if target.dormant:
            raise RolloutError
        deployments = service["deployments"]
        if any(
            d.get("taskDefinition") == target.definition
            and d.get("rolloutState") == "FAILED"
            for d in deployments
        ):
            raise RolloutError
        desired = service["desiredCount"]
        if (
            service["taskDefinition"] != target.definition
            or service["runningCount"] != desired
            or service["pendingCount"] != 0
            or len(deployments) != 1
            or deployments[0]["status"] != "PRIMARY"
            or deployments[0]["taskDefinition"] != target.definition
            or deployments[0].get("rolloutState") != "COMPLETED"
        ):
            return False
        arns = self._task_arns(serviceName=target.service)
        if len(arns) != desired:
            return False
        arns = list(arns)
        for offset in range(0, desired, 100):
            batch = arns[offset : offset + 100]
            details = self.ecs.describe_tasks(
                cluster=self.cluster, tasks=batch
            )
            if details.get("failures") or {
                task["taskArn"] for task in details["tasks"]
            } != set(batch):
                return False
            for task in details["tasks"]:
                if (
                    task["taskDefinitionArn"] != target.definition
                    or task["lastStatus"] != "RUNNING"
                ):
                    return False
                containers = {c["name"]: c for c in task["containers"]}
                for name, image in target.images.items():
                    container = containers.get(name, {})
                    if (
                        container.get("lastStatus") != "RUNNING"
                        or container.get("image") != image
                        or container.get("imageDigest")
                        != image.rsplit("@", 1)[1]
                    ):
                        return False
        return True
