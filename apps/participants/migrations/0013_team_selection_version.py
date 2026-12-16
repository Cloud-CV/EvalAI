from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        (
            "challenges",
            "0138_challengeevaluationcluster_fallback_sync_expires_at",
        ),
        ("participants", "0012_remove_docker_repository_uri_from_team"),
    ]

    operations = [
        migrations.CreateModel(
            name="TeamSelectionVersion",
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
                ("version", models.BigIntegerField(default=0)),
                (
                    "phase",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="challenges.ChallengePhase",
                    ),
                ),
                (
                    "team",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="participants.ParticipantTeam",
                    ),
                ),
            ],
            options={
                "unique_together": {("team", "phase")},
            },
        ),
    ]
