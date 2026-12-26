"""Host settings are saved in a single transaction with a revision check."""

import hashlib
from copy import copy

from challenges.models import (
    ChallengePhase,
    ChallengePhaseSplit,
    ChallengePrize,
    ChallengeSponsor,
    Leaderboard,
    LeaderboardData,
)
from challenges.serializers import (
    ChallengePrizeSerializer,
    ChallengeSponsorSerializer,
)
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.shortcuts import get_object_or_404
from django.utils import timezone
from jobs.models import Submission
from rest_framework.exceptions import ValidationError
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from .access import Conflict, challenge_for, member_api, require_host
from .content import normalize
from .diagnostics import diagnostic
from .models import HostChange
from .preferences import (
    PLATFORM,
    ChallengeForm,
    PhaseForm,
    SplitForm,
    validate_list,
)
from .scorers import kind_for, supports


def local():
    return getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False)


def record(challenge, user, event):
    HostChange.objects.create(
        challenge=challenge, actor=user, event=event[:500]
    )


def strict_keys(data, allowed):
    if not isinstance(data, dict) or set(data) - set(allowed):
        raise ValidationError(
            "This form contains unsupported or restricted settings."
        )


def snapshot(c):
    phases = ChallengePhase.objects.filter(challenge=c).order_by("pk")
    splits = (
        ChallengePhaseSplit.objects.filter(challenge_phase__challenge=c)
        .select_related("dataset_split", "leaderboard")
        .annotate(
            metrics_locked=Exists(
                LeaderboardData.objects.filter(
                    challenge_phase_split_id=OuterRef("pk")
                )
            )
        )
        .order_by("pk")
    )
    configuration = {
        "challenge": ChallengeForm(c).data,
        "platform": {
            **{
                k: getattr(c, k)
                for k in PLATFORM
                if k != "evaluation_module_error"
            },
            "evaluation_module_error": diagnostic(
                c, c.evaluation_module_error
            ),
        },
        "local": local(),
        # A remote evaluator reads its work from this queue.
        "queue": c.queue if c.remote_evaluation else None,
        "evaluator": bool(
            c.evaluation_script and c.evaluation_script.name != "False"
        ),
        "local_evaluator": kind_for(c) if local() else None,
        "phases": [
            {
                "id": p.pk,
                "annotation": bool(p.test_annotation),
                **PhaseForm(p).data,
            }
            for p in phases
        ],
        "splits": [
            {
                "id": s.pk,
                "phase": s.challenge_phase_id,
                "name": s.dataset_split.name,
                "schema": s.leaderboard.schema,
                "metrics_locked": s.metrics_locked,
                **SplitForm(s).data,
            }
            for s in splits
        ],
        "prizes": list(
            ChallengePrize.objects.filter(challenge=c)
            .order_by("rank")
            .values("rank", "amount", "description")
        ),
        "sponsors": list(
            ChallengeSponsor.objects.filter(challenge=c)
            .order_by("pk")
            .values("name", "website")
        ),
    }
    events = HostChange.objects.filter(challenge=c).select_related("actor")
    token = (
        JSONRenderer().render(configuration)
        + str(events.values_list("id", flat=True).first()).encode()
    )
    configuration["revision"] = hashlib.sha256(token).hexdigest()
    configuration["activity"] = [
        {
            "event": ev.event,
            "actor": ev.actor.username if ev.actor else "Deleted account",
            "created": ev.created,
        }
        for ev in events[:100]
    ]
    return configuration


def save_fields(form_type, obj, data):
    strict_keys(data, form_type.Meta.fields)
    normalize(data)
    serializer = form_type(obj, data=data, partial=True)
    serializer.is_valid(raise_exception=True)
    if (
        local()
        and "end_date" in data
        and isinstance(serializer, ChallengeForm)
    ):
        # Do not dispatch the original EventBridge/ECS schedule callbacks on a laptop.
        type(obj).objects.filter(pk=obj.pk).update(
            **serializer.validated_data, modified_at=timezone.now()
        )
        obj.refresh_from_db()
    else:
        serializer.save()


def update_schema(split, schema):
    strict_keys(schema, ("labels", "default_order_by", "metadata"))
    labels = validate_list(schema.get("labels"), "labels", "text")
    if (
        not labels
        or len(labels) > 60
        or any(len(k) > 100 or "__" in k for k in labels)
    ):
        raise ValidationError("Check the metric names.")
    if schema.get("default_order_by") not in labels:
        raise ValidationError("Choose a default ranking metric.")
    meta = schema.get("metadata", {})
    strict_keys(meta, labels)
    for key, val in meta.items():
        strict_keys(val, ("sort_ascending", "description"))
        if type(val.get("sort_ascending")) is not bool or not isinstance(
            val.get("description", ""), str
        ):
            raise ValidationError({key: "Check the metric definition."})
    original = split.leaderboard
    current = original.schema
    if current.get("labels") != labels:
        if LeaderboardData.objects.filter(
            challenge_phase_split=split
        ).exists():
            raise Conflict(
                "Metric names are locked because this split already has scores."
            )
        kind = kind_for(split.challenge_phase.challenge) if local() else None
        if kind and supports(current, kind) and not supports(schema, kind):
            raise ValidationError(
                "The matching lines evaluator requires a single score metric."
                if kind == "lines"
                else "The local evaluator supports score, optionally followed by error rate."
            )
    merged = {
        **current,
        "labels": labels,
        "default_order_by": schema["default_order_by"],
    }
    merged["metadata"] = {
        k: {**current.get("metadata", {}).get(k, {}), **v}
        for k, v in meta.items()
    }
    if current == merged:
        return
    if (
        ChallengePhaseSplit.objects.filter(leaderboard=original)
        .exclude(pk=split.pk)
        .exists()
    ):
        # Some imported configurations share a leaderboard across splits.
        split.leaderboard = Leaderboard.objects.create(schema=merged)
        split.save(update_fields=["leaderboard"])
        LeaderboardData.objects.filter(challenge_phase_split=split).update(
            leaderboard=split.leaderboard
        )
    else:
        original.schema = merged
        original.save()


def extras(c, rows, prizes):
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValidationError("Provide up to 100 rows.")
    model = ChallengePrize if prizes else ChallengeSponsor
    allowed = (
        ["rank", "amount", "description"] if prizes else ["name", "website"]
    )
    model.objects.filter(challenge=c).delete()
    ranks = set()
    for row in rows:
        strict_keys(row, allowed)
        if prizes:
            if (
                not isinstance(row.get("rank"), int)
                or row["rank"] < 1
                or row["rank"] in ranks
            ):
                raise ValidationError("Use unique positive prize ranks.")
            ranks.add(row["rank"])
        elif not isinstance(row.get("name"), str) or not row["name"].strip():
            raise ValidationError("Provide the sponsor’s name.")
        serializer = (
            ChallengePrizeSerializer if prizes else ChallengeSponsorSerializer
        )(data={**row, "challenge": c.pk})
        serializer.is_valid(raise_exception=True)
        serializer.save()


@member_api("GET", "PATCH", "DELETE")
@transaction.atomic
def preferences(request, cid):
    c = challenge_for(cid, lock=request.method != "GET")
    require_host(request.user, c)
    if request.method == "GET":
        return Response(snapshot(c))
    if request.method == "DELETE":
        if request.data.get("confirmation") != c.title:
            raise ValidationError("Type the full challenge name to confirm.")
        c.is_disabled = True
        c.save(update_fields=["is_disabled"])
        record(c, request.user, "Deleted challenge")
        return Response(status=204)
    data = request.data
    strict_keys(
        data, {"revision", "challenge", "phase", "split", "prizes", "sponsors"}
    )
    if data.get("revision") != snapshot(c)["revision"]:
        raise Conflict()
    for field in ("phase", "split"):
        if field not in data:
            continue
        obj = data[field]
        if (
            not isinstance(obj, dict)
            or type(obj.get("id")) is not int
            or not 0 < obj["id"] <= 2147483647
        ):
            raise ValidationError({field: "Choose a valid record."})
    changed = []
    if data.get("challenge"):
        save_fields(ChallengeForm, c, data["challenge"])
        changed.extend(data["challenge"])
    if data.get("phase"):
        phase_data = dict(data["phase"])
        phase = get_object_or_404(
            ChallengePhase, pk=phase_data.pop("id", None), challenge=c
        )
        save_fields(PhaseForm, phase, phase_data)
        changed.extend([phase.name, *phase_data])
    if data.get("split"):
        split_data = dict(data["split"])
        split = get_object_or_404(
            ChallengePhaseSplit,
            pk=split_data.pop("id", None),
            challenge_phase__challenge=c,
        )
        schema = split_data.pop("schema", None)
        if schema is not None:
            update_schema(split, schema)
        save_fields(SplitForm, split, split_data)
        changed.extend([split.dataset_split.name, *split_data])
    for k in ("prizes", "sponsors"):
        if k in data:
            extras(c, data[k], k == "prizes")
            changed.append(k)
    if not changed:
        raise ValidationError("Choose a setting to change.")
    record(
        c,
        request.user,
        "Updated " + ", ".join(k.replace("_", " ") for k in changed),
    )
    return Response(snapshot(c))


@member_api("GET")
def worker_activity(request, cid):
    c = challenge_for(cid)
    require_host(request.user, c)
    rows = Submission.objects.filter(
        challenge_phase__challenge=c, ignore_submission=False
    )
    recent = rows.order_by("-modified_at").values(
        "pk", "status", "modified_at", "challenge_phase__name"
    )[:40]
    return Response(
        {
            "recent": list(recent),
            "local": local(),
            "remote": c.remote_evaluation,
        }
    )


@member_api("POST")
@transaction.atomic
def request_approval(request, cid):
    c = challenge_for(cid, lock=True)
    require_host(request.user, c)
    if c.approved_by_admin or c.is_approval_requested:
        raise Conflict(
            "This challenge is already approved or awaiting review."
        )
    if not local():
        from challenges.views import request_challenge_approval_by_pk

        # The original answers a GET. On any other method its serializer
        # expects a new host team.
        original = copy(request)
        original.method = "GET"
        response = request_challenge_approval_by_pk.cls().get(
            original, challenge_pk=cid
        )
        if response.status_code == 200:
            record(c, request.user, "Requested admin approval")
        else:
            # Staff were not told, so the host must be able to ask again.
            transaction.set_rollback(True)
        return response
    from .approval import missing_phases, queue_notices

    missing = missing_phases(c)
    if missing:
        raise Conflict(
            "Finish a submission for every phase. Remaining phases: "
            + ", ".join(missing)
        )
    c.is_approval_requested = True
    c.save(update_fields=["is_approval_requested"])
    queue_notices(c)
    record(c, request.user, "Requested admin approval")
    return Response({"requested": True})
