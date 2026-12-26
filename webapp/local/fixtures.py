"""Human-readable content for the local walkthrough, based on the original seeder."""

import json
from pathlib import Path

from challenges.models import (
    Challenge,
    ChallengePhase,
    ChallengePrize,
    ChallengeSponsor,
    DatasetSplit,
)
from django.contrib.auth.models import User
from django.db import connection, transaction
from hosts.models import ChallengeHostTeam
from jobs.models import Submission
from participants.models import ParticipantTeam

domains = {
    "Computer Vision": "CV",
    "Multimodal": "MM",
    "Audio": "AUD",
    "Tabular data": "TAB",
}
teams = [
    "Blue Ridge",
    "Northstar",
    "Lumen",
    "Atlas",
    "Cedar",
    "Delta Research",
    "Nova",
    "Cobalt",
    "Baseline Lab",
    "Grove",
]

# The same rules apply to every example.
guidance = dict(
    evaluation_details="<p>Accuracy is measured on a held-out test set. Higher scores are better. Each team’s best public result counts.</p>",
    terms_and_conditions="<p>Use one team per participant. Do not share the test set or use the hidden labels for training. Describe your approach so that others can reproduce it.</p>",
    submission_guidelines="<p>Upload one prediction per example in dataset order. Include your method name and a short description. Check the limits for each phase before submitting.</p>",
    leaderboard_description="Teams are ranked by their best public score on the selected split.",
    allow_host_cancel_submissions=True,
    allow_resuming_submissions=True,
    allow_participants_resubmissions=True,
)


@transaction.atomic
def apply_samples():
    if connection.settings_dict["NAME"] != "evalai_migration":
        raise RuntimeError("Expected isolated local database")
    if ChallengeHostTeam.objects.filter(team_name="EvalAI Demo Lab").exists():
        return
    if (
        Challenge.objects.count() != 10
        or not User.objects.filter(username="explorer").exists()
    ):
        raise RuntimeError("Expected fresh seeder output")
    ChallengeHostTeam.objects.filter(created_by__username="host").update(
        team_name="EvalAI Demo Lab"
    )
    for idx, title in enumerate(teams):
        ParticipantTeam.objects.filter(
            created_by__username=f"participant_{idx}"
        ).update(team_name=title)
    Submission.objects.exclude(created_by__username="participant_8").update(
        is_baseline=False
    )
    items = json.loads((Path(__file__).parent / "challenges.json").read_text())
    for item in items:
        pk = item["id"]
        title = item["title"]
        focus = pk == 4
        Challenge.objects.filter(pk=pk).update(
            title=title,
            domain=domains[item["domain"]],
            list_tags=item["tags"],
            featured=pk in range(1, 5),
            short_description=item["short"],
            description=f"<p>{item['summary']}</p><h3>What to predict</h3><p>Return {item['target']}. {item['guide']}</p>",
            image=f"logos/evalai-example-{pk}.png",
            **guidance,
            is_registration_open=not focus,
            manual_participant_approval=focus,
            has_prize=focus,
            has_sponsors=focus,
            enable_forum=focus,
            forum_url="https://groups.google.com/g/evalai" if focus else None,
        )
        if focus:
            challenge = Challenge.objects.get(pk=pk)
            challenge.approved_participant_teams.add(
                *challenge.participant_teams.all()
            )
            ChallengePrize.objects.create(
                challenge_id=pk,
                amount="$1,000",
                description="Best public score",
                rank=1,
            )
            ChallengeSponsor.objects.create(
                challenge_id=pk, name="CloudCV", website="https://cloudcv.org/"
            )
        phases = ChallengePhase.objects.filter(challenge_id=pk).order_by("pk")
        for phase, label in zip(phases, ["Development", "Final"]):
            phase.name = label
            phase.description = (
                "Test your method on the validation set."
                if label == "Development"
                else "Submit your final predictions on the held-out test set."
            )
            phase.save(update_fields=["name", "description"])
        from challenges.models import ChallengePhaseSplit

        split_ids = (
            ChallengePhaseSplit.objects.filter(
                challenge_phase__challenge_id=pk
            )
            .order_by("dataset_split_id")
            .values_list("dataset_split_id", flat=True)
            .distinct()
        )
        for sid, name in zip(split_ids, item["splits"]):
            DatasetSplit.objects.filter(pk=sid).update(name=name)


@transaction.atomic
def demo_catalog():
    """Add enough examples to fill several pages of the challenge list."""
    import os
    from contextlib import redirect_stdout
    from datetime import timedelta

    from django.utils import timezone

    from scripts import seed

    if connection.settings_dict["NAME"] != "evalai_migration":
        raise RuntimeError("Expected isolated local database")
    host = ChallengeHostTeam.objects.filter(
        team_name="EvalAI Demo Lab"
    ).first()
    items = json.loads(
        (Path(__file__).parent / "more-challenges.json").read_text()
    )
    titles = [item["title"] for item in items]
    if (
        not host
        or Challenge.objects.filter(creator=host, title__in=titles).exists()
    ):
        return
    members = list(
        ParticipantTeam.objects.filter(team_name__in=teams).order_by("pk")
    )
    host_member = Challenge.objects.get(pk=1).participant_teams.first()
    today = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    for idx, item in enumerate(items):
        # Few are open, so that the examples with results stay on the first page.
        if idx < 6:
            start, end = -20 - idx * 9, 40 + idx * 25
        elif idx < 18:
            start, end = 10 + idx * 2, 120 + idx * 4
        else:
            start, end = -400 - idx * 6, -15 - idx * 4
        # The original generator prints a line for every record.
        with open(os.devnull, "w") as sink, redirect_stdout(sink):
            seed.create_challenge(
                {
                    "title": item["title"],
                    "start_date": today + timedelta(days=start),
                    "end_date": today + timedelta(days=end),
                    "host_team": host,
                    "participant_host_team": host_member,
                }
            )
            challenge = Challenge.objects.filter(creator=host).latest("pk")
            phase = seed.create_challenge_phases(challenge)[0]
            split = seed.create_dataset_splits(1)[0][0]
            seed.create_challenge_phase_splits(
                phase, seed.create_leaderboard(), split
            )
        phase.name = "Development"
        phase.description = "Test your method on the validation set."
        phase.save(update_fields=["name", "description"])
        split.name = "Validation"
        split.save(update_fields=["name"])
        Challenge.objects.filter(pk=challenge.pk).update(
            domain=domains[item["domain"]],
            list_tags=item["tags"],
            short_description=item["short"],
            description=f"<p>{item['short']}</p><p>This example has no results yet.</p>",
            # Numbers above six show the default cover.
            image=f"logos/evalai-example-{100 + idx}.png",
            is_registration_open=end > 0,
            enable_forum=False,
            **guidance,
        )
        challenge.participant_teams.add(*members[: idx * 3 % 10])


def apply_roster():
    """Public names and profile links from https://eval.ai/api/web/team/."""
    from web.models import Team

    if (
        connection.settings_dict["NAME"] != "evalai_migration"
        or Team.objects.exists()
    ):
        return
    data = json.loads((Path(__file__).parent / "roster.json").read_text())
    Team.objects.bulk_create(
        [Team(**row, visible=True, position=i) for i, row in enumerate(data)]
    )


def demo_topics():
    """Two examples from the isolated sample accounts."""
    from django.contrib.auth.models import User
    from nextweb.models import Topic

    if (
        connection.settings_dict["NAME"] != "evalai_migration"
        or Topic.objects.exists()
    ):
        return
    challenge = Challenge.objects.get(pk=4, title="Urban Scene Parsing")
    phase = ChallengePhase.objects.get(challenge=challenge, name="Development")
    member = User.objects.get(username="participant_1")
    host = User.objects.get(username="host")
    topic = Topic.objects.create(
        challenge=challenge,
        phase=phase,
        author=member,
        title="How can I check the prediction format before uploading?",
        body="Can I use the sample file to check my development submission?",
    )
    topic.pinned = topic.replies.create(
        host=True,
        author=host,
        body="Yes. Download the example JSON in Submit and replace the eight predictions in order. The local evaluator checks each label and returns accuracy as a percentage.",
    )
    topic.save()
    Topic.objects.create(
        challenge=challenge,
        author=host,
        host=True,
        title="Registration has closed for new teams",
        body="Approved teams can still submit during the open phases. If you already registered, you can check your team’s status on the Submit tab.",
    )


@transaction.atomic
def demo_recipients(waiting):
    from accounts.models import Profile
    from allauth.account.models import EmailAddress
    from participants.models import Participant

    if (
        connection.settings_dict["NAME"] != "evalai_migration"
        or waiting.username != "review_pending"
        or waiting.email != "review_pending@example.com"
    ):
        return
    challenge = Challenge.objects.get(pk=4, title="Urban Scene Parsing")
    # Keep addresses used by outbox checks in the reserved test domain.
    waiting.email = "review_pending@example.test"
    waiting.save(update_fields=["email"])
    EmailAddress.objects.filter(user=waiting).update(email=waiting.email)
    team = ParticipantTeam.objects.create(
        created_by=waiting, team_name="Riverbend"
    )
    Participant.objects.create(
        team=team, user=waiting, status=Participant.SELF
    )
    challenge.participant_teams.add(team)
    # These are synthetic seeder accounts only. Leave one team opted out to illustrate a skip.
    Profile.objects.filter(
        user__email__in=[f"participant_{i}@example.com" for i in range(9)]
        + [waiting.email]
    ).update(receive_participated_challenge_updates=True)


@transaction.atomic
def demo_predictions():
    """Replace only the original seeder's placeholders, never a real entry."""
    from collections import Counter
    from datetime import date, datetime, timedelta
    from datetime import timezone as utc

    from django.core.files.base import ContentFile
    from django.utils import timezone
    from nextweb.sample import record_result
    from nextweb.scorers import EXPECTED, for_phase

    if connection.settings_dict["NAME"] != "evalai_migration":
        raise RuntimeError("Expected the isolated local database")
    now = timezone.now()
    shift = now.date() - date(2026, 12, 16)
    if abs(shift.days) <= 12:
        shift = timedelta(0)
    items = json.loads((Path(__file__).parent / "challenges.json").read_text())
    changed = 0
    for item in items:
        challenge = Challenge.objects.get(
            pk=item["id"],
            title=item["title"],
            creator__team_name="EvalAI Demo Lab",
        )
        entries = (
            Submission.objects.filter(
                challenge_phase__challenge=challenge,
                submission_number=0,
                input_file__contains="/submission_pending/",
                created_by__username__startswith="participant_",
            )
            .select_related("participant_team", "challenge_phase")
            .order_by("pk")
        )
        if not entries.exists():
            continue
        start = (
            datetime.fromisoformat(item["start"]).replace(tzinfo=utc.utc)
            + shift
        )
        end = (
            datetime.fromisoformat(item["end"]).replace(
                hour=23, minute=59, tzinfo=utc.utc
            )
            + shift
        )
        Challenge.objects.filter(pk=challenge.pk).update(
            start_date=start,
            end_date=end,
            is_registration_open=challenge.pk != 4 and now < end,
        )
        ChallengePhase.objects.filter(challenge=challenge).update(
            start_date=start, end_date=end
        )
        counts = Counter()
        scorers = {}
        for idx, entry in enumerate(entries):
            with entry.input_file.open() as stream:
                if stream.read(14) != b"file_content":
                    continue
            changed += 1
            key = entry.challenge_phase_id, entry.participant_team_id
            counts[key] += 1
            version = counts[key]
            entry.submission_number = version
            entry.method_name = (
                f"{entry.participant_team.team_name} · v{version}"
            )
            entry.method_description = (
                "Local example for checking the evaluation and leaderboard."
            )
            entry.publication_url = ""
            entry.project_url = ""
            wrong = (idx * 3 + challenge.pk + version) % 6
            predictions = [
                1 - label if i < wrong else label
                for i, label in enumerate(EXPECTED)
            ]
            invalid = entry.status == Submission.FAILED and version == 1
            if invalid:
                predictions = predictions[:-1]
            raw = ("\n".join(map(str, predictions)) + "\n").encode()
            entry.input_file.save(
                "predictions.txt", ContentFile(raw), save=False
            )
            if start > now:
                entry.is_public = False
            at = min(end, now) - timedelta(
                hours=20 - (idx % 20), minutes=11 + idx
            )
            if entry.status == Submission.FINISHED:
                if entry.challenge_phase_id not in scorers:
                    scorers[entry.challenge_phase_id] = for_phase(
                        entry.challenge_phase
                    )
                scorer = scorers[entry.challenge_phase_id]
                record_result(entry, scorer.score(raw), scorer)
            else:
                entry.stderr_file.save(
                    "log.txt",
                    ContentFile(
                        b"Expected eight predictions."
                        if invalid
                        else b"Local queue interrupted. Try again."
                    ),
                    save=False,
                )
                entry.output = None
                entry.submission_result_file = None
                entry.save()
            Submission.objects.filter(pk=entry.pk).update(
                submitted_at=at,
                started_at=at + timedelta(seconds=1),
                completed_at=at + timedelta(seconds=2 + (idx % 5)),
            )
    return changed


@transaction.atomic
def demo_metrics():
    from challenges.models import (
        ChallengePhaseSplit,
        Leaderboard,
        LeaderboardData,
    )
    from nextweb.scorers import for_phase

    if connection.settings_dict["NAME"] != "evalai_migration":
        raise RuntimeError("Expected the isolated local database")
    split = ChallengePhaseSplit.objects.get(
        challenge_phase__challenge_id=4,
        challenge_phase__name="Development",
        dataset_split__name="Residential",
    )
    if split.leaderboard.schema.get("labels") != ["score"]:
        return
    fields = [
        {
            "name": "Training data",
            "type": "checkbox",
            "options": [
                "Provided data",
                "Synthetic data",
                "Additional public data",
            ],
            "required": False,
        },
        {"name": "Ensemble", "type": "boolean", "required": False},
    ]
    ChallengePhase.objects.filter(pk=split.challenge_phase_id).update(
        submission_meta_attributes=fields
    )
    Submission.objects.filter(
        challenge_phase=split.challenge_phase,
        method_description__startswith="Local example",
    ).update(
        submission_metadata=[
            dict(fields[0], values=["Provided data", "Synthetic data"]),
            dict(fields[1], value=False),
        ]
    )
    board = Leaderboard.objects.create(
        schema={
            "labels": ["score", "error rate"],
            "default_order_by": "score",
            "metadata": {
                "score": {
                    "sort_ascending": False,
                    "description": "Correct predictions as a percentage. Uncertainty is one standard error.",
                },
                "error rate": {
                    "sort_ascending": True,
                    "description": "Incorrect predictions as a percentage. Lower is better.",
                },
            },
        }
    )
    split.leaderboard = board
    split.leaderboard_decimal_precision = 3
    split.show_execution_time = True
    split.save()
    scorer = for_phase(split.challenge_phase)
    for row in LeaderboardData.objects.filter(challenge_phase_split=split):
        row.leaderboard = board
        row.result, row.error = scorer.metrics(
            board.schema, row.result["score"]
        )
        row.save()
