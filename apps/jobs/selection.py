import logging

from django.db import DatabaseError, transaction
from django.utils import timezone
from participants.models import (
    ParticipantTeam,
    PendingUploadSelection,
    TeamSelectionVersion,
)

from .models import Submission
from .serializers import SubmissionEditSerializer

logger = logging.getLogger(__name__)


def _lock_selection(team, phase):
    # There may be no public submission or version yet. Serialize even the
    # first choice by locking the stable team row before any submission.
    ParticipantTeam.objects.select_for_update().only("pk").get(pk=team.pk)
    state, _ = TeamSelectionVersion.objects.get_or_create(
        team=team, phase=phase
    )
    return state


@transaction.atomic
def reserve_upload_selection(team, phase):
    """Remember the upload choice without holding a lock over file or queue IO."""
    state = _lock_selection(team, phase)
    state.version += 1
    state.save(update_fields=["version"])
    return state.version


@transaction.atomic
def save_submission_selection(
    serializer, team, phase, submission_pk=None, *, upload_version=None
):
    """Apply a validated edit only if no later choice superseded it."""
    publish = serializer.validated_data.get("is_public") is True
    single = phase.is_restricted_to_select_one_submission
    state = None
    if (
        single
        and "is_public" in serializer.validated_data
        and (submission_pk is not None or publish)
    ):
        state = _lock_selection(team, phase)

    current = None
    if submission_pk is not None:
        current = Submission.objects.select_for_update().get(
            participant_team=team, challenge_phase=phase, pk=submission_pk
        )
        if upload_version is not None and (
            state is None
            or not state.applied_version < upload_version <= state.version
            or not phase.leaderboard_public
            or current.rerun_resumed_at is not None
            or current.status
            in (Submission.CANCELLED, Submission.FAILED, Submission.ARCHIVED)
            or current.ignore_submission
        ):
            return current
        serializer.instance = current

    extra = {}
    if publish and (current is None or not current.is_public):
        extra["when_made_public"] = timezone.now()
    saved = serializer.save(**extra)
    if single and publish:
        Submission.objects.filter(
            participant_team=team, challenge_phase=phase, is_public=True
        ).exclude(pk=saved.pk).update(
            is_public=False, modified_at=timezone.now()
        )
    if state is not None:
        # Only committed choices supersede older uploads. A reservation with
        # no file or no worker delivery must never veto a successful choice.
        if upload_version is None:
            state.version += 1
            state.applied_version = state.version
        else:
            state.applied_version = upload_version
        state.save(update_fields=["version", "applied_version"])
        PendingUploadSelection.objects.filter(
            submission__participant_team=team,
            submission__challenge_phase=phase,
            version__lte=state.applied_version,
        ).delete()
    return saved


def remember_upload_selection(submission, version):
    return PendingUploadSelection.objects.create(
        submission=submission, version=version
    )


@transaction.atomic
def confirm_upload_selection(pending):
    """Apply a confirmed choice once, even if both producer and worker saw it."""
    submission = pending.submission
    edit = SubmissionEditSerializer(
        submission, data={"is_public": True}, partial=True
    )
    edit.is_valid(raise_exception=True)
    saved = save_submission_selection(
        edit,
        submission.participant_team,
        submission.challenge_phase,
        submission.pk,
        upload_version=pending.version,
    )
    PendingUploadSelection.objects.filter(
        pk=pending.pk, version=pending.version
    ).delete()
    return saved


def recover_upload_selections():
    # A submitted row alone cannot distinguish a crash from a failed send.
    # Only worker progress can stand in for the producer's acknowledgement.
    pending = PendingUploadSelection.objects.filter(
        submission__status__in=(
            Submission.QUEUED,
            Submission.RUNNING,
            Submission.FINISHED,
            Submission.PARTIALLY_EVALUATED,
            Submission.CANCELLED,
            Submission.FAILED,
            Submission.ARCHIVED,
        )
    ).select_related(
        "submission__participant_team", "submission__challenge_phase"
    )
    for choice in pending.order_by("-version").iterator():
        try:
            confirm_upload_selection(choice)
        except (DatabaseError, Submission.DoesNotExist) as exc:
            logger.error(
                "Could not recover selection for submission %s (%s)",
                choice.submission_id,
                type(exc).__name__,
            )
