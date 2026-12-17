"""Short database transactions shared with end-of-challenge cleanup."""

from challenges.models import Challenge, ChallengePhase
from django.db import transaction
from django.db.models import FileField
from django.utils import timezone
from rest_framework.exceptions import NotAcceptable

from .models import Submission


def check_open(phase):
    challenge = Challenge.objects.select_for_update().get(
        pk=phase.challenge_id
    )
    current = ChallengePhase.objects.select_for_update().get(
        pk=phase.pk, challenge=challenge
    )
    now = timezone.now()
    for item in (challenge, current):
        if (
            challenge.is_disabled
            or item.is_submission_paused
            or not item.start_date
            or not item.end_date
            or not item.start_date < now < item.end_date
        ):
            raise NotAcceptable(
                {"error": "The challenge is no longer accepting submissions."}
            )


@transaction.atomic
def reserve_multipart(serializer, phase):
    check_open(phase)
    # Allocate the primary key and reserve the slot before storage is
    # contacted. No request-supplied file is written under this lock.
    empty = {
        field.name: ""
        for field in Submission._meta.fields
        if isinstance(field, FileField)
        and field.name in serializer.validated_data
    }
    submission = serializer.save(**empty)
    # Normal creation sets SUBMITTED. Keep the reservation invisible to
    # scoring until the owner completes and dispatches this upload.
    Submission.objects.filter(pk=submission.pk).update(
        status=Submission.SUBMITTING
    )
    submission.status = Submission.SUBMITTING
    return submission


def cancel_reservation(submission):
    Submission.objects.filter(
        pk=submission.pk, status=Submission.SUBMITTING
    ).update(status=Submission.CANCELLED, modified_at=timezone.now())


@transaction.atomic
def accept_multipart(submission):
    check_open(submission.challenge_phase)
    now = timezone.now()
    accepted = Submission.objects.filter(
        pk=submission.pk,
        challenge_phase_id=submission.challenge_phase_id,
        participant_team_id=submission.participant_team_id,
        status=Submission.SUBMITTING,
        multipart_completed_at__isnull=False,
    ).update(
        status=Submission.SUBMITTED,
        modified_at=now,
        scoring_publish_pending_since=now,
    )
    if not accepted:
        raise NotAcceptable(
            {"error": "There is no completed upload awaiting submission."}
        )
    return now
