"""Serialize the short handoff to workers with deployment preparation."""

from contextlib import contextmanager

from django.db import connection

# The single writer prepares every challenge in one transaction. Publishers
# share the lock, so simultaneous submissions never queue behind each other.
_PUBLICATION_LOCK = int.from_bytes(b"EvalAI", "big")


def lock_publications_for_rollout():
    """Hold the exclusive side until the rollout transaction commits."""
    if not connection.in_atomic_block:
        raise RuntimeError("Rollout preparation requires a transaction.")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_PUBLICATION_LOCK])


@contextmanager
def submission_publication():
    """Take the shared side before checking the hold and keep it through send.

    The worker must be able to read a committed submission as soon as SQS
    accepts it. On the ordinary autocommit path a PostgreSQL session lock
    spans those commits without opening a transaction around the upload.
    """
    with connection.cursor() as cursor:
        if connection.in_atomic_block:
            cursor.execute(
                "SELECT pg_advisory_xact_lock_shared(%s)", [_PUBLICATION_LOCK]
            )
            yield
            return
        cursor.execute(
            "SELECT pg_advisory_lock_shared(%s)", [_PUBLICATION_LOCK]
        )
        try:
            yield
        finally:
            cursor.execute(
                "SELECT pg_advisory_unlock_shared(%s)", [_PUBLICATION_LOCK]
            )
