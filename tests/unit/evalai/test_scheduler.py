import os
import tempfile
from datetime import timedelta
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


class PeriodicTasksOnTwoServersTest(TransactionTestCase):
    """The real schedule and Celery's own tick; only the broker is replaced."""

    def setUp(self):
        self.sent = []
        for name, value in (
            ("producer", None),
            ("apply_async", lambda _, entry, **kw: self.sent.append(entry)),
        ):
            patch = mock.patch.object(OneServerScheduler, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.first, self.second = self.server(), self.server()

    def server(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        scheduler = OneServerScheduler(
            app,
            schedule_filename=os.path.join(folder.name, "schedule"),
            max_interval=300,
        )
        self.addCleanup(scheduler.close)
        # As if the server had started long enough ago for all to be due.
        for entry in scheduler.schedule.values():
            entry.last_run_at -= timedelta(days=2)
        return scheduler

    def run_until_idle(self, scheduler):
        """Tick as beat does, and return the names of the tasks it sent."""
        del self.sent[:]
        while scheduler.tick() == 0:
            pass
        return sorted(entry.name for entry in self.sent)

    def test_a_takeover_sends_each_overdue_task_once(self):
        tasks = sorted(self.first.schedule)
        self.assertLessEqual(set(settings.CELERY_BEAT_SCHEDULE), set(tasks))
        self.assertEqual(self.run_until_idle(self.first), tasks)
        self.assertEqual(self.run_until_idle(self.second), [])

        self.first._drop_lock()

        self.assertEqual(self.run_until_idle(self.second), tasks)
        self.assertEqual(self.run_until_idle(self.second), [])
        self.assertEqual(self.run_until_idle(self.first), [])

    def test_the_lock_is_checked_before_each_task(self):
        self.assertEqual(self.first.tick(), 0)
        self.first._lock_connection.connection.close()

        self.assertEqual(self.first.tick(), STANDBY_SECONDS)
        self.assertEqual(len(self.sent), 1)
