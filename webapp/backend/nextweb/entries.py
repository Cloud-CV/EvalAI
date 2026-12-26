"""Narrow writes for the web application. Never accept arbitrary model fields."""

import re
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from jobs.artifacts import resolve_artifact, stored_file_missing
from jobs.models import Submission
from jobs.selection import save_submission_selection
from jobs.serializers import SubmissionEditSerializer, SubmissionSerializer
from rest_framework.exceptions import (
    APIException,
    PermissionDenied,
    ValidationError,
)
from rest_framework.response import Response

from .access import (
    Conflict,
    challenge_for,
    is_host,
    member_api,
    registered_team,
    strict_bool,
)
from .control import record
from .diagnostics import LOG_FIELDS, read_log
from .metadata import phase_answers, validate_links

METADATA = {
    "method_name",
    "method_description",
    "project_url",
    "publication_url",
    "submission_metadata",
}
READY = {Submission.FINISHED, Submission.PARTIALLY_EVALUATED}
PENDING = {
    Submission.SUBMITTED,
    Submission.RUNNING,
    Submission.RESUMING,
    Submission.QUEUED,
    Submission.SUBMITTING,
}
DOWNLOADS = {
    "input_file",
    "submission_input_file",
    "submission_result_file",
    "stdout_file",
    "stderr_file",
}
HOST_DOWNLOADS = {"environment_log_file", "submission_metadata_file"}


class FileRemoved(APIException):
    status_code = 410
    default_detail = "This file has been removed from EvalAI’s storage. The submission and its scores are not affected."


def accessible_entry(user, challenge, pk, lock=False):
    rows = Submission.objects.filter(
        challenge_phase__challenge=challenge, ignore_submission=False
    )
    if lock:
        rows = rows.select_for_update()
    entry = get_object_or_404(
        rows.select_related("challenge_phase", "participant_team"), pk=pk
    )
    host = is_host(user, challenge)
    own = entry.participant_team_id == registered_team(user, challenge)
    if not host and not own:
        raise PermissionDenied()
    return entry, host, own


def downloadable(entry, host, kind):
    if kind not in DOWNLOADS and not (host and kind in HOST_DOWNLOADS):
        raise PermissionDenied()
    if (
        not host
        and entry.challenge_phase.disable_logs
        and kind in {"stdout_file", "stderr_file"}
    ):
        raise PermissionDenied("Logs are unavailable for this phase.")
    item = getattr(entry, kind, None)
    if not item:
        raise Http404
    return item


@member_api("GET")
def lookup(request):
    """Resolve both kinds of file link that EvalAI has given out.

    Current pages and CSV exports name a submission and a field. Older links
    name the stored object, including legacy team paths.
    """
    if {"submission", "field"} & set(request.query_params):
        row, kind = resolve_artifact(request.query_params)
        if row is None:
            raise Http404
        cid = row.challenge_phase.challenge_id
        entry, host, _ = accessible_entry(
            request.user, challenge_for(cid), row.pk
        )
        downloadable(entry, host, kind)
        return Response(
            {"challenge": cid, "submission": entry.pk, "file": kind}
        )
    bucket = request.query_params.get("bucket")
    key = request.query_params.get("key", "")
    if (
        not bucket
        or not key
        or len(key) > 1024
        or any(p in {"", ".", ".."} for p in key.split("/"))
    ):
        raise ValidationError("This file link is incomplete.")
    expected = (
        "local"
        if getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False)
        else settings.AWS_STORAGE_BUCKET_NAME
    )
    if bucket != expected:
        raise Http404
    names = {key, key.removeprefix("media/")}
    fields = DOWNLOADS | HOST_DOWNLOADS
    query = Q()
    for field in fields:
        query |= Q(**{field + "__in": names})
    # Reruns share the original input. Accept aliases only if all matches
    # identify the same phase, team, file role and exact stored object name.
    rows = (
        Submission.objects.filter(query, ignore_submission=False)
        .order_by("pk")
        .values(
            "pk",
            "challenge_phase_id",
            "participant_team_id",
            "challenge_phase__challenge_id",
            *fields,
        )
    )
    first = identity = None
    for row in rows.iterator():
        for field in fields:
            if row[field] not in names:
                continue
            match = (
                row["challenge_phase_id"],
                row["participant_team_id"],
                field,
                row[field],
            )
            if identity is None:
                first, identity = row, match
            elif match != identity or field != "input_file":
                raise Http404
    if first is None:
        raise Http404
    cid, kind = first["challenge_phase__challenge_id"], identity[2]
    entry, host, _ = accessible_entry(
        request.user, challenge_for(cid), first["pk"]
    )
    if downloadable(entry, host, kind).name != identity[3]:
        raise Http404
    return Response({"challenge": cid, "submission": entry.pk, "file": kind})


@member_api("GET")
def artifact(request, cid, sid, kind):
    challenge = challenge_for(cid)
    entry, host, _ = accessible_entry(request.user, challenge, sid)
    item = downloadable(entry, host, kind)
    suffix = Path(item.name).suffix.lower()
    if not re.fullmatch(
        r"\.(json|txt|tsv|csv|gz|zip|h5|npy|log|pdf|tar|yaml)", suffix
    ):
        suffix = ".bin"
    try:
        stream = (
            read_log(challenge, item)
            if kind in LOG_FIELDS
            else item.open("rb")
        )
    except Exception as exc:
        # Retention can delete a file that the submission still names.
        if stored_file_missing(item):
            raise FileRemoved from exc
        raise
    response = FileResponse(
        stream,
        as_attachment=True,
        filename=f"submission-{sid}-{kind}{suffix}",
        content_type="application/octet-stream",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def public_entries(team_id):
    return Submission.objects.filter(
        participant_team_id=team_id, is_public=True, ignore_submission=False
    )


def confirm_replacement(team_id, phase, confirmed, *, exclude=None):
    """Refuse to replace a public entry the team has not been shown.

    EvalAI's selection code then makes the change, and orders it against
    uploads that are still on their way to the queue.
    """
    existing = list(
        public_entries(team_id)
        .filter(challenge_phase=phase)
        .exclude(pk=exclude)
        .values_list("pk", flat=True)[:2]
    )
    if existing and (len(existing) != 1 or str(existing[0]) != str(confirmed)):
        raise Conflict(
            "The current public entry changed. Reload and confirm the replacement."
        )


def visibility(entry, data):
    phase = entry.challenge_phase
    if not phase.leaderboard_public or entry.status not in READY:
        raise Conflict(
            "Only evaluated entries on a public leaderboard can change visibility."
        )
    visible = strict_bool(data, "is_public")
    if visible and phase.is_restricted_to_select_one_submission:
        confirm_replacement(
            entry.participant_team_id,
            phase,
            data.get("replace"),
            exclude=entry.pk,
        )
    form = SubmissionEditSerializer(
        entry, data={"is_public": visible}, partial=True
    )
    form.is_valid(raise_exception=True)
    save_submission_selection(form, entry.participant_team, phase, entry.pk)


@member_api("PATCH")
@transaction.atomic
def entry_action(request, cid, sid):
    challenge = challenge_for(cid, lock=True)
    # EvalAI's selection code locks the team before the submission. Leave the
    # submission to it, so that two requests cannot wait for each other.
    entry, host, own = accessible_entry(
        request.user, challenge, sid, lock="is_public" not in request.data
    )
    if not challenge.is_active:
        raise Conflict("This challenge is inactive.")
    if not host and not entry.challenge_phase.is_public:
        raise PermissionDenied()
    data = request.data
    fields = set(data)
    if not fields:
        raise ValidationError("No changes supplied.")
    if fields <= METADATA and own:
        validate_links(data)
        if "submission_metadata" in data:
            data = {
                **data,
                "submission_metadata": phase_answers(
                    entry.challenge_phase, data["submission_metadata"]
                ),
            }
        serializer = SubmissionSerializer(
            entry, data=data, partial=True, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
    elif own and "is_public" in fields and fields <= {"is_public", "replace"}:
        visibility(entry, data)
    elif fields == {"is_baseline"} and host and own and entry.status in READY:
        entry.is_baseline = strict_bool(data, "is_baseline")
        entry.save(update_fields=["is_baseline"])
    elif fields == {"is_flagged"} and host and entry.status in READY:
        entry.is_flagged = strict_bool(data, "is_flagged")
        entry.save(update_fields=["is_flagged"])
        action = "Flagged" if entry.is_flagged else "Unflagged"
        record(challenge, request.user, f"{action} submission #{entry.pk}")
    elif fields == {"is_verified_by_host"} and host and entry.status in READY:
        entry.is_verified_by_host = strict_bool(data, "is_verified_by_host")
        entry.save(update_fields=["is_verified_by_host"])
    elif data == {"status": Submission.CANCELLED} and (
        own or (host and challenge.allow_host_cancel_submissions)
    ):
        if entry.status not in PENDING or (
            entry.status != Submission.SUBMITTED
            and not challenge.allow_cancel_running_submissions
        ):
            raise Conflict("The submission can no longer be cancelled.")
        entry.status = Submission.CANCELLED
        entry.save(update_fields=["status"])
    else:
        raise PermissionDenied(
            "This change is unavailable for this submission."
        )
    return Response({"id": entry.pk})
