"""Password verification shared by Django and allauth logins."""

from allauth.account.auth_backends import AuthenticationBackend
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied


def _check_login_password(user, password):
    def upgrade(raw_password):
        # Re-encoding the same password should not trigger account recovery
        # hooks. Only replace the hash we actually verified. If a reset won
        # the race, stop authentication before trying another backend.
        encoded = make_password(raw_password)
        updated = User.objects.filter(
            pk=user.pk, password=user.password, is_active=user.is_active
        ).update(password=encoded)
        if not updated:
            raise PermissionDenied
        user.password = encoded

    return check_password(password, user.password, setter=upgrade)


class AccountModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None or password is None:
            return None
        try:
            user = User.objects.get_by_natural_key(username)
        except User.DoesNotExist:
            # Preserve Django's missing-user timing mitigation.
            make_password(password)
            return None
        if _check_login_password(
            user, password
        ) and self.user_can_authenticate(user):
            return user
        return None


class AccountAllauthBackend(AuthenticationBackend):
    def _check_password(self, user, password):
        if not _check_login_password(user, password):
            return False
        if self.user_can_authenticate(user):
            return True
        # Preserve allauth's inactive account flow.
        self._stash_user(user)
        return False
