"""Coordinate local SQS deliveries without holding a long database transaction."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from django.db import DatabaseError, connection, transaction
from django.db.models.functions import Now

from .models import EvaluationLease, Submission

LEASE_DURATION = timedelta(minutes=2)
RENEW_INTERVAL = 20
# Stop the child before another worker can take over, even if a heartbeat
# query stalls. Measure from before sending the query, never from its reply.
LOCAL_TIMEOUT = LEASE_DURATION.total_seconds() - RENEW_INTERVAL
_current = ContextVar("evaluation_owner", default=None)


class EvaluationOwnershipLost(Exception):
    """A late worker must not write results for a replacement evaluation."""


class _Claim:
    def __init__(self, pk):
        self.pk = pk
        self.owner = uuid4()
        self.deadline = monotonic() + LOCAL_TIMEOUT

    def owned(self):
        return EvaluationLease.objects.filter(
            submission_id=self.pk,
            owner=self.owner,
            handed_off_for__isnull=True,
        )

    @transaction.atomic
    def acquire(self):
        # The submission row serializes competing first deliveries.
        submission = (
            Submission.objects.select_for_update()
            .filter(pk=self.pk)
            .values("status", "started_at")
            .first()
        )
        if submission is None:
            return None
        lease = EvaluationLease.objects.filter(pk=self.pk)
        if (
            submission["status"] == Submission.RUNNING
            and submission["started_at"] is not None
            and lease.filter(handed_off_for=submission["started_at"]).exists()
        ):
            return None
        fields = {"owner": self.owner, "expires_at": Now() + LEASE_DURATION}
        _, created = EvaluationLease.objects.get_or_create(
            submission_id=self.pk, defaults=fields
        )
        if created:
            return True
        return bool(
            lease.filter(expires_at__lte=Now()).update(
                **fields, handed_off_for=None
            )
        )

    def renew(self):
        start = monotonic()
        if start >= self.deadline or not self.owned().filter(
            expires_at__gt=Now()
        ).update(expires_at=Now() + LEASE_DURATION):
            self.deadline = 0
            return False
        self.deadline = start + LOCAL_TIMEOUT
        return monotonic() < self.deadline

    def heartbeat(self, stop):
        # This thread has an independent Django connection. A transient
        # disconnect can be retried without reviving an expired claim.
        try:
            while not stop.wait(RENEW_INTERVAL):
                try:
                    if not self.renew():
                        return
                except DatabaseError:
                    connection.close()
        finally:
            connection.close()


def evaluation_is_current():
    """Nonblocking check for the scorer's process and pipe polling loops."""
    claim = _current.get()
    return claim is None or monotonic() < claim.deadline


def check_evaluation_owner():
    claim = _current.get()
    if claim is not None and not claim.renew():
        raise EvaluationOwnershipLost


def record_remote_handoff(started_at):
    claim = _current.get()
    if claim is not None and not claim.owned().filter(
        expires_at__gt=Now()
    ).update(handed_off_for=started_at, expires_at=Now()):
        raise EvaluationOwnershipLost


@contextmanager
def evaluation_lock(submission_pk):
    """Yield None to acknowledge without work, False if busy, True if owned."""
    claim = _Claim(submission_pk)
    acquired = claim.acquire()
    if not acquired:
        yield acquired
        return

    stop = Event()
    heartbeat = Thread(target=claim.heartbeat, args=(stop,), daemon=True)
    token = _current.set(claim)
    try:
        heartbeat.start()
        yield True
    finally:
        stop.set()
        _current.reset(token)
        if heartbeat.is_alive():
            heartbeat.join(timeout=1)
        # Never release a successor's claim or a recorded remote handoff.
        claim.owned().delete()
