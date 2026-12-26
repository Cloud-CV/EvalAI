"""Carry public feedback forward only when the original team can still enter."""

from collections import Counter
from pathlib import Path

from allauth.account.models import EmailAddress
from django.core.files.base import ContentFile
from django.db.models import Count
from jobs.models import Submission
from jobs.utils import get_remaining_submission_for_a_phase
from participants.models import Participant
from rest_framework.exceptions import ValidationError

from .access import Conflict
from .entries import PENDING
from .metadata import phase_answers
from .models import RunItem
from .scorers import InvalidPredictions, read_sample


def candidates(challenge, target, entries, limit):
    if (
        not challenge.is_active
        or not target.is_active
        or target.is_submission_paused
    ):
        raise Conflict(
            "The final phase must be active and accepting submissions."
        )
    teams = challenge.participant_teams.all()
    if challenge.manual_participant_approval:
        teams = teams.filter(
            pk__in=challenge.approved_participant_teams.values("pk")
        )
    members = Participant.objects.filter(team__in=teams)
    banned = {email.lower() for email in challenge.banned_email_ids or []}
    allowed = {email.lower() for email in target.allowed_email_ids or []}
    approved = set()
    blocked = set()
    for team, uid, status, email in members.values_list(
        "team_id", "user_id", "status", "user__email"
    ):
        if email.lower() in banned:
            blocked.add(team)
        if status in (Participant.SELF, Participant.ACCEPTED) and (
            not allowed or email.lower() in allowed
        ):
            approved.add((team, uid))
    verified = set(
        EmailAddress.objects.filter(
            verified=True, user__is_active=True
        ).values_list("user_id", flat=True)
    )
    past = set(
        RunItem.objects.filter(
            run__target=target, run__kind="final", released_entry__isnull=False
        ).values_list("source_id", flat=True)
    )
    previous = Submission.objects.filter(challenge_phase=target)
    if target.is_restricted_to_select_one_submission:
        limit = min(limit, 1)
        blocked.update(
            previous.filter(
                is_public=True, ignore_submission=False
            ).values_list("participant_team_id", flat=True)
        )
    running = (
        previous.filter(status__in=PENDING)
        .values("participant_team_id")
        .annotate(count=Count("pk"))
    )
    blocked.update(
        item["participant_team_id"]
        for item in running
        if item["count"] >= target.max_concurrent_submissions_allowed
    )
    extensions = tuple(
        s.strip().lower()
        for s in target.allowed_submission_file_types.split(",")
        if s.strip()
    )
    selected = []
    quotas = {}
    skipped = Counter()
    for entry in sorted(
        entries, key=lambda s: (s.submitted_at, s.pk), reverse=True
    ):
        team = entry.participant_team_id
        if (
            entry.status != Submission.FINISHED
            or not entry.is_public
            or entry.is_flagged
        ):
            skipped["Not a successful public submission"] += 1
            continue
        if entry.pk in past:
            skipped["Already carried forward"] += 1
            continue
        if (
            team in blocked
            or (team, entry.created_by_id) not in approved
            or entry.created_by_id not in verified
            or not entry.input_file
            or (
                extensions
                and not entry.input_file.name.lower().endswith(extensions)
            )
        ):
            skipped["Team or file ineligible"] += 1
            continue
        try:
            phase_answers(
                target,
                entry.submission_metadata
                if target.submission_meta_attributes
                else None,
            )
        except ValidationError:
            skipped["Final phase requires different details"] += 1
            continue
        if team not in quotas:
            remaining, _ = get_remaining_submission_for_a_phase(
                entry.created_by,
                target.pk,
                challenge.pk,
                challenge_phase=target,
                participant_team_pk=team,
            )
            quotas[team] = min(
                limit, remaining.get("remaining_submissions_today_count", 0)
            )
        if quotas[team] <= 0:
            skipped["Team limit reached"] += 1
            continue
        quotas[team] -= 1
        selected.append(entry)
    return selected, dict(skipped)


def copy_entry(entry, target, result, evaluator):
    try:
        raw = read_sample(entry.input_file)
        if evaluator.score(raw) != result:
            raise Conflict("The input changed after review.")
    except (OSError, InvalidPredictions) as exc:
        raise Conflict("The input is no longer available.") from exc
    file = ContentFile(
        raw, name="predictions" + Path(entry.input_file.name).suffix
    )
    return Submission.objects.create(
        participant_team=entry.participant_team,
        created_by=entry.created_by,
        challenge_phase=target,
        input_file=file,
        method_name=entry.method_name,
        method_description=entry.method_description,
        project_url=entry.project_url,
        publication_url=entry.publication_url,
        submission_metadata=phase_answers(
            target,
            entry.submission_metadata
            if target.submission_meta_attributes
            else None,
        ),
        is_public=target.is_submission_public,
    )
