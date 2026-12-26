from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        (
            "challenges",
            "0138_challengeevaluationcluster_fallback_sync_expires_at",
        ),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("nextweb", "0002_auto_20261216_0524"),
    ]

    operations = [
        migrations.CreateModel(
            name="Announcement",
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
                ("subject", models.CharField(max_length=150)),
                ("body", models.TextField()),
                ("audience", models.CharField(max_length=16)),
                ("revision", models.CharField(max_length=64)),
                ("teams", models.PositiveIntegerField()),
                ("skipped_teams", models.TextField(default="[]")),
                ("tested", models.DateTimeField(auto_now_add=True)),
                ("confirmed", models.DateTimeField(null=True)),
                (
                    "actor",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "challenge",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="challenges.Challenge",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Delivery",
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
                ("address_digest", models.CharField(max_length=64)),
                (
                    "state",
                    models.CharField(
                        db_index=True, default="queued", max_length=16
                    ),
                ),
                ("processed", models.DateTimeField(null=True)),
                (
                    "announcement",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="deliveries",
                        to="nextweb.Announcement",
                    ),
                ),
                (
                    "recipient",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="delivery",
            constraint=models.UniqueConstraint(
                fields=("announcement", "address_digest"),
                name="nextweb_one_delivery_per_address",
            ),
        ),
    ]
