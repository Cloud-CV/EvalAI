"""Question threads are scoped to one challenge and an optional visible phase."""

from challenges.models import ChallengePhase
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.decorators import throttle_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from .access import WriteThrottle, challenge_for, is_host, member_api
from .models import Reply, Topic


class DiscussionThrottle(WriteThrottle):
    scope = "discussion_write"
    rate = "20/min"


class Message(serializers.Serializer):
    body = serializers.CharField(max_length=4000)


class Question(Message):
    title = serializers.CharField(max_length=160)
    phase = serializers.IntegerField(
        allow_null=True, default=None, min_value=1, max_value=2147483647
    )


class Filters(serializers.Serializer):
    q = serializers.CharField(
        required=False, allow_blank=True, max_length=100, default=""
    )
    phase = serializers.IntegerField(
        required=False, min_value=1, max_value=2147483647
    )
    sort = serializers.ChoiceField(
        choices=("recent", "replies", "unanswered"), default="recent"
    )
    page = serializers.IntegerField(min_value=1, max_value=100000, default=1)


def scope(request, cid):
    challenge = challenge_for(cid)
    host = is_host(request.user, challenge)
    if not challenge.enable_forum or not (
        host or (challenge.published and challenge.approved_by_admin)
    ):
        raise Http404
    rows = Topic.objects.filter(challenge=challenge)
    phases = ChallengePhase.objects.filter(challenge=challenge)
    if not host:
        phases = phases.filter(is_public=True)
        rows = rows.filter(Q(phase=None) | Q(phase__in=phases))
        if request.user.email.lower() in {
            address.lower() for address in challenge.banned_email_ids or []
        }:
            raise PermissionDenied()
    return rows, phases, host


def post_data(post, user):
    author = post.author
    name = "Former member"
    if author:
        name = (
            author.username
            if "@" not in author.username
            else ("Host" if post.host else "Participant")
        )
    return {
        "id": post.pk,
        "author": name,
        "host": post.host,
        "created": post.created,
        "body": post.body,
        "mine": post.author_id == user.pk,
    }


def topic_data(topic, user):
    return {
        **post_data(topic, user),
        "title": topic.title,
        "phase": topic.phase_id,
        "answered": bool(topic.pinned_id),
        "updated": topic.updated,
    }


@member_api("GET", "POST")
@throttle_classes([DiscussionThrottle])
def topics(request, cid):
    rows, phases, host = scope(request, cid)
    if request.method == "POST":
        form = Question(data=request.data)
        form.is_valid(raise_exception=True)
        values = form.validated_data
        phase = values.pop("phase")
        if phase:
            phase = get_object_or_404(phases, pk=phase)
        topic = Topic.objects.create(
            challenge_id=cid,
            phase=phase,
            author=request.user,
            host=host,
            **values,
        )
        return Response({"id": topic.pk}, status=201)
    filters = Filters(data=request.query_params)
    filters.is_valid(raise_exception=True)
    values = filters.validated_data
    query = values["q"]
    if query:
        matching = Reply.objects.filter(
            body__icontains=query, topic__challenge_id=cid
        )
        rows = rows.filter(
            Q(title__icontains=query)
            | Q(body__icontains=query)
            | Q(pk__in=matching.values("topic_id"))
        )
    if "phase" in values:
        rows = rows.filter(phase_id=values["phase"])
    rows = rows.select_related("author").annotate(reply_count=Count("replies"))
    if values["sort"] == "unanswered":
        rows = rows.filter(reply_count=0)
    order = ["-reply_count"] if values["sort"] == "replies" else []
    size = 20
    offset = (values["page"] - 1) * size
    batch = rows.order_by(*order, "-updated", "-id")[offset : offset + size]
    return Response(
        {
            "count": rows.count(),
            "results": [
                {
                    **topic_data(row, request.user),
                    "reply_count": row.reply_count,
                }
                for row in batch
            ],
        }
    )


@member_api("GET", "POST", "PATCH", "DELETE")
@throttle_classes([DiscussionThrottle])
@transaction.atomic
def thread(request, cid, tid):
    rows, _, host = scope(request, cid)
    if request.method != "GET":
        rows = rows.select_for_update()
    topic = get_object_or_404(rows, pk=tid)
    if request.method == "GET":
        result = topic_data(topic, request.user)
        result["replies"] = [
            {
                **post_data(reply, request.user),
                "pinned": topic.pinned_id == reply.pk,
            }
            for reply in topic.replies.select_related("author").order_by("id")
        ]
        result["replies"].sort(key=lambda item: not item["pinned"])
        return Response(result)
    if request.method == "POST":
        form = Message(data=request.data)
        form.is_valid(raise_exception=True)
        reply = topic.replies.create(
            author=request.user, host=host, **form.validated_data
        )
        topic.save(update_fields=["updated"])
        return Response({"id": reply.pk}, status=201)
    if request.method == "DELETE":
        if not host and (
            topic.author != request.user or topic.replies.exists()
        ):
            raise PermissionDenied(
                "Only the host can remove a discussion with replies."
            )
        topic.delete()
        return Response(status=204)
    if not host:
        raise PermissionDenied()
    key = request.data.get("pin")
    if set(request.data) != {"pin"} or (
        key is not None and (type(key) is not int or not 0 < key < 2**31)
    ):
        raise ValidationError("Choose a host answer.")
    topic.pinned = (
        get_object_or_404(topic.replies, pk=key, host=True) if key else None
    )
    topic.save(update_fields=["updated", "pinned"])
    return Response({"pin": topic.pinned_id})


@member_api("DELETE")
@transaction.atomic
def remove_reply(request, cid, tid, rid):
    rows, _, host = scope(request, cid)
    topic = get_object_or_404(rows.select_for_update(), pk=tid)
    reply = get_object_or_404(topic.replies, pk=rid)
    if not host and reply.author != request.user:
        raise PermissionDenied()
    reply.delete()
    return Response(status=204)
