"""Read the same ElasticMQ queues as the local EvalAI publisher."""

import json
import logging
import time

from base.utils import get_or_create_sqs_queue
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from nextweb.management.guards import require_local_worker
from nextweb.sample import evaluate_message

log = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Evaluate local samples on the isolated migration database."

    def handle(self, *args, **options):
        require_local_worker()
        queues = [
            get_or_create_sqs_queue("evalai_submission_queue" + suffix)
            for suffix in ("", ".fifo")
        ]
        self.stdout.write("Watching the local submission queues.")
        while True:
            try:
                close_old_connections()
                for queue in queues:
                    for message in queue.receive_messages(
                        MaxNumberOfMessages=10,
                        WaitTimeSeconds=1,
                        VisibilityTimeout=20,
                        AttributeNames=["ApproximateReceiveCount"],
                    ):
                        if evaluate_message(json.loads(message.body)):
                            message.delete()
                        elif (
                            int(
                                message.attributes.get(
                                    "ApproximateReceiveCount", "0"
                                )
                            )
                            > 4
                        ):
                            log.warning(
                                "Dropped a message with no matching local submission."
                            )
                            message.delete()
            except Exception:
                log.exception("Local evaluator could not process a message.")
                time.sleep(2)
