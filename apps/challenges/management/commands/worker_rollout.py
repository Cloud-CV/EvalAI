import hashlib
import json
import os
import re
import time
from contextlib import contextmanager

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
from challenges.worker_rollout import (
    ManagedWorkers,
    RolloutError,
    independently_managed,
)
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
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


def worker_config(challenge):
    return (
        challenge.is_disabled,
        challenge.workers,
        challenge.ec2_instance_id,
        challenge.queue,
        challenge.use_host_sqs,
        challenge.queue_aws_region if challenge.use_host_sqs else None,
        challenge.ephemeral_storage,
        challenge.worker_memory,
        challenge.worker_cpu_cores,
        challenge.task_def_arn,
        challenge.uses_ec2_worker,
        challenge.remote_evaluation,
        challenge.worker_image_url,
        challenge.worker_python_version,
        challenge.is_docker_based,
        challenge.is_static_dataset_code_upload,
    )


def confirmation_fingerprint(challenge):
    return hashlib.sha256(
        json.dumps(worker_config(challenge)).encode()
    ).hexdigest()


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
                "check-rollback",
            ),
        )
        parser.add_argument("--commit-id")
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
        if action == "status":
            return self.status(revision)
        with exclusive_rollout():
            self.change(action, revision, options["hold_id"])

    def change(self, action, revision, hold_id):
        if action == "prepare":
            self.prepare(revision)
        elif action == "check-rollback":
            self.check_rollback()
        elif action in {"deploy", "activate"}:
            try:
                self.deploy(revision, activations_only=action == "activate")
            except Exception:
                # SDK errors and task definitions can include sensitive values.
                raise CommandError(
                    "Worker verification failed. Unverified challenges remain paused. Check worker_rollout status."
                ) from None
        elif action == "confirm":
            self.confirm(revision, hold_id)

    def status(self, revision):
        for pk in PendingWorkerStart.objects.order_by("pk").values_list(
            "pk", flat=True
        ):
            self.stdout.write(f"Challenge {pk}, waiting for service start")
        deployment = WorkerDeployment.latest()
        if deployment:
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
            elif hold.confirmation_fingerprint == confirmation_fingerprint(
                hold.challenge
            ):
                state = "awaiting independent confirmation"
            else:
                state = "pending deployment"
            self.stdout.write(
                f"Challenge {hold.challenge_id}, hold {hold.pk}, {state}"
            )

    @transaction.atomic
    def check_rollback(self):
        # A snapshot for a quiesced deployment. Old beat processes cannot
        # see holds and would replay deferred submissions as soon as they start.
        lock_publications_for_rollout()
        if PendingWorkerStart.objects.exists():
            raise CommandError("Reconcile pending worker starts first.")
        if PendingWorkerRollout.objects.exists():
            raise CommandError(
                "Verify workers and clear all rollout holds first."
            )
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
        if latest and (latest.checking or latest.unverified().exists()):
            raise CommandError("Finish worker verification before rollback.")
        self.stdout.write(
            "No rollout holds or pending scoring. Keep producers stopped during rollback."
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

    @transaction.atomic
    def confirm(self, revision, hold_id):
        hold = (
            PendingWorkerRollout.objects.select_related("challenge")
            .select_for_update()
            .filter(pk=hold_id, commit_id=revision)
            .first()
        )
        if (
            not hold
            or hold.challenge.is_disabled
            or not independently_managed(hold.challenge)
            or hold.confirmation_fingerprint
            != confirmation_fingerprint(hold.challenge)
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
            },
        )
        hold.delete()
        self.stdout.write("Independent worker confirmation recorded.")

    @transaction.atomic
    def reconcile(self, revision, *, finishing=None, failed=False):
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
        missing = reserve_candidates(
            deployment.unverified()
            .exclude(
                pk__in=PendingWorkerRollout.objects.values("challenge_id")
            )
            .order_by("pk")
        )
        PendingWorkerRollout.objects.bulk_create(
            [
                PendingWorkerRollout(challenge_id=pk, commit_id=revision)
                for pk in missing
            ]
        )
        deployment.checking = not finishing or failed or bool(missing)
        deployment.save(update_fields=["checking"])
        return deployment, len(missing)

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
                pk__in=PendingWorkerRollout.objects.values("challenge_id")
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
        PendingWorkerRollout.objects.bulk_create(
            [
                PendingWorkerRollout(challenge_id=pk, commit_id=revision)
                for pk in ids
            ]
        )
        return deployment, ids

    def deploy(self, revision, *, activations_only=False):
        pending = PendingWorkerRollout.objects.filter(commit_id=revision)
        if activations_only:
            deployment, activated = self.prepare_activations(revision)
            if not activated:
                retry_code_upload_starts(revision)
                return
            pending = pending.filter(challenge_id__in=activated)
        else:
            deployment, _ = self.reconcile(revision)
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
        failed = external = disabled = verified = 0
        for hold in holds:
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
                revision, finishing=deployment, failed=bool(failed)
            )
            failed += activated
        # A failed hold must not strand an unrelated, verified start.
        retry_code_upload_starts(revision)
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

    @transaction.atomic
    def release(self, hold, target, deployment, workers=None):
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
        if worker_config(challenge) != worker_config(hold.challenge):
            raise RolloutError
        if target is None:
            fingerprint = confirmation_fingerprint(challenge)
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
            },
        )
        current.delete()
