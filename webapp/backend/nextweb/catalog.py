"""Preserve EvalAI pagination and challenge fields. Keep draft access explicit."""

from base.utils import paginated_queryset
from challenges.models import Challenge
from challenges.serializers import ChallengeSerializer
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .access import host_memberships, member_api, visible_challenge
from .diagnostics import diagnostic


class Organizer(serializers.Serializer):
    id = serializers.IntegerField()
    team_name = serializers.CharField()


class Summary(serializers.ModelSerializer):
    creator = Organizer(read_only=True)
    domain_name = serializers.CharField(
        source="get_domain_display", read_only=True, allow_null=True
    )

    class Meta:
        model = Challenge
        fields = (
            "id",
            "title",
            "creator",
            "list_tags",
            "domain",
            "domain_name",
            "image",
            "short_description",
            "start_date",
            "end_date",
            "has_prize",
            "published",
            "approved_by_admin",
        )


class HostSummary(Summary):
    class Meta(Summary.Meta):
        fields = (*Summary.Meta.fields, "is_approval_requested")


def available():
    return (
        Challenge.objects.filter(is_disabled=False)
        .select_related("creator", "creator__created_by")
        .order_by("-pk")
    )


def summaries(request, rows, *, manager=False):
    serializer = HostSummary if manager else Summary
    fields = [
        field
        for field in serializer.Meta.fields
        if field not in ("creator", "domain_name")
    ]
    compact = (
        rows.select_related(None)
        .select_related("creator")
        .only(*fields, "creator__id", "creator__team_name")
    )
    paginator, items = paginated_queryset(compact, request)
    return paginator.get_paginated_response(serializer(items, many=True).data)


def public_rows(featured):
    rows = available().filter(approved_by_admin=True, published=True)
    return rows.filter(featured=True) if featured else rows


@api_view(["GET"])
@permission_classes([AllowAny])
def cards(request, featured=False):
    return summaries(request, public_rows(featured))


def page(request, rows):
    paginator, items = paginated_queryset(rows, request)
    data = ChallengeSerializer(items, many=True).data
    return paginator.get_paginated_response(data)


@api_view(["GET"])
@permission_classes([AllowAny])
def catalog(request, featured=False):
    return page(request, public_rows(featured))


@member_api("GET")
def hosted(request):
    teams = host_memberships().filter(user=request.user).values("team_name_id")
    return summaries(
        request, available().filter(creator_id__in=teams), manager=True
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def detail(request, pk):
    challenge, privileged = visible_challenge(request.user, pk)
    data = ChallengeSerializer(
        challenge, context={"request": request} if privileged else {}
    ).data
    if "evaluation_module_error" in data:
        if privileged:
            data["evaluation_module_error"] = diagnostic(
                challenge, challenge.evaluation_module_error
            )
        else:
            data.pop("evaluation_module_error")
    return Response(data)
