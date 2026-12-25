from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

from .models import JwtToken


@transaction.atomic
def get_working_token(user):
    """Return the user's saved API token, replacing one that is refused.

    A saved token stops working when it expires, and every saved token stops
    working when SECRET_KEY changes.
    """
    # Two requests must not each save a token and return different ones.
    get_user_model().objects.select_for_update().get(pk=user.pk)
    token = JwtToken.objects.filter(user=user).first()
    if token is None:
        token = JwtToken(user=user)
    else:
        try:
            RefreshToken(token.refresh_token)
            return token
        except TokenError:
            pass
    refresh_token = RefreshToken.for_user(user)
    token.refresh_token = str(refresh_token)
    token.access_token = str(refresh_token.access_token)
    token.save()
    return token
