"""Links in account emails lead to the new site. Used locally and on servers."""

from urllib.parse import urlsplit

import django
from accounts.serializers import CustomPasswordResetSerializer
from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.forms import PasswordResetForm
from django.db import transaction
from django.urls import reverse

from apps.accounts.adapter import EvalAIAccountAdapter


class SiteAccountAdapter(EvalAIAccountAdapter):
    @transaction.atomic
    def confirm_email(self, request, email_address):
        previous = (
            EmailAddress.objects.select_for_update()
            .filter(user=email_address.user, primary=True)
            .exclude(pk=email_address.pk)
            .first()
        )
        super().confirm_email(request, email_address)
        email_address.refresh_from_db()
        if previous and email_address.verified:
            email_address.set_as_primary()
            previous.delete()
        return email_address.verified

    def get_email_confirmation_url(self, request, emailconfirmation):
        return (
            settings.NEXTWEB_ORIGIN
            + "/auth"
            + reverse("account_confirm_email", args=[emailconfirmation.key])
        )


class EvalAIResetForm(PasswordResetForm):
    """Keep the reset email template and encode the UID for the installed confirmation view."""

    def send_mail(
        self,
        subject_template_name,
        email_template_name,
        context,
        *args,
        **kwargs,
    ):
        if django.VERSION >= (5, 2):
            from allauth.account.utils import user_pk_to_url_str

            context = {**context, "uid": user_pk_to_url_str(context["user"])}
        return super().send_mail(
            subject_template_name,
            email_template_name,
            context,
            *args,
            **kwargs,
        )


class SiteResetSerializer(CustomPasswordResetSerializer):
    # The allauth recovery form validates an existing address as if it were new.
    # Django's form avoids disclosure and preserves the legacy eligibility check.
    password_reset_form_class = EvalAIResetForm

    def get_email_options(self):
        return {
            "domain_override": urlsplit(settings.NEXTWEB_ORIGIN).netloc,
            "email_template_name": "nextweb/reset.txt",
        }


def send_email_confirmation(request, user, email=None):
    """Compatibility for the legacy accounts views when using current allauth."""
    address = EmailAddress.objects.filter(
        user=user, email__iexact=email or user.email, verified=False
    ).first()
    if address:
        address.send_confirmation(request)
