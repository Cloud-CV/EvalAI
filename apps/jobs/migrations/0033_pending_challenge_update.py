from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [
        (
            "challenges",
            "0138_challengeevaluationcluster_fallback_sync_expires_at",
        ),
        ("jobs", "0032_private_submission_files"),
    ]

    operations = [
        migrations.CreateModel(
            name="PendingChallengeUpdate",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("operation", models.CharField(max_length=32)),
                (
                    "requested_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                (
                    "challenge",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="challenges.Challenge",
                    ),
                ),
            ],
            options={"unique_together": {("challenge", "operation")}},
        )
    ]
