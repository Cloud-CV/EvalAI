"""Prepare addresses for a release that stores them in lower case.

The old database could hold one address twice, such as Reader@example.org and
reader@example.org. The update to supported sign-in packages stops on those. Safe
to run again. It prints how many it changed, and never an address.
"""

from django.core.management.base import BaseCommand
from django.db import connection, transaction

# Twice in one account: keep the main one.
SAME_ACCOUNT = """
    SELECT id FROM (
        SELECT id, row_number() OVER (
            PARTITION BY user_id, lower(email)
            ORDER BY "primary" DESC, verified DESC, id
        ) AS place
        FROM account_emailaddress
    ) AS ranked WHERE place > 1
"""
# Verified in several accounts: only the one used last stays verified. The others
# are kept, and have to verify their address again.
SEVERAL_ACCOUNTS = """
    SELECT id FROM (
        SELECT address.id, row_number() OVER (
            PARTITION BY lower(address.email)
            ORDER BY owner.is_active DESC, owner.last_login DESC NULLS LAST,
                address.id
        ) AS place
        FROM account_emailaddress AS address
        JOIN auth_user AS owner ON owner.id = address.user_id
        WHERE address.verified
    ) AS ranked WHERE place > 1
"""


class Command(BaseCommand):
    help = __doc__

    @transaction.atomic
    def handle(self, *args, **options):
        if (
            "account_emailaddress"
            not in connection.introspection.table_names()
        ):
            return
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM account_emailconfirmation"
                f" WHERE email_address_id IN ({SAME_ACCOUNT})"
            )
            cursor.execute(
                f"DELETE FROM account_emailaddress WHERE id IN ({SAME_ACCOUNT})"
            )
            removed = cursor.rowcount
            cursor.execute(
                "UPDATE account_emailaddress SET verified = false"
                f" WHERE id IN ({SEVERAL_ACCOUNTS})"
            )
            self.stdout.write(
                f"Removed {removed} repeated addresses. "
                f"{cursor.rowcount} must be verified again."
            )
