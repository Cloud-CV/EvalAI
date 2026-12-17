from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("jobs", "0030_submission_scoring_publish_pending_since"),
    ]

    operations = [
        migrations.CreateModel(
            name="EvaluationLease",
            fields=[
                (
                    "submission",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="+",
                        serialize=False,
                        to="jobs.Submission",
                    ),
                ),
                ("owner", models.UUIDField()),
                ("expires_at", models.DateTimeField()),
                ("dispatch_attempt", models.BigIntegerField(null=True)),
                ("handed_off_for", models.DateTimeField(null=True)),
            ],
        ),
    ]
