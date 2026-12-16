from django.db import transaction
from django.utils import timezone
from participants.models import ParticipantTeam, TeamSelectionVersion

from .models import Submission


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
            or state.version != upload_version
            or current.status in (Submission.CANCELLED, Submission.FAILED)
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
        # Even an unchanged public/private choice supersedes pending uploads.
        state.version += 1
        state.save(update_fields=["version"])
    return saved
