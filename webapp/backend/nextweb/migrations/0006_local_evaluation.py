import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("nextweb", "0005_supported_json")]

    operations = [
        migrations.CreateModel(
            name="LocalEvaluation",
            fields=[
                (
                    "challenge",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="local_evaluation",
                        serialize=False,
                        to="challenges.challenge",
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[("lines", "Matching lines")], max_length=16
                    ),
                ),
            ],
        ),
    ]
