"""Check a legacy cleanup acknowledgement against the locked challenge."""

from botocore.config import Config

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
        services = result.get("services", [])
        failures = result.get("failures", [])
        if services:
            # ECS retains the deleted service and its exact revision even
            # after the retired definition can no longer be described.
            if (
                failures
                or len(services) != 1
                or services[0].get("status") not in {"DRAINING", "INACTIVE"}
            ):
                return False
            if challenge.workers is None and not challenge.task_def_arn:
                return True
            return (
                bool(challenge.task_def_arn)
                and services[0].get("taskDefinition") == challenge.task_def_arn
            )
        if len(failures) != 1 or failures[0].get("reason") != "MISSING":
            return False
        if not challenge.task_def_arn:
            return challenge.workers is None
        # A missing service alone never identifies a retired revision.
        # Rollout may have verified a new dormant definition after expiry.
        definition = client.describe_task_definition(
            taskDefinition=challenge.task_def_arn
        )["taskDefinition"]
        return (
            definition.get("taskDefinitionArn") == challenge.task_def_arn
            and definition.get("status") == "INACTIVE"
        )
    except Exception:
        # Keep the stored definition when the service cannot be checked.
        return False
