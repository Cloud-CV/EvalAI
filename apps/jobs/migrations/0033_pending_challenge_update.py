import uuid

import django.contrib.postgres.fields
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError
import django.db.models.deletion
import django.utils.timezone


def require_drained_updates(apps, schema_editor):
    pending = apps.get_model("jobs", "PendingChallengeUpdate")
    submissions = apps.get_model("jobs", "Submission")
    if (
        submissions.objects.using(schema_editor.connection.alias)
        .filter(status="submitting")
        .exists()
    ):
        raise IrreversibleError(
            "Drain multipart reservations before rolling back."
        )
    if pending.objects.using(schema_editor.connection.alias).exists():
        raise IrreversibleError(
            "Reconcile pending challenge updates before removing the queue."
        )


class Migration(migrations.Migration):
    dependencies = [
        (
            "challenges",
            "0138_challengeevaluationcluster_fallback_sync_expires_at",
        ),
        ("jobs", "0032_private_submission_files"),
    ]

    operations = [
        migrations.AddField(
            model_name="submission",
            name="multipart_completed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="submission",
            name="multipart_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="submission",
            name="multipart_upload_marker",
            field=models.UUIDField(null=True, editable=False),
        ),
        migrations.AddField(
            model_name="submission",
            name="multipart_manifest",
            field=models.CharField(max_length=64, null=True, editable=False),
        ),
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
                    "scale_request",
                    django.contrib.postgres.fields.JSONField(
                        default=dict, editable=False
                    ),
                ),
                (
                    "retiring_task_definitions",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.TextField(),
                        default=list,
                        editable=False,
                        size=None,
                    ),
                ),
                (
                    "previous_error_digest",
                    models.CharField(
                        max_length=64, default="", editable=False
                    ),
                ),
                (
                    "request_id",
                    models.UUIDField(default=uuid.uuid4, editable=False),
                ),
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
        ),
        migrations.RunPython(
            migrations.RunPython.noop, require_drained_updates
        ),
    ]
