"""The emails that people get about their account and invitations.

Used locally and on servers. Every link leads to the new site.
"""

import logging
from email.mime.image import MIMEImage
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

from accounts.serializers import CustomPasswordResetSerializer
from allauth.account.models import EmailAddress
from allauth.account.utils import user_pk_to_url_str
from django.conf import settings
from django.contrib.auth.forms import PasswordResetForm
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse

from apps.accounts.adapter import EvalAIAccountAdapter

logger = logging.getLogger(__name__)


@cache
def logo():
    return (Path(__file__).parent / "templates/nextweb/logo.png").read_bytes()


def letter(to, subject, **content):
    """An email in the site's style. Its plain text says the same.

    The logo travels inside the email, so it also shows while the site is off.
    """
    content.update(
        origin=settings.NEXTWEB_ORIGIN,
        site=urlsplit(settings.NEXTWEB_ORIGIN).netloc,
    )
    message = EmailMultiAlternatives(
        subject, render_to_string("nextweb/email.txt", content), None, [to]
    )
    message.attach_alternative(
        render_to_string("nextweb/email.html", content), "text/html"
    )
    message.mixed_subtype = "related"
    image = MIMEImage(logo())
    image.add_header("Content-ID", "<evalai-logo>")
    image.add_header("Content-Disposition", "inline", filename="evalai.png")
    message.attach(image)
    return message


class SiteAccountAdapter(EvalAIAccountAdapter):
    def render_mail(self, template_prefix, email, context, headers=None):
        if not template_prefix.startswith("account/email/email_confirmation"):
            return super().render_mail(
                template_prefix, email, context, headers
            )
        days = settings.ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS
        return letter(
            email,
            "Confirm your email address for EvalAI",
            heading="Confirm your email address",
            lines=[
                f"Hi {context['user'].get_username()},",
                "Thanks for joining EvalAI. Confirm this address to finish setting up your account."
                if template_prefix.endswith("_signup")
                else "Confirm this address to use it with your EvalAI account.",
            ],
            action="Confirm email address",
            link=context["activate_url"],
            note=f"The link works for {days} days. If you don’t have an EvalAI account, ignore this email.",
        )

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
    """Send EvalAI's own reset email, with the UID that the page expects."""

    def send_mail(
        self,
        subject_template_name,
        email_template_name,
        context,
        from_email,
        to_email,
        html_email_template_name=None,
    ):
        path = reverse(
            "password_reset_confirm",
            kwargs={
                "uidb64": user_pk_to_url_str(context["user"]),
                "token": context["token"],
            },
        )
        message = letter(
            to_email,
            "Reset your EvalAI password",
            heading="Reset your password",
            lines=[
                f"Hi {context['user'].get_username()},",
                "Choose a new password for your EvalAI account.",
            ],
            action="Reset password",
            link=settings.NEXTWEB_ORIGIN + path,
            note="If you didn’t ask for this, ignore this email. Your password will stay the same.",
        )
        try:
            message.send()
        except Exception:
            # As in Django: the answer must not show whether an account exists.
            logger.exception("Could not send a password reset email.")


class SiteResetSerializer(CustomPasswordResetSerializer):
    # The allauth recovery form validates an existing address as if it were new.
    # Django's form avoids disclosure and preserves the legacy eligibility check.
    password_reset_form_class = EvalAIResetForm


def send_email_confirmation(request, user, email=None):
    """Compatibility for the legacy accounts views when using current allauth."""
    address = EmailAddress.objects.filter(
        user=user, email__iexact=email or user.email, verified=False
    ).first()
    if address:
        address.send_confirmation(request)
