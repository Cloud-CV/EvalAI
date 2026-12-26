"""Deterministic scoring for local examples only. Never execute uploaded code."""

import json

from challenges.models import ChallengePhaseSplit, LeaderboardData
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from jobs.models import Submission

from .scorers import InvalidPredictions, for_phase, supports


def record_result(entry, result, evaluator):
    splits = list(
        ChallengePhaseSplit.objects.select_related("leaderboard").filter(
            challenge_phase_id=entry.challenge_phase_id
        )
    )
    if not splits or any(
        not supports(s.leaderboard.schema, evaluator.kind) for s in splits
    ):
        raise InvalidPredictions(
            "The leaderboard metrics must match the selected local evaluator."
        )
    for split in splits:
        values, uncertainty = evaluator.metrics(
            split.leaderboard.schema, result
        )
        LeaderboardData.objects.update_or_create(
            submission=entry,
            challenge_phase_split=split,
            leaderboard=split.leaderboard,
            defaults={
                "result": values,
                "is_disabled": False,
                "error": uncertainty,
            },
        )
    payload = json.dumps({"score": result, "evaluator": evaluator.revision})
    entry.output = payload
    entry.submission_result_file.save(
        "score.json", ContentFile(payload.encode()), save=False
    )
    entry.stdout_file.save(
        "output.txt",
        ContentFile(
            f"Evaluator {evaluator.revision}\nScore {result}\n".encode()
        ),
        save=False,
    )
    entry.stderr_file = None
    entry.status = Submission.FINISHED
    entry.completed_at = timezone.now()
    entry.save()


@transaction.atomic
def evaluate_message(message):
    if not getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False):
        raise RuntimeError("The local evaluator is disabled.")
    entry = (
        Submission.objects.select_for_update()
        .filter(
            pk=message["submission_pk"],
            challenge_phase_id=message["phase_pk"],
            challenge_phase__challenge_id=message["challenge_pk"],
        )
        .first()
    )
    # A worker can receive the publish before the submission transaction commits.
    if not entry:
        return False
    if entry.ignore_submission or entry.status not in (
        Submission.SUBMITTED,
        Submission.RESUMING,
        Submission.QUEUED,
    ):
        return True
    entry.started_at = timezone.now()
    try:
        if entry.challenge_phase.challenge.is_docker_based:
            raise InvalidPredictions(
                "Container execution requires a configured EvalAI worker."
            )
        evaluator = for_phase(entry.challenge_phase)
        record_result(entry, evaluator.score_file(entry.input_file), evaluator)
    except InvalidPredictions as exc:
        entry.status = Submission.FAILED
        entry.completed_at = timezone.now()
        entry.stderr_file.save(
            "validation.txt", ContentFile(str(exc).encode()), save=False
        )
        entry.save()
    return True
