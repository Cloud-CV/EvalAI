"""Submission lists and exports share a paginated, role-scoped projection."""

from collections import defaultdict

from base.utils import paginated_queryset
from challenges.models import (
    ChallengePhase,
    ChallengePhaseSplit,
    LeaderboardData,
)
from challenges.queryset import get_submissions_queryset
from django.db.models import Count, F
from django.http import Http404
from django.shortcuts import get_object_or_404
from jobs.filters import SubmissionFilter
from jobs.models import Submission
from jobs.utils import (
    reorder_submissions_comparator,
    reorder_submissions_comparator_to_key,
)
from participants.models import Participant
from rest_framework import serializers
from rest_framework.response import Response

from .access import (
    challenge_for,
    is_host,
    member_api,
    require_host,
    require_team,
)
from .entries import DOWNLOADS, HOST_DOWNLOADS, PENDING, READY


class HistoryFilters(serializers.Serializer):
    scope = serializers.ChoiceField(choices=("mine", "all"), default="mine")
    team = serializers.CharField(required=False, max_length=200)
    method = serializers.CharField(required=False, max_length=200)
    entry = serializers.IntegerField(
        required=False, min_value=1, max_value=2147483647
    )
    status = serializers.ChoiceField(
        required=False,
        choices=(
            *Submission.STATUS_OPTIONS,
            ("in_progress", "In progress"),
            ("other", "Other"),
        ),
    )


def by_filters(rows, filters):
    if "team" in filters:
        rows = SubmissionFilter(
            {"participant_team__team_name": filters["team"]}, queryset=rows
        ).qs
    if "method" in filters:
        rows = rows.filter(method_name__icontains=filters["method"])
    if "entry" in filters:
        rows = rows.filter(pk=filters["entry"])
    status = filters.get("status")
    if status == "in_progress":
        rows = rows.filter(status__in=PENDING)
    elif status == "other":
        # Include partially evaluated and any future non-terminal states
        # outside the three named buckets, using the same rule as the chart.
        rows = rows.exclude(
            status__in=PENDING | {Submission.FINISHED, Submission.FAILED}
        )
    elif status:
        rows = rows.filter(status=status)
    return rows


def page_for(request, rows, all_teams):
    if all_teams:
        return paginated_queryset(rows, request)
    # Match jobs.views.challenge_submission, including the in-progress queue order.
    order = sorted(
        rows.select_related(None)
        .prefetch_related(None)
        .only("pk", "status", "submitted_at"),
        key=reorder_submissions_comparator_to_key(
            reorder_submissions_comparator
        ),
    )
    paginator, page = paginated_queryset(order, request)
    details = {
        item.pk: item for item in rows.filter(pk__in=[e.pk for e in page])
    }
    return paginator, [details[r.pk] for r in page if r.pk in details]


def visible_scores(phase, page, host):
    scores = defaultdict(list)
    visibility = [
        ChallengePhaseSplit.PUBLIC,
        ChallengePhaseSplit.OWNER_AND_HOST,
    ]
    if host:
        visibility.append(ChallengePhaseSplit.HOST)
    rows = (
        LeaderboardData.objects.filter(
            submission_id__in=[
                entry.pk for entry in page if entry.status in READY
            ],
            challenge_phase_split__challenge_phase=phase,
            challenge_phase_split__visibility__in=visibility,
            challenge_phase_split__show_scores_on_leaderboard=True,
            leaderboard_id=F("challenge_phase_split__leaderboard_id"),
            is_disabled=False,
        )
        .select_related("leaderboard", "challenge_phase_split__dataset_split")
        .order_by("challenge_phase_split_id")
    )
    for row in rows:
        split = row.challenge_phase_split
        if not isinstance(row.result, dict) or not isinstance(
            row.leaderboard.schema, dict
        ):
            continue
        errors = row.error if isinstance(row.error, dict) else {}
        for metric in row.leaderboard.schema.get("labels", []):
            if isinstance(metric, str) and metric in row.result:
                scores[row.submission_id].append(
                    {
                        "split": split.dataset_split.name,
                        "split_id": split.pk,
                        "metric": metric,
                        "value": row.result[metric],
                        "error": errors.get("error_" + metric),
                        "precision": split.leaderboard_decimal_precision,
                    }
                )
    return scores


def describe(entry, scores, all_teams, host):
    # Files are capability indicators. The download views recheck membership at read time.
    fields = DOWNLOADS | HOST_DOWNLOADS if host else DOWNLOADS
    if not host and entry.challenge_phase.disable_logs:
        fields = fields - {"stdout_file", "stderr_file"}
    data = {
        key: getattr(entry, key)
        for key in (
            "id",
            "status",
            "method_name",
            "method_description",
            "project_url",
            "publication_url",
            "submission_metadata",
            "is_public",
            "is_flagged",
            "is_baseline",
            "is_verified_by_host",
            "submitted_at",
            "execution_time",
            "rerun_resumed_at",
        )
    }
    data.update(
        participant_team=entry.participant_team.team_name,
        created_by=entry.created_by.username,
        scores=scores,
        **{field: bool(getattr(entry, field)) for field in fields},
    )
    if all_teams:
        users = [
            p.user
            for p in entry.participant_team.participants.all()
            if p.status in (Participant.ACCEPTED, Participant.SELF)
        ]
        data.update(
            submission_number=entry.submission_number,
            participant_team_members=[u.username for u in users],
            participant_team_members_affiliations=[
                getattr(getattr(u, "profile", None), "affiliation", "")
                for u in users
            ],
            participant_team_members_email_ids=[u.email for u in users],
        )
    return data


@member_api("GET")
def history(request, cid, pid):
    challenge = challenge_for(cid)
    phase = get_object_or_404(ChallengePhase, pk=pid, challenge=challenge)
    query = HistoryFilters(data=request.query_params)
    query.is_valid(raise_exception=True)
    filters = query.validated_data
    all_teams = filters["scope"] == "all"
    rows = get_submissions_queryset(phase)
    if all_teams:
        require_host(request.user, challenge)
        host = True
    else:
        team_id = require_team(request.user, challenge)
        host = is_host(request.user, challenge)
        if not phase.is_public and not host:
            raise Http404
        rows = rows.filter(participant_team_id=team_id).prefetch_related(None)
    rows = by_filters(rows, filters).order_by("-submitted_at", "-id")
    paginator, page = page_for(request, rows, all_teams)
    scores = visible_scores(phase, page, host)
    return paginator.get_paginated_response(
        [describe(r, scores[r.pk], all_teams, host) for r in page]
    )


@member_api("GET")
def counts(request, cid):
    challenge = challenge_for(cid)
    require_host(request.user, challenge)
    totals = defaultdict(dict)
    for row in (
        Submission.objects.filter(
            challenge_phase__challenge=challenge, ignore_submission=False
        )
        .values("challenge_phase_id", "status")
        .annotate(count=Count("pk"))
    ):
        totals[row["challenge_phase_id"]][row["status"]] = row["count"]
    return Response(dict(totals))
