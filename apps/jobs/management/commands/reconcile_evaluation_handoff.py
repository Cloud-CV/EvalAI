from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models.functions import Now
from django.utils import timezone
from jobs.models import EvaluationLease, Submission


class Command(BaseCommand):
    help = "Inspect an expired, unconfirmed remote dispatch. No changes by default."

    def add_arguments(self, parser):
        parser.add_argument("submission", type=int)
        parser.add_argument(
            "--confirmed-absent",
            action="store_true",
            help="Mark failed only after the remote operator has ruled out dispatch.",
        )
        parser.add_argument(
            "--started-at", help="Exact start time from the inspection."
        )

    @transaction.atomic
    def handle(self, *args, **options):
        # Use the same lock order as the evaluator. Never send a second job.
        row = (
            Submission.objects.select_for_update()
            .filter(
                pk=options["submission"],
                status=Submission.RUNNING,
                started_at__isnull=False,
            )
            .first()
        )
        if not row or not row.challenge_phase.challenge.remote_evaluation:
            raise CommandError("Expected a running remote evaluation.")
        lease = (
            EvaluationLease.objects.select_for_update()
            .filter(
                pk=row.pk,
                dispatch_attempt=row.evaluation_attempt,
                expires_at__lte=Now(),
                handed_off_for__isnull=True,
            )
            .first()
        )
        if lease is None:
            raise CommandError(
                "No expired, unconfirmed dispatch for this attempt."
            )
        started = row.started_at.isoformat()
        if not options["confirmed_absent"]:
            return f"Unconfirmed remote dispatch. Started at {started}. No changes."
        if options["started_at"] != started:
            raise CommandError(
                "Inspect this attempt and supply its exact start time."
            )

        row.status = Submission.FAILED
        row.completed_at = timezone.now()
        row.save(update_fields=["status", "completed_at", "modified_at"])
        lease.delete()
        return "Marked failed. No job sent. Use the normal resume or rerun flow if needed."
