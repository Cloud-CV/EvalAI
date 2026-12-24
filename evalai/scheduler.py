"""Celery beat for an environment that runs on more than one server."""

import logging

from celery.beat import PersistentScheduler
from django.db import Error, connection

logger = logging.getLogger(__name__)

# Identifies the lock in PostgreSQL. Any number works that no other advisory
# lock in this database uses.
BEAT_LOCK_ID = 1163280713
STANDBY_SECONDS = 30


class OneServerScheduler(PersistentScheduler):
    """
    Send periodic tasks from one server at a time.

    Production servers are identical, so each runs beat, and without this each
    would send every task. The one holding a PostgreSQL advisory lock sends
    them and the others wait. PostgreSQL drops the lock when its holder's
    connection ends, so when a server stops, another takes over.

    A periodic task must tolerate running twice, or early:

    - Celery sends at most one task per tick, so the lock is checked before
      each. A server that loses it between the check and the send can still
      repeat that one task.
    - A server that takes over does not know when the last one sent a task,
      so it sends each overdue task at once. Waiting a full interval instead
      could skip a task that was never sent.
    """

    _lock_connection = None

    def tick(self, *args, **kwargs):
        if not self._holds_lock():
            return min(STANDBY_SECONDS, self.max_interval)
        return super().tick(*args, **kwargs)

    def close(self):
        super().close()
        self._drop_lock()

    def _holds_lock(self):
        try:
            if self._lock_connection is None:
                return self._take_lock()
            # Losing the connection means losing the lock. Django does not
            # reconnect here, so this fails instead of using a new connection.
            with self._lock_connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return True
        except Error as error:
            logger.warning(
                "beat: lost the database (%s); not sending periodic tasks.",
                type(error).__name__,
            )
            self._drop_lock()
            return False

    def _take_lock(self):
        # Use a connection of its own: Django closes and reopens the shared
        # one, which would release the lock.
        candidate = connection.copy()
        acquired = False
        try:
            with candidate.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(%s)", [BEAT_LOCK_ID]
                )
                acquired = cursor.fetchone()[0]
                if acquired:
                    # Notice within about 90 seconds that this server vanished
                    # without closing the connection.
                    cursor.execute(
                        "SET tcp_keepalives_idle = 60;"
                        "SET tcp_keepalives_interval = 10;"
                        "SET tcp_keepalives_count = 3"
                    )
        except Error:
            candidate.close()
            raise
        if not acquired:
            candidate.close()
            return False
        self._lock_connection = candidate
        logger.info("beat: this server now sends the periodic tasks.")
        return True

    def _drop_lock(self):
        lock_connection, self._lock_connection = self._lock_connection, None
        if lock_connection is not None:
            try:
                lock_connection.close()
            except Error:
                pass
