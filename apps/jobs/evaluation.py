"""Coordinate local SQS deliveries without a long database transaction."""

from contextlib import contextmanager

from django.db import DatabaseError, connection


@contextmanager
def evaluation_lock(submission_pk):
    """Only the worker holding this PostgreSQL session may evaluate the row.

    The lock spans preparation and cleanup. PostgreSQL releases it if a worker
    disappears, so redelivery can recover a row left in the running state.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_try_advisory_lock(hashtext('evalai.submission'), %s)",
            [submission_pk],
        )
        if not cursor.fetchone()[0]:
            yield False
            return
        try:
            yield True
        finally:
            try:
                cursor.execute(
                    "SELECT pg_advisory_unlock(hashtext('evalai.submission'), %s)",
                    [submission_pk],
                )
            except DatabaseError:
                # Never return a session with a held lock to the worker loop.
                connection.close()
                raise
