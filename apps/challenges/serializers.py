import copy

from accounts.serializers import UserDetailsSerializer
from challenges.constants import (
    DEFAULT_WORKER_PYTHON_VERSION,
    SUPPORTED_WORKER_PYTHON_VERSIONS,
)
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from hosts.serializers import ChallengeHostTeamSerializer
from hosts.utils import get_challenge_host_teams_for_user
from rest_framework import serializers

from evalai.worker_logs import WorkerLogRedactor

from .endpoint_eval_config import (
    validate_endpoint_eval_config,
    validate_endpoint_evaluation_mode,
)
from .models import (
    Challenge,
    ChallengeConfiguration,
    ChallengeEvaluationCluster,
    ChallengePhase,
    ChallengePhaseSplit,
    ChallengePrize,
    ChallengeSponsor,
    ChallengeTemplate,
    DatasetSplit,
    Leaderboard,
    LeaderboardData,
    PWCChallengeLeaderboard,
    StarChallenge,
    UserInvitation,
)

# Challenge fields only the challenge's hosts and EvalAI staff may read. The
# challenge endpoints are public, so everyone else gets the challenge without
# them: banned participants' emails, the evaluation module's traceback, and
# the worker, job and queue setup.
HOST_ONLY_CHALLENGE_FIELDS = (
    "allowed_email_domains",
    "blocked_email_domains",
    "banned_email_ids",
    "is_approval_requested",
    "workers",
    "queue",
    "worker_cpu_cores",
    "worker_memory",
    "cpu_only_jobs",
    "job_cpu_cores",
    "job_memory",
    "uses_ec2_worker",
    "ec2_storage",
    "ephemeral_storage",
    "evaluation_module_error",
    "worker_image_url",
    "worker_python_version",
    "worker_instance_type",
    "sqs_retention_period",
    "use_fifo_sqs",
    "github_repository",
    "github_branch",
)

# The same for phases, whose endpoints are public too: the emails of the
# participants allowed to submit.
HOST_ONLY_PHASE_FIELDS = ("allowed_email_ids",)


class HostOnlyFieldsMixin:
    def _can_read_host_only_fields(self, challenge):
        # Without a request there is no reader to check, so show the fields
        # to no one: a caller that needs them passes the request.
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or user.is_anonymous:
            return False
        if user.is_staff:
            return True
        # Look the user's host teams up once per response, not per challenge.
        root = self.root
        if not hasattr(root, "_host_team_ids"):
            root._host_team_ids = set(get_challenge_host_teams_for_user(user))
        return challenge.creator_id in root._host_team_ids


class ChallengeSerializer(HostOnlyFieldsMixin, serializers.ModelSerializer):
    is_active = serializers.ReadOnlyField()
    domain_name = serializers.SerializerMethodField()

    def get_domain_name(self, obj):
        return obj.get_domain_display()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self._can_read_host_only_fields(instance):
            for field in HOST_ONLY_CHALLENGE_FIELDS:
                data.pop(field, None)
        elif data.get("evaluation_module_error"):
            redact = WorkerLogRedactor(
                (instance.aws_access_key_id, instance.aws_secret_access_key)
            )
            data["evaluation_module_error"] = redact(
                data["evaluation_module_error"]
            )
        return data

    def validate_worker_python_version(self, value):
        if value in (None, ""):
            return DEFAULT_WORKER_PYTHON_VERSION
        if value not in SUPPORTED_WORKER_PYTHON_VERSIONS:
            raise serializers.ValidationError(
                "Unsupported worker_python_version. Use one of: {}".format(
                    ", ".join(SUPPORTED_WORKER_PYTHON_VERSIONS)
                )
            )
        return value

    def validate_worker_image_url(self, value):
        if value in (None, ""):
            return value
        from .worker_utils import is_allowed_worker_image_url

        if not is_allowed_worker_image_url(value):
            raise serializers.ValidationError(
                "worker_image_url must be an EC2 AMI (ami-...) or an EvalAI "
                "ECR image in this AWS account (evalai-* repositories)."
            )
        return value

    def validate_use_fifo_sqs(self, value):
        if (
            self.instance
            and self.instance.pk
            and value != self.instance.use_fifo_sqs
        ):
            raise serializers.ValidationError(
                "use_fifo_sqs cannot be changed after the challenge queue "
                "has been created."
            )
        return value

    def create(self, validated_data):
        validated_data.setdefault(
            "worker_python_version", DEFAULT_WORKER_PYTHON_VERSION
        )
        return super().create(validated_data)

    def __init__(self, *args, **kwargs):
        super(ChallengeSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if (
            context
            and context.get("request").method != "GET"
            and "data" in kwargs
        ):
            challenge_host_team = context.get("challenge_host_team")
            kwargs["data"]["creator"] = challenge_host_team.pk
        else:
            self.fields["creator"] = ChallengeHostTeamSerializer()

    class Meta:
        model = Challenge
        fields = (
            "id",
            "title",
            "short_description",
            "description",
            "terms_and_conditions",
            "submission_guidelines",
            "evaluation_details",
            "image",
            "start_date",
            "end_date",
            "creator",
            "domain",
            "domain_name",
            "challenge_usage_type",
            "list_tags",
            "has_prize",
            "has_sponsors",
            "published",
            "submission_time_limit",
            "is_registration_open",
            "enable_forum",
            "anonymous_leaderboard",
            "manual_participant_approval",
            "is_active",
            "leaderboard_description",
            "allowed_email_domains",
            "blocked_email_domains",
            "banned_email_ids",
            "require_complete_profile",
            "max_team_members",
            "approved_by_admin",
            "is_approval_requested",
            "forum_url",
            "is_docker_based",
            "is_static_dataset_code_upload",
            "is_endpoint_evaluation",
            "endpoint_eval_config",
            "slug",
            "max_docker_image_size",
            "cli_version",
            "remote_evaluation",
            "allow_resuming_submissions",
            "allow_host_cancel_submissions",
            "allow_cancel_running_submissions",
            "allow_participants_resubmissions",
            "workers",
            "created_at",
            "queue",
            "worker_cpu_cores",
            "worker_memory",
            "cpu_only_jobs",
            "job_cpu_cores",
            "job_memory",
            "uses_ec2_worker",
            "ec2_storage",
            "ephemeral_storage",
            "evaluation_module_error",
            "worker_image_url",
            "worker_python_version",
            "worker_instance_type",
            "sqs_retention_period",
            "use_fifo_sqs",
            "github_repository",
            "github_branch",
            "is_frozen",
            "is_submission_paused",
        )


class ChallengePhaseSerializer(
    HostOnlyFieldsMixin, serializers.ModelSerializer
):
    is_active = serializers.ReadOnlyField()

    def __init__(self, *args, **kwargs):
        super(ChallengePhaseSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            challenge = context.get("challenge")
            if challenge:
                kwargs["data"]["challenge"] = challenge.pk

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self._can_read_host_only_fields(instance.challenge):
            for field in HOST_ONLY_PHASE_FIELDS:
                data.pop(field, None)
        return data

    class Meta:
        model = ChallengePhase
        fields = (
            "id",
            "name",
            "description",
            "leaderboard_public",
            "start_date",
            "end_date",
            "challenge",
            "max_submissions_per_day",
            "max_submissions_per_month",
            "max_submissions",
            "submission_artifact_retention_policy",
            "is_public",
            "is_active",
            "codename",
            "slug",
            "max_concurrent_submissions_allowed",
            "is_restricted_to_select_one_submission",
            "submission_meta_attributes",
            "is_partial_submission_evaluation_enabled",
            "allowed_submission_file_types",
            "default_submission_meta_attributes",
            "allowed_email_ids",
            "is_submission_public",
            "disable_logs",
            "is_submission_paused",
        )


class ChallengeTemplateSerializer(serializers.ModelSerializer):
    def __init__(self, *args, **kwargs):
        super(ChallengeTemplateSerializer, self).__init__(*args, **kwargs)

    class Meta:
        model = ChallengeTemplate
        fields = (
            "id",
            "title",
            "image",
            "dataset",
            "eval_metrics",
            "phases",
            "splits",
        )


class DatasetSplitSerializer(serializers.ModelSerializer):
    def __init__(self, *args, **kwargs):
        super(DatasetSplitSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            config_id = context.get("config_id")
            if config_id:
                kwargs["data"]["config_id"] = config_id

    class Meta:
        model = DatasetSplit
        fields = ("id", "name", "codename", "config_id")


class ChallengePhaseSplitSerializer(serializers.ModelSerializer):
    """Serialize the ChallengePhaseSplits Model"""

    dataset_split_name = serializers.SerializerMethodField()
    challenge_phase_name = serializers.SerializerMethodField()
    leaderboard_schema = serializers.SerializerMethodField()

    class Meta:
        model = ChallengePhaseSplit
        fields = (
            "id",
            "dataset_split",
            "challenge_phase",
            "challenge_phase_name",
            "dataset_split_name",
            "visibility",
            "show_leaderboard_by_latest_submission",
            "show_execution_time",
            "show_scores_on_leaderboard",
            "leaderboard_schema",
            "is_multi_metric_leaderboard",
        )

    def get_leaderboard_schema(self, obj):
        return obj.leaderboard.schema

    def get_dataset_split_name(self, obj):
        return obj.dataset_split.name

    def get_challenge_phase_name(self, obj):
        return obj.challenge_phase.name


class ChallengeConfigSerializer(serializers.ModelSerializer):
    """
    Serialize the ChallengeConfiguration Model.
    """

    def __init__(self, *args, **kwargs):
        super(ChallengeConfigSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            request = context.get("request")
            kwargs["data"]["user"] = request.user.pk

    @classmethod
    def get_config(cls, challenge_queryset, data, request):
        """
        Get a serializer for creating or updating a ChallengeConfiguration.

        If a challenge exists in the queryset and has an existing ChallengeConfiguration,
        returns a serializer for updating. Otherwise, returns a serializer for creating.

        Arguments:
            challenge_queryset {QuerySet} -- QuerySet of challenges (filtered by github_repository)
            data {dict} -- Request data containing zip_configuration
            request {Request} -- The HTTP request object

        Returns:
            ChallengeConfigSerializer -- Serializer instance configured for create or update
        """
        existing_challenge_config = None
        if challenge_queryset:
            challenge = challenge_queryset[0]
            existing_challenge_config = ChallengeConfiguration.objects.filter(
                challenge=challenge.pk
            ).first()

        if existing_challenge_config:
            return cls(
                existing_challenge_config,
                data=data,
                context={"request": request},
            )
        else:
            return cls(data=data, context={"request": request})

    class Meta:
        model = ChallengeConfiguration
        fields = ("zip_configuration", "user")


class LeaderboardSerializer(serializers.ModelSerializer):
    """
    Serialize the Leaderboard Model.
    """

    def __init__(self, *args, **kwargs):
        super(LeaderboardSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            config_id = context.get("config_id")
            if config_id:
                kwargs["data"]["config_id"] = config_id

    class Meta:
        model = Leaderboard
        fields = ("id", "schema", "config_id")


class ZipChallengeSerializer(ChallengeSerializer):
    """
    Serializer used for creating challenge through zip file.
    """

    def __init__(self, *args, **kwargs):
        super(ZipChallengeSerializer, self).__init__(*args, **kwargs)

        context = kwargs.get("context")
        if context:
            image = context.get("image")
            if image:
                kwargs["data"]["image"] = image
            evaluation_script = context.get("evaluation_script")
            if evaluation_script:
                kwargs["data"]["evaluation_script"] = evaluation_script
            github_repository = context.get("github_repository")
            if github_repository:
                kwargs["data"]["github_repository"] = github_repository
            github_branch = context.get("github_branch")
            if github_branch:
                kwargs["data"]["github_branch"] = github_branch

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = self.instance
        is_endpoint = attrs.get(
            "is_endpoint_evaluation",
            getattr(instance, "is_endpoint_evaluation", False),
        )
        remote_eval = attrs.get(
            "remote_evaluation",
            getattr(instance, "remote_evaluation", False),
        )
        is_docker = attrs.get(
            "is_docker_based",
            getattr(instance, "is_docker_based", False),
        )
        is_static = attrs.get(
            "is_static_dataset_code_upload",
            getattr(instance, "is_static_dataset_code_upload", False),
        )
        try:
            validate_endpoint_evaluation_mode(
                is_endpoint,
                remote_evaluation=remote_eval,
                is_docker_based=is_docker,
                is_static_dataset_code_upload=is_static,
            )
            has_config = "endpoint_eval_config" in attrs
            if not is_endpoint and not has_config:
                config = None
            else:
                config = attrs.get(
                    "endpoint_eval_config",
                    getattr(instance, "endpoint_eval_config", None),
                )
            normalized = validate_endpoint_eval_config(
                config,
                is_endpoint_evaluation=is_endpoint,
            )
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from None
        if (
            instance is not None
            and instance.pk is not None
            and bool(is_endpoint) != bool(instance.is_endpoint_evaluation)
        ):
            from jobs.models import Submission

            active_statuses = (
                Submission.SUBMITTED,
                Submission.SUBMITTING,
                Submission.RESUMING,
                Submission.QUEUED,
                Submission.RUNNING,
            )
            if Submission.objects.filter(
                challenge_phase__challenge_id=instance.pk,
                status__in=active_statuses,
            ).exists():
                raise serializers.ValidationError(
                    "Cannot change is_endpoint_evaluation while submissions "
                    "are queued or running."
                )
        if (
            is_endpoint
            or has_config
            or (
                instance is not None
                and getattr(instance, "endpoint_eval_config", None) is not None
            )
        ):
            attrs["endpoint_eval_config"] = normalized
        return attrs

    def update(self, instance, validated_data):
        if "is_endpoint_evaluation" in validated_data:
            with transaction.atomic():
                locked = Challenge.objects.select_for_update().get(
                    pk=instance.pk
                )
                new_mode = bool(validated_data["is_endpoint_evaluation"])
                if new_mode != bool(locked.is_endpoint_evaluation):
                    from jobs.models import Submission

                    active_statuses = (
                        Submission.SUBMITTED,
                        Submission.SUBMITTING,
                        Submission.RESUMING,
                        Submission.QUEUED,
                        Submission.RUNNING,
                    )
                    if Submission.objects.filter(
                        challenge_phase__challenge_id=locked.pk,
                        status__in=active_statuses,
                    ).exists():
                        raise serializers.ValidationError(
                            "Cannot change is_endpoint_evaluation while "
                            "submissions are queued or running."
                        )
                return super().update(locked, validated_data)
        return super().update(instance, validated_data)

    class Meta:
        model = Challenge
        fields = (
            "id",
            "title",
            "short_description",
            "description",
            "terms_and_conditions",
            "submission_guidelines",
            "start_date",
            "end_date",
            "creator",
            "evaluation_details",
            "published",
            "challenge_usage_type",
            "submission_time_limit",
            "is_registration_open",
            "enable_forum",
            "anonymous_leaderboard",
            "leaderboard_description",
            "image",
            "is_active",
            "evaluation_script",
            "allowed_email_domains",
            "blocked_email_domains",
            "banned_email_ids",
            "require_complete_profile",
            "max_team_members",
            "forum_url",
            "remote_evaluation",
            "allow_resuming_submissions",
            "allow_host_cancel_submissions",
            "allow_cancel_running_submissions",
            "allow_participants_resubmissions",
            "is_docker_based",
            "is_static_dataset_code_upload",
            "is_endpoint_evaluation",
            "endpoint_eval_config",
            "slug",
            "max_docker_image_size",
            "cli_version",
            "github_repository",
            "github_branch",
            "vpc_cidr",
            "subnet_1_cidr",
            "subnet_2_cidr",
            "worker_instance_type",
            "worker_ami_type",
            "worker_disk_size",
            "worker_capacity_type",
            "worker_extra_instance_types",
            "max_worker_instance",
            "min_worker_instance",
            "desired_worker_instance",
            "cpu_only_jobs",
            "job_cpu_cores",
            "job_memory",
            "uses_ec2_worker",
            "ec2_storage",
            "ephemeral_storage",
            "evaluation_module_error",
            "worker_image_url",
            "worker_python_version",
            "sqs_retention_period",
            "use_fifo_sqs",
        )


class ZipChallengePhaseSplitSerializer(serializers.ModelSerializer):
    """
    Serializer used for creating challenge phase split through zip file.
    """

    def __init__(self, *args, **kwargs):
        super(ZipChallengePhaseSplitSerializer, self).__init__(*args, **kwargs)

        context = kwargs.get("context")
        if context:
            exclude_fields = context.get("exclude_fields")
            if exclude_fields:
                # check to avoid exception because of invalid fields
                existing = set(self.fields.keys())
                exclude_fields = set(exclude_fields)
                for field in existing.intersection(exclude_fields):
                    self.fields.pop(field)

    class Meta:
        model = ChallengePhaseSplit
        fields = (
            "id",
            "challenge_phase",
            "dataset_split",
            "leaderboard",
            "visibility",
            "leaderboard_decimal_precision",
            "is_leaderboard_order_descending",
            "show_leaderboard_by_latest_submission",
            "show_execution_time",
            "show_scores_on_leaderboard",
        )


class ChallengePhaseCreateSerializer(serializers.ModelSerializer):
    is_active = serializers.ReadOnlyField()

    def __init__(self, *args, **kwargs):
        super(ChallengePhaseCreateSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            challenge = context.get("challenge")
            if challenge:
                kwargs["data"]["challenge"] = challenge.pk
            test_annotation = context.get("test_annotation")
            if test_annotation:
                kwargs["data"]["test_annotation"] = test_annotation
            exclude_fields = context.get("exclude_fields")
            if exclude_fields:
                # check to avoid exception because of invalid fields
                existing = set(self.fields.keys())
                exclude_fields = set(exclude_fields)
                for field in existing.intersection(exclude_fields):
                    self.fields.pop(field)
            config_id = context.get("config_id")
            if config_id:
                kwargs["data"]["config_id"] = config_id

    def create(self, validated_data):
        challenge = validated_data.get("challenge")
        if (
            challenge
            and challenge.challenge_usage_type == Challenge.INTERNAL
            and "submission_artifact_retention_policy" not in validated_data
        ):
            validated_data["submission_artifact_retention_policy"] = (
                ChallengePhase.DAYS_14
            )
        return super(ChallengePhaseCreateSerializer, self).create(
            validated_data
        )

    class Meta:
        model = ChallengePhase
        fields = (
            "id",
            "name",
            "description",
            "leaderboard_public",
            "start_date",
            "end_date",
            "challenge",
            "max_submissions_per_day",
            "max_submissions_per_month",
            "max_submissions",
            "submission_artifact_retention_policy",
            "is_public",
            "is_active",
            "is_submission_public",
            "annotations_uploaded_using_cli",
            "codename",
            "test_annotation",
            "slug",
            "max_concurrent_submissions_allowed",
            "environment_image",
            "is_restricted_to_select_one_submission",
            "submission_meta_attributes",
            "is_partial_submission_evaluation_enabled",
            "config_id",
            "allowed_submission_file_types",
            "default_submission_meta_attributes",
            "allowed_email_ids",
            "disable_logs",
            "is_submission_paused",
        )


class StarChallengeSerializer(serializers.ModelSerializer):
    count = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        super(StarChallengeSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            challenge = context.get("challenge")
            if challenge:
                kwargs["data"]["challenge"] = challenge.pk
            request = context.get("request")
            if request:
                kwargs["data"]["user"] = request.user.pk
            starred = context.get("is_starred")
            if starred:
                kwargs["data"]["is_starred"] = starred

    class Meta:
        model = StarChallenge
        fields = ("user", "challenge", "count", "is_starred")

    def get_count(self, obj):
        count = StarChallenge.objects.filter(
            challenge=obj.challenge, is_starred=True
        ).count()
        return count


class UserInvitationSerializer(serializers.ModelSerializer):
    """
    Serializer to store the invitation details
    """

    challenge_title = serializers.SerializerMethodField()
    challenge_host_team_name = serializers.SerializerMethodField()
    user_details = serializers.SerializerMethodField()

    class Meta:
        model = UserInvitation
        fields = (
            "email",
            "invitation_key",
            "status",
            "challenge",
            "user",
            "challenge_title",
            "challenge_host_team_name",
            "invited_by",
            "user_details",
        )

    def get_challenge_title(self, obj):
        return obj.challenge.title

    def get_challenge_host_team_name(self, obj):
        return obj.challenge.creator.team_name

    def get_user_details(self, obj):
        serializer = UserDetailsSerializer(obj.user)
        return serializer.data


class ChallengeInvitationAcceptSerializer(serializers.ModelSerializer):
    """
    Public serializer for challenge invitation acceptance pages.
    Does not expose invitation keys or internal user identifiers.
    """

    challenge_title = serializers.SerializerMethodField()
    challenge_host_team_name = serializers.SerializerMethodField()
    user_details = serializers.SerializerMethodField()

    class Meta:
        model = UserInvitation
        fields = (
            "email",
            "status",
            "challenge_title",
            "challenge_host_team_name",
            "user_details",
        )

    def get_challenge_title(self, obj):
        return obj.challenge.title

    def get_challenge_host_team_name(self, obj):
        return obj.challenge.creator.team_name

    def get_user_details(self, obj):
        return {"username": obj.user.username}


class ChallengeInvitationRegisterSerializer(serializers.Serializer):
    """
    Serializer for completing a pending challenge invitation.
    """

    first_name = serializers.CharField(
        max_length=150, required=False, allow_blank=True
    )
    last_name = serializers.CharField(
        max_length=150, required=False, allow_blank=True
    )
    password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        user = self.context.get("user")
        if user is not None:
            user = copy.copy(user)
            user.first_name = attrs.get("first_name", user.first_name)
            user.last_name = attrs.get("last_name", user.last_name)

        try:
            validate_password(attrs["password"], user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": exc.messages})
        return attrs


class ChallengeEvaluationClusterSerializer(serializers.ModelSerializer):
    class Meta:
        model = ChallengeEvaluationCluster
        fields = (
            "id",
            "challenge",
            "name",
            "cluster_endpoint",
            "cluster_ssl",
            "cluster_yaml",
            "kube_config",
            "eks_arn_role",
            "node_group_arn_role",
            "ecr_all_access_policy_arn",
            "vpc_id",
            "subnet_1_id",
            "subnet_2_id",
            "security_group_id",
            "internet_gateway_id",
            "route_table_id",
            "efs_id",
            "efs_security_group_id",
            "efs_creation_token",
            "efs_mount_target_ids",
        )


class PWCChallengeLeaderboardSerializer(serializers.ModelSerializer):
    challenge_id = serializers.SerializerMethodField()
    leaderboard = serializers.SerializerMethodField()
    leaderboard_decimal_precision = serializers.SerializerMethodField()
    is_leaderboard_order_descending = serializers.SerializerMethodField()

    class Meta:
        model = PWCChallengeLeaderboard
        fields = (
            "challenge_id",
            "phase_split",
            "leaderboard_decimal_precision",
            "is_leaderboard_order_descending",
            "leaderboard",
            "area",
            "task",
            "dataset",
            "enable_sync",
        )

    def get_challenge_id(self, obj):
        return obj.phase_split.challenge_phase.challenge.id

    def get_leaderboard_decimal_precision(self, obj):
        return obj.phase_split.leaderboard_decimal_precision

    def get_is_leaderboard_order_descending(self, obj):
        return obj.phase_split.is_leaderboard_order_descending

    def get_leaderboard(self, obj):
        """Get the leaderboard metrics array

        Note: PWC requires the default sorted by metric at the index '0' of the array

        Args:
            obj ([Model Class Object]): [PWCChallengeLeaderboard model object]

        Returns:
            [array]: [Leaderboard metrics for the phase split]
        """
        leaderboard_schema = obj.phase_split.leaderboard.schema
        default_order_by = leaderboard_schema["default_order_by"]
        labels = leaderboard_schema["labels"]
        default_order_by_index = labels.index(default_order_by)
        # PWC requires the default sorted by metric at the index "0" of the
        # array
        labels.insert(0, labels.pop(default_order_by_index))
        return labels


class LeaderboardDataSerializer(serializers.ModelSerializer):
    """
    Serializer to store the leaderboard data
    """

    def __init__(self, *args, **kwargs):
        super(LeaderboardDataSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            challenge_phase_split = context.get("challenge_phase_split")
            if challenge_phase_split:
                kwargs["data"]["challenge_phase_split"] = (
                    challenge_phase_split.pk
                )
            submission = context.get("submission")
            if submission:
                kwargs["data"]["submission"] = submission.pk

    class Meta:
        model = LeaderboardData
        fields = (
            "id",
            "challenge_phase_split",
            "submission",
            "leaderboard",
            "result",
            "error",
        )


class ChallengePrizeSerializer(serializers.ModelSerializer):
    """
    Serialize the ChallengePrize Model.
    """

    def __init__(self, *args, **kwargs):
        super(ChallengePrizeSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            challenge = context.get("challenge")
            if challenge:
                kwargs["data"]["challenge"] = challenge.pk

    class Meta:
        model = ChallengePrize
        fields = ("challenge", "amount", "rank", "description")


class ChallengeSponsorSerializer(serializers.ModelSerializer):
    """
    Serialize the ChallengeSponsor Model.
    """

    def __init__(self, *args, **kwargs):
        super(ChallengeSponsorSerializer, self).__init__(*args, **kwargs)
        context = kwargs.get("context")
        if context:
            challenge = context.get("challenge")
            if challenge:
                kwargs["data"]["challenge"] = challenge.pk

    class Meta:
        model = ChallengeSponsor
        fields = ("challenge", "name", "website")
