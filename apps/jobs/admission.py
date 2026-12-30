"""Short database transactions shared with end-of-challenge cleanup."""

import hashlib
import json
from datetime import timedelta

from challenges.models import Challenge, ChallengePhase
from django.conf import settings
from django.db import transaction
from django.db.models import FileField, Q
from django.utils import timezone
from rest_framework.exceptions import NotAcceptable, ValidationError

from .models import Submission


def check_open(phase):
    challenge = Challenge.objects.select_for_update().get(
        pk=phase.challenge_id
    )
    if challenge.is_endpoint_evaluation:
        raise NotAcceptable(
            {
                "error": "Multipart file uploads are disabled for API-endpoint evaluation challenges."
            }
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


def lock_challenge_mode(phase, *, expect_endpoint):
    """Lock the challenge row and verify its evaluation mode matches."""
    challenge = Challenge.objects.select_for_update().get(
        pk=phase.challenge_id
    )
    if bool(challenge.is_endpoint_evaluation) != bool(expect_endpoint):
        raise NotAcceptable(
            {"error": "Challenge evaluation mode has changed. Please retry."}
        )
    return challenge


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
    if empty.keys() - {"input_file", "submission_input_file"}:
        raise ValidationError(
            {"error": "Worker output cannot be supplied with an upload."}
        )
    submission = serializer.save(**empty)
    # Normal creation sets SUBMITTED. Keep the reservation invisible to
    # scoring until the owner completes and dispatches this upload.
    Submission.objects.filter(pk=submission.pk).update(
        status=Submission.SUBMITTING
    )
    submission.status = Submission.SUBMITTING
    return submission


def save_multipart_inputs(submission, serializer):
    """Write every admitted input outside the reservation transaction."""
    fields = []
    for name in ("input_file", "submission_input_file"):
        if name in serializer.validated_data:
            setattr(submission, name, serializer.validated_data[name])
            fields.append(name)
    submission.save(update_fields=fields)


def record_signed_parts(submission, marker):
    # Measure from after the last signature. If cleanup won while storage
    # was busy, never return URLs for a cancelled reservation.
    return Submission.objects.filter(
        pk=submission.pk, status=Submission.SUBMITTING
    ).update(
        multipart_upload_marker=marker,
        multipart_expires_at=timezone.now()
        + timedelta(seconds=settings.PRESIGNED_URL_EXPIRY_TIME),
    )


def bind_multipart_parts(submission, upload_id, parts):
    """Only an identical attempt can recover an ambiguous completion."""
    manifest = hashlib.sha256(
        json.dumps(
            [upload_id, parts], sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    if submission.multipart_completed_at is not None:
        bound = submission.multipart_manifest == manifest
    else:
        bound = Submission.objects.filter(
            Q(multipart_manifest__isnull=True)
            | Q(multipart_manifest=manifest),
            pk=submission.pk,
            status=Submission.SUBMITTING,
            multipart_upload_marker=submission.multipart_upload_marker,
        ).update(multipart_manifest=manifest)
    if not bound:
        raise ValidationError(
            {"error": "Upload or parts no longer match the reservation."}
        )
    submission.multipart_manifest = manifest


def release_invalid_parts(submission):
    # A definitive provider rejection lets the client correct its parts.
    # Timeouts and missing uploads must retain the original manifest.
    Submission.objects.filter(
        pk=submission.pk,
        status=Submission.SUBMITTING,
        multipart_completed_at__isnull=True,
        multipart_manifest=submission.multipart_manifest,
    ).update(multipart_manifest=None)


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
