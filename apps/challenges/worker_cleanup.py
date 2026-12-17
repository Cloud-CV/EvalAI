"""Check a legacy cleanup acknowledgement against the locked challenge."""

from botocore.config import Config
from django.utils import timezone

from . import aws_utils as aws


def confirmed_teardown(challenge):
    if (
        challenge.remote_evaluation
        or challenge.uses_ec2_worker
        or challenge.is_docker_based
        or not challenge.end_date
        or not challenge.queue
    ):
        return False
    try:
        client = aws.get_boto3_client(
            "ecs",
            aws.aws_keys,
            config=Config(
                connect_timeout=2, read_timeout=4, retries={"max_attempts": 0}
            ),
        )
        result = client.describe_services(
            cluster=aws.COMMON_SETTINGS_DICT["CLUSTER"],
            services=[aws.get_ecs_service_name(challenge.queue)],
        )
        if challenge.end_date > timezone.now():
            # A legacy deletion can finish after renewal. A missing service
            # alone is not enough: a new dormant definition may already be
            # ready to start. Require retirement of this exact revision.
            if not challenge.task_def_arn or challenge.workers is None:
                return False
            definition = client.describe_task_definition(
                taskDefinition=challenge.task_def_arn
            )["taskDefinition"]
            if (
                definition.get("taskDefinitionArn") != challenge.task_def_arn
                or definition.get("status") != "INACTIVE"
            ):
                return False
    except Exception:
        # Keep the stored definition when the service cannot be checked.
        return False
    failures = result.get("failures", [])
    services = result.get("services", [])
    if not services:
        return len(failures) == 1 and failures[0].get("reason") == "MISSING"
    return (
        not failures
        and len(services) == 1
        and services[0].get("status") in {"DRAINING", "INACTIVE"}
        and bool(challenge.task_def_arn)
        and services[0].get("taskDefinition") == challenge.task_def_arn
    )
