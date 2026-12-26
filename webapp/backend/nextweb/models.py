"""Data added by the migrated UI. Existing EvalAI tables remain authoritative."""

from django.conf import settings
from django.db import models

if hasattr(models, "JSONField"):
    JSONField = models.JSONField
else:
    from django.contrib.postgres.fields import JSONField


class HostChange(models.Model):
    challenge = models.ForeignKey(
        "challenges.Challenge", on_delete=models.CASCADE
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    event = models.CharField(max_length=500)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class Post(models.Model):
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    host = models.BooleanField(default=False)
    body = models.TextField(max_length=4000)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class Topic(Post):
    challenge = models.ForeignKey(
        "challenges.Challenge", on_delete=models.CASCADE
    )
    phase = models.ForeignKey(
        "challenges.ChallengePhase", on_delete=models.CASCADE, null=True
    )
    title = models.CharField(max_length=160)
    pinned = models.ForeignKey(
        "Reply", on_delete=models.SET_NULL, null=True, related_name="+"
    )
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["challenge", "-updated"])]


class Reply(Post):
    topic = models.ForeignKey(
        Topic, on_delete=models.CASCADE, related_name="replies"
    )


class Announcement(models.Model):
    challenge = models.ForeignKey(
        "challenges.Challenge", on_delete=models.CASCADE
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    subject = models.CharField(max_length=150)
    body = models.TextField()
    audience = models.CharField(max_length=16)
    revision = models.CharField(max_length=64)
    teams = models.PositiveIntegerField()
    skipped_teams = models.TextField(default="[]")
    tested = models.DateTimeField(auto_now_add=True)
    confirmed = models.DateTimeField(null=True)


class Delivery(models.Model):
    announcement = models.ForeignKey(
        Announcement, related_name="deliveries", on_delete=models.CASCADE
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    address_digest = models.CharField(max_length=64)
    state = models.CharField(max_length=16, db_index=True, default="queued")
    processed = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["announcement", "address_digest"],
                name="nextweb_one_delivery_per_address",
            )
        ]


class EvaluationRun(models.Model):
    challenge = models.ForeignKey(
        "challenges.Challenge", on_delete=models.CASCADE
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    source = models.ForeignKey(
        "challenges.ChallengePhase", on_delete=models.CASCADE, related_name="+"
    )
    target = models.ForeignKey(
        "challenges.ChallengePhase", on_delete=models.CASCADE, related_name="+"
    )
    kind = models.CharField(max_length=20)
    evaluator = models.CharField(max_length=128)
    revision = models.CharField(max_length=64)
    options = JSONField()
    configuration = JSONField()
    created = models.DateTimeField(auto_now_add=True)
    decision = models.CharField(max_length=20, blank=True)
    decided = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["challenge", "-created"])]


class RunItem(models.Model):
    run = models.ForeignKey(
        EvaluationRun, on_delete=models.CASCADE, related_name="items"
    )
    source = models.ForeignKey(
        "jobs.Submission",
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
    )
    released_entry = models.ForeignKey(
        "jobs.Submission",
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
    )
    state = models.CharField(max_length=16, db_index=True, default="pending")
    result = models.FloatField(null=True)
    detail = models.CharField(max_length=512, blank=True)
    completed = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["run", "source"], name="nextweb_one_score_per_entry"
            )
        ]


class LocalEvaluation(models.Model):
    """Immutable local strategy for a host-created challenge. Never a user-provided module."""

    challenge = models.OneToOneField(
        "challenges.Challenge",
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="local_evaluation",
    )
    kind = models.CharField(
        max_length=16, choices=[("lines", "Matching lines")]
    )
