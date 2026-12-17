import os
import re
import time

from challenges.aws_utils import get_worker_image_for_challenge
from challenges.models import Challenge, PendingWorkerRollout, WorkerRecovery
from challenges.worker_rollout import (
    ManagedWorkers,
    RolloutError,
    independently_managed,
)
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from jobs.models import Submission
from jobs.publication import lock_publications_for_rollout
from jobs.scoring_outbox import SCORABLE_STATUSES

ROLLOUT_TIMEOUT = 900


def candidates():
    # Include host testing with an existing worker stack, and approved
    # challenges which may scale from zero when the next submission arrives.
    active = Q(is_disabled=False, end_date__gt=timezone.now()) & (
        Q(approved_by_admin=True)
        | Q(workers__isnull=False)
        | Q(task_def_arn__gt="")
    )
    # Expiry cannot strand an existing hold or accepted scoring work.
    held = Q(pk__in=PendingWorkerRollout.objects.values("challenge_id"))
    return Challenge.objects.filter(active | held).order_by("pk")


def worker_config(challenge):
    return (
        challenge.is_disabled,
        challenge.queue,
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


class Command(BaseCommand):
    help = "Coordinate submission intake with the deployed worker revision."

    def add_arguments(self, parser):
        parser.add_argument(
            "action",
            choices=(
                "prepare",
                "deploy",
                "status",
                "confirm",
                "check-rollback",
            ),
        )
        parser.add_argument("--commit-id", required=True)
        parser.add_argument(
            "--hold-id",
            type=int,
            help="Confirm an independently verified worker using the hold ID from status.",
        )

    def handle(self, *args, **options):
        revision = options["commit_id"]
        if not re.fullmatch(
            "[0-9a-f]{40}", revision
        ) or revision != os.environ.get("EVALAI_GIT_REVISION"):
            raise CommandError(
                "The running image must match the deployment commit."
            )
        action = options["action"]
        if action == "prepare":
            self.prepare(revision)
        elif action == "check-rollback":
            self.check_rollback()
        elif action == "deploy":
            try:
                self.deploy(revision)
            except Exception:
                # SDK errors and task definitions can include sensitive values.
                raise CommandError(
                    "Worker verification failed. Unverified challenges remain paused. Check worker_rollout status."
                ) from None
        elif action == "confirm":
            self.confirm(revision, options["hold_id"])
        else:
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
                elif hold.awaiting_confirmation:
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
        self.stdout.write(
            "No rollout holds or pending scoring. Keep producers stopped during rollback."
        )

    @transaction.atomic
    def prepare(self, revision):
        lock_publications_for_rollout()
        ids = list(
            candidates().select_for_update().values_list("pk", flat=True)
        )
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
            .filter(pk=hold_id, commit_id=revision, awaiting_confirmation=True)
            .first()
        )
        if not hold or not independently_managed(hold.challenge):
            raise CommandError(
                "No matching hold awaiting independent verification."
            )
        hold.delete()
        self.stdout.write("Independent worker confirmation recorded.")

    def deploy(self, revision):
        # Prepared holds prevent new recovery reservations. Check earlier
        # reservations before loading service configuration so a completed
        # recovery cannot leave us using its previous definition.
        recovering = set(
            WorkerRecovery.active().values_list("challenge_id", flat=True)
        )
        holds = list(
            PendingWorkerRollout.objects.select_related("challenge")
            .filter(commit_id=revision)
            .order_by("challenge_id")
        )
        if not holds and candidates().exists():
            raise RolloutError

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
                    self.release(hold, None)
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
                    self.release(hold, target)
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
    def release(self, hold, target):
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
            current.awaiting_confirmation = True
            current.save(update_fields=["awaiting_confirmation"])
            return
        changes = {"task_def_arn": target.definition}
        if challenge.worker_image_url:
            changes["worker_image_url"] = get_worker_image_for_challenge(
                challenge, hold.commit_id
            )
        Challenge.objects.filter(pk=challenge.pk).update(**changes)
        current.delete()
