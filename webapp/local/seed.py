"""Initialize only a brand new isolated database. Never reset existing data."""

import os
from contextlib import redirect_stdout
from pathlib import Path

from allauth.account.models import EmailAddress
from challenges.models import Challenge
from django.contrib.auth.models import User
from django.core.management.color import no_style
from django.db import connection, transaction
from local.bootstrap import secure_demo_admin
from local.fixtures import apply_roster, demo_catalog

from scripts import seed

if connection.settings_dict["NAME"] != "evalai_migration":
    raise RuntimeError("Refusing to seed a non-migration database")
with transaction.atomic():
    # The original seed uses fixed challenge links. PostgreSQL sequences can
    # advance across a rollback, so repair the sequence only on an empty DB.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(6437531)")
    if not User.objects.exists():
        if Challenge.objects.exists() or EmailAddress.objects.exists():
            raise RuntimeError("Refusing to reseed existing application data.")
        with connection.cursor() as cursor:
            for sql in connection.ops.sequence_reset_sql(
                no_style(), [Challenge]
            ):
                cursor.execute(sql)
        # The original sample generator prints the seeded account passwords.
        with open(os.devnull, "w") as sink, redirect_stdout(sink):
            seed.run(10)
            seed.create_user(is_admin=False, username="explorer")
            waiting = seed.create_user(
                is_admin=False, username="review_pending"
            )
        from local.fixtures import apply_samples

        apply_samples()
        from local.fixtures import (
            demo_metrics,
            demo_predictions,
            demo_recipients,
            demo_topics,
        )

        demo_topics()
        demo_recipients(waiting)
        demo_predictions()
        demo_metrics()
secure_demo_admin(Path("/var/lib/nextweb/admin-password"))

apply_roster()
demo_catalog()
