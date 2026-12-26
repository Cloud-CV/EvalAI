"""Bootstrap credentials only in the isolated demo DB."""

import os
from secrets import token_urlsafe

from django.contrib.auth.models import User
from django.db import transaction


@transaction.atomic
def secure_demo_admin(destination):
    user = (
        User.objects.select_for_update()
        .filter(username="admin", email="admin@example.com", is_superuser=True)
        .first()
    )
    if not user or not user.check_password("password"):
        return
    # Exclusive creation keeps a previously generated credential across interrupted setup.
    if not destination.exists():
        with os.fdopen(
            os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
            "w",
        ) as handle:
            handle.write(token_urlsafe(32) + "\n")
    secret = destination.read_text().strip()
    if len(secret) < 32 or destination.stat().st_mode & 0o077:
        raise RuntimeError(
            "Refusing to start with an invalid local administrator credential."
        )
    user.set_password(secret)
    user.save(update_fields=["password"])
