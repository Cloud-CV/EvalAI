from django.db import migrations

try:
    from django.db.models import JSONField
except ImportError:
    from django.contrib.postgres.fields import JSONField


class Migration(migrations.Migration):
    dependencies = [
        ("nextweb", "0004_auto_20261216_0534"),
    ]

    operations = [
        migrations.AlterField(
            model_name="evaluationrun",
            name="configuration",
            field=JSONField(),
        ),
        migrations.AlterField(
            model_name="evaluationrun",
            name="options",
            field=JSONField(),
        ),
    ]
