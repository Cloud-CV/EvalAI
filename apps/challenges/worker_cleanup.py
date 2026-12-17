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
        or challenge.end_date > timezone.now()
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
