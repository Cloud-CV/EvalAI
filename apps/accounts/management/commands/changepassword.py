"""Change a password and retire its credentials in one transaction."""

from getpass import getuser

from django.contrib.auth.forms import AdminPasswordChangeForm
from django.contrib.auth.management.commands.changepassword import (
    Command as DjangoChangePassword,
)
from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db import transaction


class Command(DjangoChangePassword):
    def handle(self, *args, **options):
        database = options["database"]
        username = options["username"] or getuser()
        users = User.objects.using(database)
        try:
            user = users.get(username=username)
        except User.DoesNotExist:
            raise CommandError("User does not exist.") from None

        # Keep the interactive prompts outside the database transaction.
        self.stdout.write(f"Changing password for user '{user}'")
        for _ in range(3):
            form = AdminPasswordChangeForm(
                user,
                data={
                    "password1": self._get_pass(),
                    "password2": self._get_pass("Password (again): "),
                },
            )
            if form.is_valid():
                break
            for errors in form.errors.values():
                for error in errors:
                    self.stderr.write(error)
        else:
            raise CommandError("Aborting password change after 3 attempts.")

        with transaction.atomic(using=database):
            current = users.select_for_update().filter(pk=user.pk).first()
            if current is None or current.password != user.password:
                raise CommandError("Account changed. Please try again.")
            form.save(commit=False)
            user.save(using=database, update_fields=["password"])
        return f"Password changed successfully for user '{user}'"
