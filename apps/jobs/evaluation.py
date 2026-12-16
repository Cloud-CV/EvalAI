"""Coordinate local SQS deliveries without holding a long database transaction."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from challenges.models import Challenge
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.db.models.functions import Now

from .code_upload_pending import awaiting_scoring_filter
from .models import EvaluationLease, Submission

LEASE_DURATION = timedelta(minutes=2)
RENEW_INTERVAL = 20
# Stop the child before another worker can take over, even if a heartbeat
# query stalls. Measure from before sending the query, never from its reply.
LOCAL_TIMEOUT = LEASE_DURATION.total_seconds() - RENEW_INTERVAL
_current = ContextVar("evaluation_owner", default=None)
logger = logging.getLogger(__name__)


class EvaluationOwnershipLost(Exception):
    """A late worker must not write results for a replacement evaluation."""


def _at_capacity(challenge, submission_pk):
    # A live claim reserves its slot while preparing inputs. A dispatched
    # remote job keeps it until a result arrives, even after the lease ends.
    live = EvaluationLease.objects.filter(
        Q(expires_at__gt=Now())
        | Q(
            dispatch_attempt__isnull=False,
            submission__status=Submission.RUNNING,
        )
    )
    occupied = Q(pk__in=live.values("pk"))
    if (
        challenge.is_docker_based
        or challenge.is_static_dataset_code_upload
        or challenge.remote_evaluation
    ):
        # External jobs can be running without ever acquiring a local lease.
        occupied |= (
            Q(status=Submission.RUNNING)
            & ~Q(pk__in=EvaluationLease.objects.values("pk"))
            & ~awaiting_scoring_filter(challenge)
        )
    running = Submission.objects.filter(
        occupied, challenge_phase__challenge_id=challenge.pk
    ).exclude(pk=submission_pk)
    return running.count() >= challenge.max_concurrent_submission_evaluation


class _Claim:
    def __init__(self, pk):
        self.pk = pk
        self.owner = uuid4()
        self.deadline = monotonic() + LOCAL_TIMEOUT
        self.lost = Event()

    def owned(self):
        return EvaluationLease.objects.filter(
            submission_id=self.pk,
            owner=self.owner,
            handed_off_for__isnull=True,
        )

    @transaction.atomic
    def acquire(self, limited_challenge_id):
        # Reserve a slot and claim the delivery in the same short transaction.
        # Serializing by challenge prevents two idle workers taking the last slot.
        challenge = None
        if limited_challenge_id is not None:
            challenge = (
                Challenge.objects.select_for_update()
                .values_list(
                    "pk",
                    "max_concurrent_submission_evaluation",
                    "is_docker_based",
                    "is_static_dataset_code_upload",
                    "remote_evaluation",
                    named=True,
                )
                .get(pk=limited_challenge_id)
            )
        # The submission row serializes competing first deliveries.
        submission = (
            Submission.objects.select_for_update()
            .filter(pk=self.pk)
            .only("status", "rerun_resumed_at", "challenge_phase_id")
            .first()
        )
        if submission is None:
            return None
        if submission.status in (
            Submission.CANCELLED,
            Submission.ARCHIVED,
            Submission.FINISHED,
            Submission.FAILED,
            Submission.PARTIALLY_EVALUATED,
        ):
            return None
        if (
            challenge
            and submission.challenge_phase.challenge_id != challenge.pk
        ):
            # A compatible worker still needs this shared-queue delivery.
            return False
        lease = EvaluationLease.objects.filter(pk=self.pk)
        if (
            submission.status == Submission.RUNNING
            and lease.filter(
                dispatch_attempt=submission.evaluation_attempt
            ).exists()
        ):
            if lease.filter(handed_off_for__isnull=False).exists():
                return None
            if lease.filter(expires_at__lte=Now()).exists():
                logger.warning(
                    "Check remote dispatch for submission %s before retrying",
                    self.pk,
                )
            return False
        if challenge and _at_capacity(challenge, self.pk):
            return False
        fields = {"owner": self.owner, "expires_at": Now() + LEASE_DURATION}
        _, created = EvaluationLease.objects.get_or_create(
            submission_id=self.pk, defaults=fields
        )
        if created:
            return True
        return bool(
            lease.filter(expires_at__lte=Now()).update(
                **fields, dispatch_attempt=None, handed_off_for=None
            )
        )

    def renew(self):
        start = monotonic()
        # Cancellation stops the scorer via its polling loop. Keep the slot
        # reserved until the coordinator has reaped the child and exits.
        cancelled = Submission.objects.filter(
            pk=self.pk, status=Submission.CANCELLED
        )
        if (
            self.lost.is_set()
            or start >= self.deadline
            or not self.owned()
            .filter(expires_at__gt=Now())
            .exclude(submission_id__in=cancelled.values("pk"))
            .update(expires_at=Now() + LEASE_DURATION)
        ):
            self.lost.set()
            return False
        self.deadline = start + LOCAL_TIMEOUT
        return not self.lost.is_set() and monotonic() < self.deadline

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
    return claim is None or (
        not claim.lost.is_set() and monotonic() < claim.deadline
    )


def check_evaluation_owner():
    claim = _current.get()
    if claim is not None and not claim.renew():
        raise EvaluationOwnershipLost


@transaction.atomic
def begin_remote_handoff(submission):
    """Keep an ambiguous external call out of automatic replay after a crash."""
    claim = _current.get()
    if claim is None:
        return
    current = Submission.objects.select_for_update().filter(
        pk=claim.pk,
        status=Submission.RUNNING,
        started_at=submission.started_at,
        rerun_resumed_at=submission.rerun_resumed_at,
    )
    if not current.exists() or not claim.owned().filter(
        expires_at__gt=Now(), dispatch_attempt__isnull=True
    ).update(dispatch_attempt=submission.evaluation_attempt):
        raise EvaluationOwnershipLost


def record_remote_handoff(started_at):
    claim = _current.get()
    if claim is not None and not claim.owned().filter(
        expires_at__gt=Now(), dispatch_attempt__isnull=False
    ).update(handed_off_for=started_at, expires_at=Now()):
        raise EvaluationOwnershipLost


@contextmanager
def evaluation_lock(submission_pk, *, limited_challenge_id=None):
    """Yield None to acknowledge without work, False if busy, True if owned."""
    claim = _Claim(submission_pk)
    acquired = claim.acquire(limited_challenge_id)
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
        claim.owned().filter(dispatch_attempt__isnull=True).delete()
        claim.owned().filter(dispatch_attempt__isnull=False).update(
            expires_at=Now()
        )
