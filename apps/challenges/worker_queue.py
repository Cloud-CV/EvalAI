"""Bind verification to the SQS destination without retaining connection settings."""

import hashlib


class QueueUnavailable(RuntimeError):
    pass


def queue_fingerprint(challenge, queue=None):
    """Check the same destination used by the sender, including its owner."""
    from base.utils import get_sqs_queue

    if not challenge.use_host_sqs:
        return ""
    try:
        if queue is None:
            queue = get_sqs_queue(challenge.queue, challenge)
        arn = queue.attributes["QueueArn"]
        if isinstance(arn, str) and arn:
            return hashlib.sha256(arn.encode()).hexdigest()
    except Exception:
        # Do not propagate provider details or connection settings.
        pass
    raise QueueUnavailable("The host queue could not be verified.")


def same_queue_source(snapshot, current):
    """Discard a lookup if the connection changed while it was in flight."""
    if (
        snapshot.use_host_sqs != current.use_host_sqs
        or snapshot.queue != current.queue
    ):
        return False
    return not current.use_host_sqs or (
        snapshot.queue_aws_region == current.queue_aws_region
        and snapshot.aws_access_key_id == current.aws_access_key_id
        and snapshot.aws_secret_access_key == current.aws_secret_access_key
    )
