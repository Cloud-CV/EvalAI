"""Make one disposable private challenge for the local tests.

This only runs on a local copy. Real challenges come from a GitHub repository.
"""

import os
import sys
from datetime import timedelta
from pathlib import Path
from uuid import uuid4


def make_draft(team, title, evaluator="binary"):
    """Two phases, two splits and a host team that may submit to both."""
    from challenges.models import (
        Challenge,
        ChallengePhase,
        ChallengePhaseSplit,
        DatasetSplit,
        Leaderboard,
    )
    from django.conf import settings
    from django.core.files.base import ContentFile
    from django.utils import timezone
    from nextweb.models import LocalEvaluation
    from participants.models import Participant, ParticipantTeam

    now = timezone.now()
    dates = {
        "start_date": now - timedelta(minutes=1),
        "end_date": now + timedelta(days=90),
    }
    lines = evaluator == "lines"
    challenge = Challenge.objects.create(
        title=title,
        creator=team,
        domain="CV",
        description="Describe the task and data before opening registration.",
        evaluation_details="Higher scores rank first.",
        terms_and_conditions="Set your challenge rules before opening registration.",
        submission_guidelines="Upload predictions for the selected phase.",
        queue="local-draft-" + uuid4().hex,
        published=False,
        approved_by_admin=False,
        is_registration_open=False,
        **dates,
    )
    board = Leaderboard.objects.create(
        schema={"labels": ["score"], "default_order_by": "score"}
    )
    labels = (
        Path(settings.BASE_DIR) / "examples/example1/test_annotation.txt"
    ).read_bytes()
    for name, split, visibility in (
        ("Development", "Validation", ChallengePhaseSplit.PUBLIC),
        ("Final", "Test", ChallengePhaseSplit.HOST),
    ):
        phase = ChallengePhase.objects.create(
            challenge=challenge,
            name=name,
            codename=name.lower(),
            slug=f"{name.lower()}-{challenge.pk}",
            description=name + " phase",
            leaderboard_public=name == "Development",
            is_public=True,
            is_submission_public=False,
            max_submissions_per_day=10,
            max_submissions_per_month=150,
            max_submissions=500,
            max_concurrent_submissions_allowed=2,
            test_annotation=ContentFile(labels, "annotations.txt")
            if lines
            else None,
            **({"allowed_submission_file_types": ".txt"} if lines else {}),
            **dates,
        )
        ChallengePhaseSplit.objects.create(
            challenge_phase=phase,
            leaderboard=board,
            dataset_split=DatasetSplit.objects.create(
                name=split, codename=split.lower()
            ),
            visibility=visibility,
        )
    if lines:
        LocalEvaluation.objects.create(challenge=challenge, kind="lines")
    entrants = ParticipantTeam.objects.create(
        team_name=f"Host_{challenge.pk}_{uuid4().hex[:6]}",
        created_by=team.created_by,
    )
    Participant.objects.create(
        team=entrants, user=team.created_by, status=Participant.SELF
    )
    challenge.participant_teams.add(entrants)
    return challenge


if __name__ == "__main__":
    if os.environ.get("DJANGO_SETTINGS_MODULE") != "nextweb.local_settings":
        raise SystemExit("Only available in the isolated local app.")
    if len(sys.argv) != 3 or sys.argv[2] not in ("binary", "lines"):
        raise SystemExit("Usage: draft.py TITLE binary|lines")
    os.environ["SECRET_KEY"] = Path("/var/lib/nextweb/key").read_text().strip()
    import django

    django.setup()
    from hosts.models import ChallengeHostTeam

    host_team = (
        ChallengeHostTeam.objects.filter(created_by__username="host")
        .order_by("pk")
        .first()
    )
    print(make_draft(host_team, sys.argv[1], sys.argv[2]).pk)
