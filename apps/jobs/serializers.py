from accounts.models import Profile
from challenges.models import ChallengePhase, LeaderboardData
from django.contrib.auth.models import User
from django.utils.functional import cached_property
from participants.models import Participant, ParticipantTeam
from rest_framework import serializers

from .artifacts import ArtifactDownloads
from .fields import SubmissionFileField
from .models import Submission


class SubmissionArtifactField(serializers.FileField):
    def to_representation(self, value):
        if not value or self.context.get("omit_downloads"):
            return None
        return self.parent.downloads.url(
            self.context.get("request"), value.instance, self.field_name
        )


class ArtifactSerializer(serializers.ModelSerializer):
    serializer_field_mapping = {
        **serializers.ModelSerializer.serializer_field_mapping,
        SubmissionFileField: SubmissionArtifactField,
    }

    @cached_property
    def downloads(self):
        return ArtifactDownloads(
            getattr(self.context.get("request"), "user", None)
        )


class SubmissionSerializer(ArtifactSerializer):
    participant_team_name = serializers.SerializerMethodField()
    execution_time = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        context = kwargs.get("context")
        if context and context.get("request").method == "POST":
            created_by = context.get("request").user
            kwargs["data"]["created_by"] = created_by.pk

            participant_team = context.get("participant_team").pk
            kwargs["data"]["participant_team"] = participant_team

            challenge_phase = context.get("challenge_phase").pk
            kwargs["data"]["challenge_phase"] = challenge_phase
            # Creation can't substitute for a host decision or a later edit.
            for field in (
                "is_baseline",
                "is_verified_by_host",
                "when_made_public",
                "ignore_submission",
                "is_flagged",
            ):
                kwargs["data"].pop(field, None)
            if context[
                "challenge_phase"
            ].is_restricted_to_select_one_submission:
                # Asynchronous URL uploads have no explicit selection.
                kwargs["data"].setdefault("is_public", False)
        if (
            context
            and context.get("request").method == "DELETE"
            and "data" in kwargs
        ):
            ignore_submission = context.get("ignore_submission")
            kwargs["data"]["ignore_submission"] = ignore_submission

        super(SubmissionSerializer, self).__init__(*args, **kwargs)

    class Meta:
        model = Submission
        # Only the server can start a new evaluation attempt.
        read_only_fields = ("rerun_resumed_at",)
        fields = (
            "id",
            "participant_team",
            "participant_team_name",
            "execution_time",
            "challenge_phase",
            "created_by",
            "status",
            "input_file",
            "submission_input_file",
            "stdout_file",
            "stderr_file",
            "environment_log_file",
            "started_at",
            "completed_at",
            "submitted_at",
            "rerun_resumed_at",
            "method_name",
            "method_description",
            "project_url",
            "publication_url",
            "is_public",
            "is_flagged",
            "ignore_submission",
            "submission_result_file",
            "when_made_public",
            "is_baseline",
            "job_name",
            "submission_metadata",
            "is_verified_by_host",
            "endpoint_url",
            "endpoint_model",
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        challenge_phase = self.context.get("challenge_phase")
        if (
            challenge_phase is not None
            and not challenge_phase.challenge.is_endpoint_evaluation
            and (attrs.get("endpoint_url") or attrs.get("endpoint_model"))
        ):
            raise serializers.ValidationError(
                "Endpoint fields are only allowed for API-endpoint "
                "evaluation challenges."
            )
        return attrs

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        if not self.downloads.is_host(instance):
            ret.pop("environment_log_file", None)
        return ret

    def get_participant_team_name(self, obj):
        return obj.participant_team.team_name

    def get_execution_time(self, obj):
        return obj.execution_time


def save_submission_fields(instance, validated_data):
    """Write only the fields owned by this request, even on a stale instance."""
    if validated_data:
        for name, value in validated_data.items():
            setattr(instance, name, value)
        instance.save(update_fields=[*validated_data, "modified_at"])
    return instance


class SubmissionEditSerializer(serializers.ModelSerializer):
    """Fields owned by the submission metadata and visibility endpoint."""

    class Meta:
        model = Submission
        details = (
            "method_name",
            "method_description",
            "publication_url",
            "project_url",
            "submission_metadata",
        )
        fields = details + ("is_public", "is_baseline")

    def validate(self, attrs):
        if self.initial_data.keys() - self.fields.keys():
            raise serializers.ValidationError("Unsupported submission field.")
        return attrs

    def update(self, instance, validated_data):
        return save_submission_fields(instance, validated_data)


class SubmissionMetadataSerializer(SubmissionEditSerializer):
    """Metadata, cancellation and host verification never edit visibility."""

    class Meta:
        model = Submission
        fields = SubmissionEditSerializer.Meta.details + (
            "status",
            "is_verified_by_host",
        )

    def validate_is_verified_by_host(self, value):
        if not self.context.get("is_host"):
            raise serializers.ValidationError(
                "Only a host can verify submissions."
            )
        return value

    def validate_status(self, value):
        if value != Submission.CANCELLED or self.instance.status not in (
            Submission.SUBMITTED,
            Submission.SUBMITTING,
            Submission.RESUMING,
            Submission.QUEUED,
            Submission.RUNNING,
            Submission.CANCELLED,
        ):
            raise serializers.ValidationError(
                "Only pending submissions can be cancelled."
            )
        return value


class LeaderboardDataSerializer(serializers.ModelSerializer):
    participant_team_name = serializers.SerializerMethodField()
    leaderboard_schema = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        super(LeaderboardDataSerializer, self).__init__(*args, **kwargs)

    class Meta:
        model = LeaderboardData
        fields = (
            "id",
            "participant_team_name",
            "challenge_phase_split",
            "leaderboard_schema",
            "result",
            "error",
        )

    def get_participant_team_name(self, obj):
        return obj.submission.participant_team.team_name

    def get_leaderboard_schema(self, obj):
        return obj.leaderboard.schema


class ChallengeSubmissionManagementSerializer(ArtifactSerializer):
    participant_team = serializers.SerializerMethodField()
    challenge_phase = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()
    participant_team_members_email_ids = serializers.SerializerMethodField()
    participant_team_members_affiliations = serializers.SerializerMethodField()
    created_at = serializers.SerializerMethodField()
    participant_team_members = serializers.SerializerMethodField()

    class Meta:
        model = Submission
        fields = (
            "id",
            "participant_team",
            "challenge_phase",
            "created_by",
            "status",
            "is_public",
            "is_flagged",
            "submission_number",
            "submitted_at",
            "rerun_resumed_at",
            "execution_time",
            "input_file",
            "submission_input_file",
            "stdout_file",
            "stderr_file",
            "environment_log_file",
            "submission_result_file",
            "submission_metadata_file",
            "participant_team_members_email_ids",
            "participant_team_members_affiliations",
            "created_at",
            "method_name",
            "participant_team_members",
            "submission_metadata",
            "method_description",
            "publication_url",
            "project_url",
            "is_verified_by_host",
            "endpoint_url",
            "endpoint_model",
        )

    def get_participant_team(self, obj):
        return obj.participant_team.team_name

    def get_challenge_phase(self, obj):
        return obj.challenge_phase.name

    def get_created_by(self, obj):
        return obj.created_by.username

    def get_participant_team_members_email_ids(self, obj):
        try:
            participant_team = ParticipantTeam.objects.get(
                team_name=obj.participant_team.team_name
            )
        except ParticipantTeam.DoesNotExist:
            return "Participant team does not exist"

        participant_ids = Participant.objects.filter(
            team=participant_team
        ).values_list("user_id", flat=True)
        return list(
            User.objects.filter(id__in=participant_ids).values_list(
                "email", flat=True
            )
        )

    def get_created_at(self, obj):
        return obj.created_at

    def get_participant_team_members(self, obj):
        try:
            participant_team = ParticipantTeam.objects.get(
                team_name=obj.participant_team.team_name
            )
        except ParticipantTeam.DoesNotExist:
            return "Participant team does not exist"

        participant_ids = Participant.objects.filter(
            team=participant_team
        ).values_list("user_id", flat=True)
        return list(
            User.objects.filter(id__in=participant_ids).values(
                "username", "email"
            )
        )

    def get_participant_team_members_affiliations(self, obj):
        try:
            participant_team = ParticipantTeam.objects.get(
                team_name=obj.participant_team.team_name
            )
        except ParticipantTeam.DoesNotExist:
            return "Participant team does not exist"

        participant_ids = Participant.objects.filter(
            team=participant_team
        ).values_list("user_id", flat=True)
        users = User.objects.filter(id__in=participant_ids)
        return [
            Profile.objects.get_or_create(user=user)[0].affiliation
            for user in users
        ]


class SubmissionCount(object):
    def __init__(self, submission_count):
        self.submission_count = submission_count


class SubmissionCountSerializer(serializers.Serializer):
    submission_count = serializers.IntegerField()


class LastSubmissionDateTime(object):
    def __init__(self, last_submission_datetime):
        self.last_submission_datetime = last_submission_datetime


class LastSubmissionDateTimeSerializer(serializers.Serializer):
    last_submission_datetime = serializers.DateTimeField()


class CreateLeaderboardDataSerializer(serializers.ModelSerializer):
    def __init__(self, *args, **kwargs):
        context = kwargs.get("context")
        if context and context.get("request").method == "PUT":
            challenge_phase_split = context.get("challenge_phase_split")
            kwargs["data"]["challenge_phase_split"] = challenge_phase_split.pk

            submission = context.get("submission").pk
            kwargs["data"]["submission"] = submission

            kwargs["data"]["leaderboard"] = (
                challenge_phase_split.leaderboard.pk
            )

        super(CreateLeaderboardDataSerializer, self).__init__(*args, **kwargs)

    class Meta:
        model = LeaderboardData
        fields = (
            "challenge_phase_split",
            "submission",
            "result",
            "leaderboard",
        )


class RemainingSubmissionDataSerializer(serializers.ModelSerializer):
    limits = serializers.SerializerMethodField()

    class Meta:
        model = ChallengePhase
        fields = ("slug", "name", "start_date", "end_date", "limits", "id")

    def get_limits(self, obj):
        return self.context.get("limits")
