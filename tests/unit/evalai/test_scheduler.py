import os
from unittest import mock

from celery.beat import PersistentScheduler
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

from evalai.celery import app
from evalai.scheduler import STANDBY_SECONDS, OneServerScheduler

CELERY_START_SCRIPT = os.path.join(
    settings.BASE_DIR, "docker", "prod", "celery", "container-start.sh"
)


class OneServerSchedulerTest(TransactionTestCase):
    def setUp(self):
        # What beat does once it is allowed to send.
        self.sends = mock.patch.object(
            PersistentScheduler, "tick", return_value=5
        ).start()
        self.addCleanup(mock.patch.stopall)
        self.first, self.second = self.server(), self.server()

    def server(self):
        # Lazy: leaves the schedule file closed, which these tests do not use.
        scheduler = OneServerScheduler(app, lazy=True, max_interval=300)
        self.addCleanup(scheduler._drop_lock)
        return scheduler

    def test_only_one_server_sends(self):
        self.assertEqual(self.first.tick(), 5)
        self.assertEqual(self.second.tick(), STANDBY_SECONDS)
        self.assertEqual(self.first.tick(), 5)
        self.assertEqual(self.sends.call_count, 2)

    def test_another_server_takes_over_when_the_first_stops(self):
        self.first.tick()
        with mock.patch.object(PersistentScheduler, "close"):
            self.first.close()

        self.assertEqual(self.second.tick(), 5)
        self.assertEqual(self.first.tick(), STANDBY_SECONDS)

    def test_a_server_that_loses_the_database_stops_sending(self):
        self.first.tick()
        lost = self.first._lock_connection.connection.get_backend_pid()
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s)", [lost])

        self.assertEqual(self.first.tick(), STANDBY_SECONDS)
        self.assertEqual(self.sends.call_count, 1)
        self.assertEqual(self.second.tick(), 5)

    def test_waiting_does_not_hold_a_connection_open(self):
        self.first.tick()
        self.second.tick()

        self.assertIsNone(self.second._lock_connection)

    def test_the_production_worker_uses_it(self):
        with open(CELERY_START_SCRIPT) as script:
            command = script.read().split("celery -A evalai worker", 1)[1]
        self.assertIn(
            "--scheduler=evalai.scheduler:OneServerScheduler", command.split()
        )
