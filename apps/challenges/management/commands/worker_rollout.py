import os
import re
import time

from challenges.aws_utils import get_worker_image_for_challenge
from challenges.models import Challenge, PendingWorkerRollout
from challenges.worker_rollout import (
    ManagedWorkers,
    RolloutError,
    independently_managed,
)
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

ROLLOUT_TIMEOUT = 900


def candidates():
    # Include host testing with an existing worker stack, and approved
    # challenges which may scale from zero when the next submission arrives.
    return Challenge.objects.filter(
        Q(approved_by_admin=True)
        | Q(workers__isnull=False)
        | Q(task_def_arn__gt=""),
        is_disabled=False,
        end_date__gt=timezone.now(),
    ).order_by("pk")


def worker_config(challenge):
    return (
        challenge.queue,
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
            "action", choices=("prepare", "deploy", "status", "confirm")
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
        elif action == "deploy":
            try:
                self.deploy(revision)
            except Exception:
                # SDK errors and task definitions can include sensitive values.
                raise CommandError(
                    "Worker verification failed. Submissions remain paused. Check worker_rollout status."
                ) from None
        elif action == "confirm":
            self.confirm(revision, options["hold_id"])
        else:
            for hold in PendingWorkerRollout.objects.filter(
                commit_id=revision
            ).order_by("challenge_id"):
                state = (
                    "awaiting independent confirmation"
                    if hold.awaiting_confirmation
                    else "pending deployment"
                )
                self.stdout.write(
                    f"Challenge {hold.challenge_id}, hold {hold.pk}, {state}"
                )

    @transaction.atomic
    def prepare(self, revision):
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
        holds = list(
            PendingWorkerRollout.objects.select_related("challenge")
            .filter(
                commit_id=revision, challenge_id__in=candidates().values("pk")
            )
            .order_by("challenge_id")
        )
        if len(holds) != candidates().count():
            raise RolloutError
        managed = [
            hold for hold in holds if not independently_managed(hold.challenge)
        ]
        workers = ManagedWorkers(revision) if managed else None
        targets = {hold.pk: workers.deploy(hold.challenge) for hold in managed}
        deadline = time.monotonic() + ROLLOUT_TIMEOUT
        while targets and not all(
            [workers.ready(target) for target in targets.values()]
        ):
            if time.monotonic() >= deadline:
                raise RolloutError
            time.sleep(10)
        self.release(revision, holds, targets)
        for hold in managed:
            if hold.challenge.task_def_arn:
                try:
                    workers.ecs.deregister_task_definition(
                        taskDefinition=hold.challenge.task_def_arn
                    )
                except Exception:
                    self.stderr.write(
                        "Could not retire a previous worker definition."
                    )
        self.stdout.write(
            f"Verified {len(managed)} managed workers. "
            f"{len(holds) - len(managed)} challenges remain paused for independent confirmation."
        )

    @transaction.atomic
    def release(self, revision, holds, targets):
        # Check the complete cohort again under lock before opening intake.
        current = {ch.pk: ch for ch in candidates().select_for_update()}
        if set(current) != {hold.challenge_id for hold in holds}:
            raise RolloutError
        pending = PendingWorkerRollout.objects.filter(
            commit_id=revision, pk__in=[hold.pk for hold in holds]
        )
        if len(
            list(pending.select_for_update().values_list("pk", flat=True))
        ) != len(holds):
            raise RolloutError
        for hold in holds:
            challenge = current[hold.challenge_id]
            if worker_config(challenge) != worker_config(hold.challenge):
                raise RolloutError
            if hold.pk in targets:
                changes = {"task_def_arn": targets[hold.pk].definition}
                if challenge.worker_image_url:
                    changes["worker_image_url"] = (
                        get_worker_image_for_challenge(challenge, revision)
                    )
                Challenge.objects.filter(pk=challenge.pk).update(**changes)
        pending.filter(pk__in=targets).delete()
        pending.update(awaiting_confirmation=True)
