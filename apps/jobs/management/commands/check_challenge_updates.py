from django.core.management.base import BaseCommand, CommandError
from jobs.models import PendingChallengeUpdate


class Command(BaseCommand):
    help = "Check for committed challenge updates before rolling back workers."

    def handle(self, *args, **options):
        if PendingChallengeUpdate.objects.exists():
            raise CommandError(
                "Drain or reconcile pending challenge updates on this release before rollback."
            )
        self.stdout.write(
            "No pending challenge updates. Keep writers stopped during rollback."
        )
