import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from datetime import timedelta

from challenges.aws_utils import (
    get_worker_image_for_challenge,
    retry_code_upload_starts,
)
from challenges.models import (
    Challenge,
    PendingWorkerRollout,
    PendingWorkerStart,
    VerifiedWorker,
    WorkerDeployment,
    WorkerRecovery,
    active_worker_challenges,
    worker_fingerprint,
)
from challenges.worker_changes import reserve_worker_changes
from challenges.worker_queue import (
    QueueUnavailable,
    queue_fingerprint,
    same_queue_source,
)
from challenges.worker_rollout import (
    ManagedWorkers,
    RolloutError,
    independently_managed,
    worker_config,
)
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from jobs.code_upload_pending import PENDING_STATUSES
from jobs.models import Submission
from jobs.publication import lock_publications_for_rollout
from jobs.scoring_outbox import SCORABLE_STATUSES

ROLLOUT_TIMEOUT = 900
_ROLLOUT_LOCK = int.from_bytes(b"EvalRoll", "big")


@contextmanager
def exclusive_rollout():
    # Separate from the publication lock. Retain command ownership across
    # the short transactions and the intervening ECS requests, without
    # blocking publishers for challenges already verified.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [_ROLLOUT_LOCK])
        if not cursor.fetchone()[0]:
            raise CommandError("Another worker rollout is in progress.")
        try:
            yield
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [_ROLLOUT_LOCK])


def candidates():
    # Expiry cannot strand an existing hold or accepted scoring work.
    active = Q(pk__in=active_worker_challenges().values("pk"))
    held = Q(pk__in=PendingWorkerRollout.objects.values("challenge_id"))
    return Challenge.objects.filter(active | held).order_by("pk")


def reserve_candidates(query):
    # Never wait on a challenge row or an in-flight worker change while
    # holding the exclusive publication lock. Retry the short batch instead.
    try:
        ids = list(
            query.select_for_update(nowait=True).values_list("pk", flat=True)
        )
    except DatabaseError as error:
        if getattr(error.__cause__, "pgcode", None) != "55P03":
            raise
    else:
        if reserve_worker_changes(ids):
            return ids
    raise CommandError(
        "A challenge is being updated. Retry the worker rollout."
    ) from None


def confirmation_fingerprint(challenge, destination):
    return hashlib.sha256(
        json.dumps(worker_config(challenge, destination)).encode()
    ).hexdigest()


def check_host_queues(deployment):
    """Revisit confirmed destinations outside the publication transaction."""
    changed, unavailable = set(), set()
    if not deployment:
        return changed, unavailable
    receipts = (
        deployment.receipts()
        .filter(
            challenge_id__in=active_worker_challenges().values("pk"),
            challenge__use_host_sqs=True,
        )
        .exclude(
            challenge_id__in=PendingWorkerRollout.objects.values(
                "challenge_id"
            )
        )
    )
    for receipt in receipts.select_related("challenge"):
        try:
            if receipt.queue_fingerprint != queue_fingerprint(
                receipt.challenge
            ):
                changed.add(receipt.challenge_id)
        except QueueUnavailable:
            # Keep the receipt. A lookup failure already blocks publication.
            unavailable.add(receipt.challenge_id)
    return changed, unavailable


def awaiting_confirmation(hold):
    if not hold.confirmation_fingerprint:
        return False
    try:
        destination = queue_fingerprint(hold.challenge)
    except QueueUnavailable:
        return False
    return hold.confirmation_fingerprint == confirmation_fingerprint(
        hold.challenge, destination
    )


class Command(BaseCommand):
    help = "Coordinate submission intake with the deployed worker revision."

    def add_arguments(self, parser):
        parser.add_argument(
            "action",
            choices=(
                "prepare",
                "deploy",
                "activate",
                "status",
                "confirm",
                "cancel-start",
                "check-rollback",
            ),
        )
        parser.add_argument("--commit-id")
        parser.add_argument("--challenge-id", type=int)
        parser.add_argument(
            "--disabled-hold-id",
            type=int,
            action="append",
            default=[],
            help="Acknowledge a drained disabled hold for this rollback check only.",
        )
        parser.add_argument(
            "--request-id", help="Suspended start ID shown by status."
        )
        parser.add_argument(
            "--hold-id",
            type=int,
            help="Confirm an independently verified worker using the hold ID from status.",
        )

    def handle(self, *args, **options):
        action = options["action"]
        running = os.environ.get("EVALAI_GIT_REVISION")
        revision = options["commit_id"]
        if action == "check-rollback" and revision is None:
            revision = running
        if (
            not re.fullmatch("[0-9a-f]{40}", revision or "")
            or revision != running
        ):
            raise CommandError(
                "The running image must match the deployment commit."
            )
        if options["disabled_hold_id"] and action != "check-rollback":
            raise CommandError(
                "Disabled hold IDs apply only to check-rollback."
            )
        if action == "status":
            return self.status(revision)
        with exclusive_rollout():
            if action == "check-rollback":
                return self.check_rollback(
                    revision, set(options["disabled_hold_id"])
                )
            if action == "cancel-start":
                return self.cancel_start(
                    revision, options["challenge_id"], options["request_id"]
                )
            self.change(action, revision, options["hold_id"])

    def change(self, action, revision, hold_id):
        if action == "prepare":
            self.prepare(revision)
        elif action in {"deploy", "activate"}:
            foreground = action == "deploy"
            try:
                try:
                    self.deploy(revision, activations_only=not foreground)
                finally:
                    # Preparation and the closing query can fail on an
                    # unrelated lock after individual releases committed.
                    ready = self.retry_starts(revision, foreground)
                if not ready:
                    raise RolloutError
            except Exception:
                # SDK errors and task definitions can include sensitive values.
                raise CommandError(
                    "Worker verification failed. Unverified challenges remain paused. Check worker_rollout status."
                ) from None
        elif action == "confirm":
            self.confirm(revision, hold_id)

    def retry_starts(self, revision, foreground):
        attempted = retry_code_upload_starts(
            revision, timeout=ROLLOUT_TIMEOUT if foreground else None
        )
        if not foreground:
            return True
        pending = PendingWorkerStart.objects.filter(
            challenge__is_disabled=False,
            challenge__approved_by_admin=True,
            challenge__is_docker_based=True,
            challenge__end_date__gt=timezone.now(),
        ).select_related("challenge")
        remaining = {
            start.challenge_id
            for start in pending
            if not independently_managed(start.challenge)
        }
        if remaining:
            self.stdout.write(
                "Pending managed starts — "
                f"attempted {len(remaining & attempted)}, "
                f"not attempted {len(remaining - attempted)}."
            )
        return not remaining

    def status(self, revision):
        for start in PendingWorkerStart.objects.select_related(
            "challenge"
        ).order_by("pk"):
            message = f"Challenge {start.pk}, waiting for service start"
            if self.suspended(start.challenge):
                message += f", suspended request {start.request_id}"
            self.stdout.write(message)
        deployment = WorkerDeployment.latest()
        if deployment:
            changed, unavailable = check_host_queues(deployment)
            for pk in sorted(changed):
                self.stdout.write(
                    f"Challenge {pk}, queue destination changed. Run deploy."
                )
            for pk in sorted(unavailable):
                self.stdout.write(
                    f"Challenge {pk}, queue lookup unavailable. Retry verification."
                )
            activated = deployment.unverified().exclude(
                pk__in=PendingWorkerRollout.objects.values("challenge_id")
            )
            for pk in activated.order_by("pk").values_list("pk", flat=True):
                self.stdout.write(
                    f"Challenge {pk}, activation awaiting deployment"
                )
        recovering = set(
            WorkerRecovery.active().values_list("challenge_id", flat=True)
        )
        for hold in PendingWorkerRollout.objects.select_related(
            "challenge"
        ).order_by("challenge_id"):
            if hold.commit_id != revision:
                state = "different revision, prepare again"
            elif hold.challenge.is_disabled:
                state = "disabled, verify after reactivation"
            elif hold.challenge_id in recovering:
                state = "waiting for memory recovery"
            elif awaiting_confirmation(hold):
                state = "awaiting independent confirmation"
            else:
                state = "pending deployment"
            self.stdout.write(
                f"Challenge {hold.challenge_id}, hold {hold.pk}, {state}"
            )

    @staticmethod
    def suspended(challenge):
        return (
            challenge.is_disabled
            or not challenge.end_date
            or challenge.end_date <= timezone.now()
        )

    @transaction.atomic
    def cancel_start(self, revision, challenge_id, request_id):
        """Abandon only one suspended, unprovisioned service before rollback."""
        latest = WorkerDeployment.latest()
        if not latest or latest.commit_id != revision:
            raise CommandError("Check the current worker deployment revision.")
        if not challenge_id or not request_id:
            raise CommandError(
                "Specify --challenge-id and --request-id from status."
            )
        challenge = (
            Challenge.objects.select_for_update()
            .filter(pk=challenge_id)
            .first()
        )
        if challenge is None or not reserve_worker_changes([challenge_id]):
            raise CommandError("Challenge missing or worker busy.")
        start = (
            PendingWorkerStart.objects.select_for_update()
            .filter(pk=challenge_id)
            .first()
        )
        if not start or str(start.request_id) != request_id:
            raise CommandError(
                "Start request changed. Check worker_rollout status."
            )
        if (
            not self.suspended(challenge)
            or not challenge.is_docker_based
            or independently_managed(challenge)
            or challenge.workers is not None
            or not challenge.queue
            or WorkerRecovery.objects.filter(challenge=challenge)
            .filter(
                Q(expires_at__gt=timezone.now()) | ~Q(proposed_task_def_arn="")
            )
            .exists()
        ):
            raise CommandError(
                "Reconcile the worker before cancelling this start."
            )
        # A new service can take time to appear after a lost create response.
        if (
            start.create_fingerprint
            and start.last_attempt > timezone.now() - timedelta(minutes=5)
        ):
            raise CommandError(
                "Start attempt too recent. Retry after five minutes."
            )
        try:
            absent = ManagedWorkers(revision).start_absent(challenge, start)
        except Exception:
            absent = False
        if not absent:
            raise CommandError(
                "Service or task absence unconfirmed. Keep the start pending."
            )
        start.delete()
        self.stdout.write(
            f"Cancelled suspended start for challenge {challenge_id}."
        )

    def check_disabled_holds(self, revision, acknowledged):
        # Do not release a hold, create a receipt or change eligibility.
        # A subsequent check must explicitly acknowledge the same IDs.
        holds = PendingWorkerRollout.objects.all()
        if holds.exclude(pk__in=acknowledged).exists():
            raise CommandError(
                "Verify workers or identify each disabled hold first."
            )
        if not acknowledged:
            return
        ids = reserve_candidates(
            Challenge.objects.filter(
                is_disabled=True,
                pk__in=holds.filter(
                    commit_id=revision, pk__in=acknowledged
                ).values("challenge_id"),
            ).order_by("pk")
        )
        if len(ids) != len(acknowledged):
            raise CommandError("A hold changed or its challenge is enabled.")
        if (
            WorkerRecovery.objects.filter(challenge_id__in=ids)
            .exclude(proposed_task_def_arn="")
            .exists()
        ):
            raise CommandError("Reconcile outstanding worker recovery first.")
        if Submission.objects.filter(
            challenge_phase__challenge_id__in=ids,
            status__in=(*PENDING_STATUSES, Submission.SUBMITTING),
        ).exists():
            raise CommandError(
                "Drain outstanding work on disabled challenges first."
            )

    @transaction.atomic
    def check_rollback(self, revision, acknowledged):
        # A snapshot for a quiesced deployment. Old beat processes cannot
        # see holds and would replay deferred submissions as soon as they start.
        lock_publications_for_rollout()
        if PendingWorkerStart.objects.exists():
            raise CommandError("Reconcile pending worker starts first.")
        self.check_disabled_holds(revision, acknowledged)
        if WorkerRecovery.active().exists():
            raise CommandError("Wait for worker recovery to finish first.")
        if Submission.objects.filter(
            status__in=SCORABLE_STATUSES,
            scoring_publish_pending_since__isnull=False,
        ).exists():
            raise CommandError(
                "Drain pending scoring before reverting Celery."
            )
        latest = WorkerDeployment.latest()
        if (acknowledged and not latest) or (
            latest and latest.commit_id != revision
        ):
            raise CommandError(
                "The latest worker deployment has a different revision."
            )
        if latest and (latest.checking or latest.unverified().exists()):
            raise CommandError("Finish worker verification before rollback.")
        self.stdout.write(
            f"Rollback checks passed. Retained {len(acknowledged)} disabled holds. Keep producers stopped during rollback."
        )

    @transaction.atomic
    def prepare(self, revision):
        lock_publications_for_rollout()
        WorkerDeployment.objects.filter(checking=True).update(checking=False)
        WorkerDeployment.objects.create(commit_id=revision)
        ids = reserve_candidates(candidates())
        # Replace holds even on a retry of the same SHA. A stale process
        # cannot release a later deployment's hold by challenge ID.
        PendingWorkerRollout.objects.filter(challenge_id__in=ids).delete()
        PendingWorkerRollout.objects.bulk_create(
            [
                PendingWorkerRollout(challenge_id=pk, commit_id=revision)
                for pk in ids
            ]
        )
        self.stdout.write(f"Paused submissions for {len(ids)} challenges.")

    def confirm(self, revision, hold_id):
        snapshot = (
            PendingWorkerRollout.objects.select_related("challenge")
            .filter(pk=hold_id, commit_id=revision)
            .first()
        )
        if not snapshot or not snapshot.confirmation_fingerprint:
            raise CommandError(
                "No matching hold awaiting independent verification."
            )
        try:
            destination = queue_fingerprint(snapshot.challenge)
        except QueueUnavailable as exc:
            raise CommandError(str(exc)) from None
        self.record_confirmation(
            revision, hold_id, snapshot.challenge, destination
        )

    @transaction.atomic
    def record_confirmation(self, revision, hold_id, snapshot, destination):
        hold = (
            PendingWorkerRollout.objects.select_related("challenge")
            .select_for_update()
            .filter(pk=hold_id, commit_id=revision)
            .first()
        )
        if (
            not hold
            or hold.challenge.is_disabled
            or not same_queue_source(snapshot, hold.challenge)
            or not independently_managed(hold.challenge)
            or hold.confirmation_fingerprint
            != confirmation_fingerprint(hold.challenge, destination)
        ):
            raise CommandError(
                "No matching hold awaiting independent verification."
            )
        deployment = WorkerDeployment.latest()
        if not deployment or deployment.commit_id != revision:
            raise CommandError("The deployment was superseded.")
        VerifiedWorker.objects.update_or_create(
            challenge_id=hold.challenge_id,
            defaults={
                "deployment": deployment,
                "images": {},
                "fingerprint": worker_fingerprint(hold.challenge_id),
                "queue_fingerprint": destination,
            },
        )
        hold.delete()
        self.stdout.write("Independent worker confirmation recorded.")

    @transaction.atomic
    def reconcile(
        self,
        revision,
        *,
        finishing=None,
        failed=False,
        changed_queues=(),
        seen_holds=(),
    ):
        # The closing pass creates holds for activations during polling.
        # Only services without a receipt for this preparation need a retry.
        lock_publications_for_rollout()
        deployment = (
            WorkerDeployment.objects.select_for_update()
            .order_by("-pk")
            .first()
        )
        if (
            not deployment
            or deployment.commit_id != revision
            or (finishing and deployment.pk != finishing.pk)
        ):
            raise RolloutError
        unverified = deployment.unverified()
        if changed_queues:
            unverified = unverified | active_worker_challenges().filter(
                pk__in=changed_queues
            )
        late = 0
        if finishing is None:
            # A foreground deployment owns any earlier outbox holds too.
            PendingWorkerRollout.objects.filter(
                commit_id=revision, activation_pending=True
            ).update(activation_pending=False)
        else:
            # A scoring retry can already have inserted a hold for an
            # activation after the deploy snapshot. Count that hold too.
            # Independent workers can rotate their own confirmation ID
            # during this pass. They already have an inspected fingerprint.
            late = (
                PendingWorkerRollout.objects.filter(
                    commit_id=revision, confirmation_fingerprint=""
                )
                .exclude(pk__in=seen_holds)
                .count()
            )
        missing = reserve_candidates(
            unverified.exclude(
                pk__in=PendingWorkerRollout.objects.values("challenge_id")
            ).order_by("pk")
        )
        PendingWorkerRollout.objects.bulk_create(
            [
                PendingWorkerRollout(challenge_id=pk, commit_id=revision)
                for pk in missing
            ]
        )
        outstanding = late + len(missing)
        deployment.checking = not finishing or failed or bool(outstanding)
        deployment.save(update_fields=["checking"])
        return deployment, outstanding

    @transaction.atomic
    def prepare_activations(self, revision):
        # The scheduler may discover new workers only after a successful
        # deployment. Never retry failed holds, replace a current receipt
        # after configuration drift, or take over an operator's rollout.
        deployment = WorkerDeployment.latest()
        if (
            not deployment
            or deployment.checking
            or deployment.commit_id != revision
        ):
            return None, []
        new = (
            active_worker_challenges()
            .exclude(
                pk__in=PendingWorkerRollout.objects.exclude(
                    activation_pending=True, commit_id=revision
                ).values("challenge_id")
            )
            .exclude(
                pk__in=VerifiedWorker.objects.filter(
                    deployment=deployment
                ).values("challenge_id")
            )
            .order_by("pk")[:10]
        )
        if not new.exists():
            return deployment, []
        lock_publications_for_rollout()
        ids = reserve_candidates(new)
        existing = set(
            PendingWorkerRollout.objects.filter(
                challenge_id__in=ids
            ).values_list("challenge_id", flat=True)
        )
        PendingWorkerRollout.objects.bulk_create(
            [
                PendingWorkerRollout(
                    challenge_id=pk,
                    commit_id=revision,
                    activation_pending=True,
                )
                for pk in ids
                if pk not in existing
            ]
        )
        return deployment, ids

    def deploy(self, revision, *, activations_only=False):
        pending = PendingWorkerRollout.objects.filter(commit_id=revision)
        failed = 0
        if activations_only:
            deployment, activated = self.prepare_activations(revision)
            if not activated:
                return
            pending = pending.filter(challenge_id__in=activated)
        else:
            latest = WorkerDeployment.latest()
            if not latest or latest.commit_id != revision:
                raise RolloutError
            changed, unavailable = check_host_queues(latest)
            deployment, _ = self.reconcile(revision, changed_queues=changed)
            failed = len(unavailable)
        # Prepared holds prevent new recovery reservations. Check earlier
        # reservations before loading service configuration so a completed
        # recovery cannot leave us using its previous definition.
        recovering = set(
            WorkerRecovery.active().values_list("challenge_id", flat=True)
        )
        holds = list(
            pending.select_related("challenge").order_by("challenge_id")
        )

        workers = None
        targets = {}
        external = disabled = verified = 0
        for hold in holds:
            # Claim just before the first attempt. A crash earlier in the
            # batch must not strand later, unattempted automatic holds.
            if (
                hold.activation_pending
                and not PendingWorkerRollout.objects.filter(
                    pk=hold.pk, activation_pending=True, commit_id=revision
                ).update(activation_pending=False)
            ):
                failed += 1
                continue
            # A disabled service must not be restarted. Keep its hold for
            # verification if it is ever re-enabled.
            if hold.challenge.is_disabled:
                disabled += 1
                continue
            if hold.challenge_id in recovering:
                failed += 1
                continue
            try:
                if independently_managed(hold.challenge):
                    self.release(hold, None, deployment)
                    external += 1
                else:
                    if not WorkerRecovery.reconcile(
                        hold.challenge, hold_id=hold.pk
                    ):
                        raise RolloutError
                    if workers is None:
                        workers = ManagedWorkers(revision)
                    targets[hold] = workers.deploy(hold.challenge)
            except Exception:
                # Do not print SDK diagnostics, service details or exceptions.
                failed += 1

        deadline = time.monotonic() + ROLLOUT_TIMEOUT
        while targets:
            for hold, target in list(targets.items()):
                try:
                    if not workers.ready(target):
                        continue
                    self.release(hold, target, deployment, workers)
                except Exception:
                    failed += 1
                else:
                    verified += 1
                    self.retire_previous_definition(workers, hold.challenge)
                del targets[hold]
            if targets:
                if time.monotonic() >= deadline:
                    failed += len(targets)
                    break
                time.sleep(10)

        if not activations_only:
            _, activated = self.reconcile(
                revision,
                finishing=deployment,
                failed=bool(failed),
                seen_holds=[hold.pk for hold in holds],
            )
            failed += activated
        self.stdout.write(
            f"Verified {verified} managed workers. Remaining holds by reason — "
            f"independent confirmation {external}, disabled {disabled}, failed {failed}."
        )
        if failed:
            raise RolloutError

    def retire_previous_definition(self, workers, challenge):
        if challenge.task_def_arn:
            try:
                workers.ecs.deregister_task_definition(
                    taskDefinition=challenge.task_def_arn
                )
            except Exception:
                self.stderr.write(
                    "Could not retire a previous worker definition."
                )

    def release(self, hold, target, deployment, workers=None):
        destination = queue_fingerprint(hold.challenge)
        self.record_release(hold, target, deployment, workers, destination)

    @transaction.atomic
    def record_release(self, hold, target, deployment, workers, destination):
        # Lock in the same order as prepare. A newer deployment or a host
        # changing this service cannot invalidate unrelated verified workers.
        challenge = Challenge.objects.select_for_update().get(
            pk=hold.challenge_id
        )
        current = PendingWorkerRollout.objects.select_for_update().get(
            pk=hold.pk,
            challenge_id=hold.challenge_id,
            commit_id=hold.commit_id,
        )
        if not same_queue_source(hold.challenge, challenge) or worker_config(
            challenge, destination
        ) != worker_config(hold.challenge, destination):
            raise RolloutError
        if target is None:
            fingerprint = confirmation_fingerprint(challenge, destination)
            if (
                current.confirmation_fingerprint
                and current.confirmation_fingerprint != fingerprint
            ):
                # An operator may still have the old hold ID. Never reuse it
                # when presenting a different configuration for approval.
                current.delete()
                PendingWorkerRollout.objects.create(
                    challenge=challenge,
                    commit_id=hold.commit_id,
                    confirmation_fingerprint=fingerprint,
                )
            else:
                current.confirmation_fingerprint = fingerprint
                current.save(update_fields=["confirmation_fingerprint"])
            return
        if not workers.matches(challenge, target):
            raise RolloutError
        changes = {"task_def_arn": target.definition}
        if target.dormant is True:
            # A missing service with a previous zero count needs creation.
            changes["workers"] = None
        if challenge.worker_image_url:
            changes["worker_image_url"] = get_worker_image_for_challenge(
                challenge, hold.commit_id
            )
        Challenge.objects.filter(pk=challenge.pk).update(**changes)
        images = {
            value.split("@")[0]: value for value in target.images.values()
        }
        VerifiedWorker.objects.update_or_create(
            challenge_id=hold.challenge_id,
            defaults={
                "deployment": deployment,
                "images": images,
                "fingerprint": worker_fingerprint(hold.challenge_id),
                "queue_fingerprint": destination,
            },
        )
        current.delete()
