"""Durable host work only. Ordinary submissions use the existing ElasticMQ queues."""

import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from nextweb.announcements import deliver_one
from nextweb.management.guards import require_local_worker
from nextweb.runs import process_one


class Command(BaseCommand):
    help = "Process host actions for the local EvalAI web app."

    def handle(self, *args, **options):
        require_local_worker()
        self.stdout.write("Watching the local host task queue.")
        while True:
            try:
                close_old_connections()
                delivered = deliver_one()
                scored = process_one()
                if not (delivered or scored):
                    time.sleep(1)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Local host task could not be completed."
                )
                time.sleep(3)
