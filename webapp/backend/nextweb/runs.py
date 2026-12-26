"""Durable host review queue. Work stays separate from leaderboard rows until release."""

from collections import Counter
from decimal import Decimal

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from .access import Conflict, challenge_for, is_host, member_api, require_host
from .control import local, record
from .finals import copy_entry
from .models import EvaluationRun, RunItem
from .run_plan import RunRequest, plan
from .sample import record_result
from .scorers import InvalidPredictions, for_phase


def receipt(run, detail=False):
    items = list(run.items.all())
    stats = Counter(item.state for item in items)
    data = {
        "id": run.pk,
        "phase": run.source.name,
        "target": run.target.name,
        "kind": run.kind,
        "decision": run.decision,
        "evaluator": run.evaluator,
        "created": run.created,
        "decided": run.decided,
        "total": len(items),
        **{
            name: stats[name]
            for name in ("pending", "ready", "failed", "cancelled")
        },
    }
    if run.kind == "rehearsal" and items:
        actual = items[0].result
        expected = run.options["expected"]
        tolerance = run.options["tolerance"]
        difference = (
            None
            if actual is None
            else abs(Decimal(str(expected)) - Decimal(str(actual)))
        )
        data["comparison"] = {
            "expected": expected,
            "actual": actual,
            "tolerance": tolerance,
            "difference": float(difference)
            if difference is not None
            else None,
            "passed": difference is not None
            and difference <= Decimal(str(tolerance)),
        }
    if detail:
        data.update(
            configuration=run.configuration,
            options=run.options,
            revision=run.revision,
            results=[
                {
                    "submission": item.source_id,
                    "state": item.state,
                    "result": item.result,
                    "detail": item.detail,
                    "released_entry": item.released_entry_id,
                    "completed": item.completed,
                }
                for item in items
            ],
        )
    return data


@member_api("GET", "POST")
@transaction.atomic
def runs(request, cid):
    challenge = challenge_for(cid, lock=request.method == "POST")
    require_host(request.user, challenge)
    history = EvaluationRun.objects.filter(challenge=challenge)
    if request.method == "GET":
        recent = (
            history.select_related("source", "target")
            .prefetch_related("items")
            .order_by("-id")[:30]
        )
        return Response([receipt(row) for row in recent])
    form = RunRequest(data=request.data)
    form.is_valid(raise_exception=True)
    options = dict(form.validated_data)
    mode = options.pop("mode")
    revision = options.pop("revision", None)
    prepared = plan(challenge, options)
    if mode == "preview":
        return Response(prepared.preview())
    rehearsal = options["kind"] == "rehearsal"
    if (
        not prepared.entries and not rehearsal
    ) or revision != prepared.revision:
        raise Conflict("The selection changed or is empty. Preview again.")
    current = history.filter(decision="")
    existing = current.filter(revision=revision).first()
    if existing:
        return Response(receipt(existing))
    if current.filter(
        items__source_id__in=[entry.pk for entry in prepared.entries]
    ).exists():
        raise Conflict(
            "A run already includes these submissions. Review it before starting another."
        )
    run = EvaluationRun.objects.create(
        challenge=challenge,
        actor=request.user,
        source=prepared.source,
        target=prepared.target,
        kind=options["kind"],
        configuration=prepared.configuration,
        revision=revision,
        options=options,
        evaluator=prepared.configuration["evaluator"],
    )
    if rehearsal:
        RunItem.objects.create(run=run)
    else:
        RunItem.objects.bulk_create(
            [RunItem(run=run, source=row) for row in prepared.entries]
        )
    record(challenge, request.user, f"Started evaluation run #{run.pk}")
    return Response(receipt(run), status=201)


@transaction.atomic
def process_one():
    """Take one local scoring job. Lock the run before its item, as the review endpoint does."""
    if not local():
        return False
    run = (
        EvaluationRun.objects.filter(decision="", items__state="pending")
        .select_for_update(skip_locked=True, of=("self",))
        .order_by("pk")
        .first()
    )
    if not run:
        return False
    item = (
        run.items.select_for_update()
        .filter(state="pending")
        .order_by("pk")
        .first()
    )
    if not item:
        return False
    try:
        if (
            run.challenge.is_disabled
            or not run.actor
            or not run.actor.is_active
            or not is_host(run.actor, run.challenge)
        ):
            raise InvalidPredictions(
                "Host or evaluator is no longer available."
            )
        evaluator = for_phase(run.target)
        if (
            run.evaluator != evaluator.revision
            or run.configuration.get("annotation_sha256", "")
            != evaluator.digest
        ):
            raise InvalidPredictions(
                "The evaluator or annotations changed. Preview this run again."
            )
        if run.kind == "rehearsal":
            item.result = evaluator.score(run.options["predictions"].encode())
            item.detail = f"Scored the reference file with {run.evaluator}."
        else:
            if not item.source or item.source.ignore_submission:
                raise InvalidPredictions(
                    "This submission is no longer available."
                )
            item.result = evaluator.score_file(item.source.input_file)
        item.state = "ready"
    except InvalidPredictions as exc:
        item.detail = str(exc)[:512]
        item.state = "failed"
    item.completed = timezone.now()
    item.save()
    if run.kind == "rehearsal":
        run.decision = "completed"
        run.decided = item.completed
        run.save(update_fields=["decision", "decided"])
    return True


def release(run, challenge):
    items = list(run.items.order_by("pk"))
    ready = [row for row in items if row.state == "ready"]
    if not ready or any(row.state == "pending" for row in items):
        raise Conflict(
            "Wait for scoring to finish and check the results before releasing."
        )
    prepared = plan(
        challenge, run.options, selection=[i.source_id for i in items]
    )
    if prepared.revision != run.revision:
        raise Conflict(
            "The phase or submissions changed. Discard this run and preview again."
        )
    entries = {entry.pk: entry for entry in prepared.entries}
    evaluator = for_phase(prepared.target)
    for item in ready:
        entry = entries[item.source_id]
        if run.kind == "final":
            entry = copy_entry(entry, run.target, item.result, evaluator)
        else:
            try:
                if evaluator.score_file(entry.input_file) != item.result:
                    raise Conflict(
                        "The original predictions changed. Preview again."
                    )
            except InvalidPredictions as exc:
                raise Conflict(
                    "The original predictions are no longer available."
                ) from exc
            entry.rerun_resumed_at = run.created
        entry.started_at = run.created
        record_result(entry, item.result, evaluator)
        item.released_entry = entry
    RunItem.objects.bulk_update(ready, ["released_entry"])


@member_api("GET", "POST")
@transaction.atomic
def review(request, cid, rid):
    challenge = challenge_for(cid, lock=request.method == "POST")
    require_host(request.user, challenge)
    rows = EvaluationRun.objects.filter(challenge=challenge)
    if request.method == "GET":
        return Response(receipt(get_object_or_404(rows, pk=rid), detail=True))
    run = get_object_or_404(rows.select_for_update(), pk=rid)
    action = request.data.get("action")
    if run.decision:
        raise Conflict("A decision has already been recorded.")
    if action == "release":
        release(run, challenge)
        run.decision = "released"
    elif action == "discard":
        run.items.filter(state="pending").update(state="cancelled")
        run.decision = "discarded"
    else:
        raise ValidationError("Choose an action.")
    run.decided = timezone.now()
    run.save(update_fields=["decision", "decided"])
    record(challenge, request.user, f"Run #{run.pk} {run.decision}")
    return Response(receipt(run))
