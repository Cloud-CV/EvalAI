"""The isolated equivalent of challenges.views.request_challenge_approval_by_pk."""

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.urls import reverse
from jobs.models import Submission

from .access import host_memberships


def missing_phases(challenge):
    from challenges.models import ChallengePhase

    phases = ChallengePhase.objects.filter(challenge=challenge)
    finished = Submission.objects.filter(
        challenge_phase__challenge=challenge, status=Submission.FINISHED
    ).values("challenge_phase_id")
    if not phases.exists():
        return ["Create a phase first"]
    return list(
        phases.exclude(pk__in=finished)
        .order_by("pk")
        .values_list("name", flat=True)
    )


def queue_notices(challenge):
    """Capture two types of notice via Django's local mail backend after commit."""
    if not settings.NEXTWEB_LOCAL_EVALUATOR or settings.EMAIL_BACKEND not in {
        "django.core.mail.backends.filebased.EmailBackend",
        "django.core.mail.backends.locmem.EmailBackend",
    }:
        raise RuntimeError("Local approval requires the isolated outbox.")
    recipients = list(
        host_memberships(challenge.creator_id, write=False)
        .filter(
            user__is_active=True,
            user__emailaddress__verified=True,
            user__emailaddress__primary=True,
        )
        .exclude(user__email="")
        .values_list("user__email", flat=True)
        .distinct()
    )
    manage = f"{settings.NEXTWEB_ORIGIN}/web/challenges/challenge-page/{challenge.pk}/manage"
    admin = settings.NEXTWEB_STAFF_ORIGIN + reverse(
        "admin:challenges_challenge_change", args=[challenge.pk]
    )
    title = challenge.title
    team = challenge.creator.team_name

    @transaction.on_commit
    def deliver():
        for email in recipients:
            send_mail(
                "EvalAI hosting and approval request",
                f"{team} requested review of {title}.\n\n"
                "EvalAI is moving to paid hosting. Contact the EvalAI team about available plans before a public launch. "
                "This local request has no charge and stays on this computer.\n\n"
                f"Manage your challenge\n{manage}",
                None,
                [email],
            )
        send_mail(
            "Local EvalAI review requested",
            f"{team} has submitted finished runs for every phase of {title}.\n\nReview the challenge in Django admin\n{admin}",
            None,
            ["staff@example.test"],
        )
