from __future__ import unicode_literals

from base.models import TimeStampedModel
from django.contrib.auth.models import User
from django.db import models, transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver


class UserStatus(TimeStampedModel):
    """
    Model representing the status of a user being invited by
    other user to host/participate in a competition
    .. note::
        There are four different status:
            - Unknown.
            - Denied.
            - Accepted
            - Pending.
    """

    UNKNOWN = "unknown"
    DENIED = "denied"
    ACCEPTED = "accepted"
    PENDING = "pending"
    name = models.CharField(max_length=30)
    status = models.CharField(max_length=30, unique=True)

    def __str__(self):
        return self.name

    class Meta:
        app_label = "accounts"


class Profile(TimeStampedModel):
    """
    Model to store profile of a user
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE)
    contact_number = models.CharField(max_length=10, blank=False, null=True)
    affiliation = models.CharField(max_length=512)
    receive_participated_challenge_updates = models.BooleanField(default=False)
    recieve_newsletter = models.BooleanField(default=False)
    github_url = models.URLField(max_length=200, null=True, blank=True)
    google_scholar_url = models.URLField(max_length=200, null=True, blank=True)
    linkedin_url = models.URLField(max_length=200, null=True, blank=True)
    # Student profile fields for challenges requiring complete profile
    address_street = models.CharField(max_length=500, null=True, blank=True)
    address_city = models.CharField(max_length=100, null=True, blank=True)
    address_state = models.CharField(max_length=100, null=True, blank=True)
    address_country = models.CharField(max_length=100, null=True, blank=True)
    university = models.CharField(max_length=512, null=True, blank=True)
    email_bounced = models.BooleanField(default=False)
    email_bounced_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return "{}".format(self.user)

    @property
    def is_complete(self):
        """
        Check if the user's profile is complete for challenges requiring complete profile.
        A complete profile requires: first_name, last_name, address_street, address_city,
        address_state, address_country, and university.
        """
        user = self.user
        required_fields = [
            user.first_name,
            user.last_name,
            self.address_street,
            self.address_city,
            self.address_state,
            self.address_country,
            self.university,
        ]
        return all(field and field.strip() for field in required_fields)

    def get_full_name(self):
        """Returns the full name of the user."""
        return "{} {}".format(
            self.user.first_name, self.user.last_name
        ).strip()

    class Meta:
        app_label = "accounts"
        db_table = "user_profile"


class JwtToken(TimeStampedModel):
    """
    Model to store jwt tokens of a user
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE)
    access_token = models.CharField(max_length=512, blank=False, null=True)
    refresh_token = models.CharField(max_length=512, blank=False, null=True)

    def __str__(self):
        return "{}".format(self.user)

    class Meta:
        app_label = "accounts"
        db_table = "jwt_token"


@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        Profile.objects.create(user=instance)


@receiver(pre_save, sender=User)
def mark_credential_change(
    sender, instance, raw, update_fields, using, **kwargs
):
    """Cover password writers outside the REST API, including Django admin."""
    instance._revoke_evalai_tokens = False
    if raw or instance._state.adding:
        return
    if not instance.is_active and (
        update_fields is None or "is_active" in update_fields
    ):
        instance._revoke_evalai_tokens = True
    elif update_fields is None or "password" in update_fields:
        previous = (
            sender.objects.filter(pk=instance.pk)
            .values_list("password", flat=True)
            .first()
        )
        instance._revoke_evalai_tokens = (
            previous is not None and previous != instance.password
        )
    if (
        instance._revoke_evalai_tokens
        and not transaction.get_connection(using).in_atomic_block
    ):
        # Django can upgrade a password hash directly from check_password().
        # In autocommit a post_save error cannot undo the write. Retire the
        # credentials first so a cleanup error prevents the save entirely.
        from .token_revocation import revoke_all_user_tokens

        revoke_all_user_tokens(instance)
        instance._revoke_evalai_tokens = False


@receiver(post_save, sender=User)
def revoke_changed_credentials(sender, instance, created, **kwargs):
    if not created and getattr(instance, "_revoke_evalai_tokens", False):
        from .token_revocation import revoke_all_user_tokens

        revoke_all_user_tokens(instance)
