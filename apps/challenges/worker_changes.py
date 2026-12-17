"""Per-challenge ownership for ECS writes, separate from publication locks."""

from contextlib import contextmanager

from django.db import connection

_WORKER_CHANGE = int.from_bytes(b"Eval", "big")


def reserve_worker_changes(challenge_ids):
    """Try the entire batch without queuing behind a slow provider call."""
    if not connection.in_atomic_block:
        raise RuntimeError("Worker reservations require a transaction.")
    if not challenge_ids:
        return True
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT bool_and(pg_try_advisory_xact_lock(%s, id)) "
            "FROM unnest(%s::integer[]) AS worker(id)",
            [_WORKER_CHANGE, challenge_ids],
        )
        return cursor.fetchone()[0]


@contextmanager
def worker_change(challenge_id):
    """Hold ownership across ECS calls, without opening a transaction.

    If the caller already has a transaction, keep ownership until the
    updated definition is visible. Nested service calls are reentrant.
    """
    if connection.in_atomic_block:
        yield reserve_worker_changes([challenge_id])
        return
    key = [_WORKER_CHANGE, challenge_id]
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", key)
        acquired = cursor.fetchone()[0]
        try:
            yield acquired
        finally:
            if acquired:
                cursor.execute("SELECT pg_advisory_unlock(%s, %s)", key)


def clear_observed_worker_error(challenge):
    """Do not erase a new diagnostic reported during a provider call."""
    from .models import Challenge

    previous = challenge.evaluation_module_error
    if not isinstance(previous, str) or not previous:
        return
    # Both diagnostic writers save the report with modified_at, even for
    # identical messages. A later full save also conservatively wins.
    if Challenge.objects.filter(
        pk=challenge.pk,
        evaluation_module_error=previous,
        modified_at=challenge.modified_at,
    ).update(evaluation_module_error=None):
        challenge.evaluation_module_error = None
    else:
        challenge.evaluation_module_error = (
            Challenge.objects.filter(pk=challenge.pk)
            .values_list("evaluation_module_error", flat=True)
            .first()
        )
