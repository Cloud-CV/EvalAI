"""Prevent local workers from consuming a production queue."""

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection


def require_local_worker():
    if not (
        settings.TEST
        and getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False)
        and connection.settings_dict["NAME"] == "evalai_migration"
    ):
        raise CommandError("Requires the isolated local database.")
