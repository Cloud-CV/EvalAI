import copy
import logging

from base.admin import ImportExportTimeStampedAdmin
from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.helpers import ActionForm

from .admin_filters import ChallengeFilter
from .aws_utils import (
    delete_workers,
    get_worker_quota_errors,
    recreate_eks_nodegroup,
    refresh_worker_task_definitions,
    restart_workers,
    scale_workers,
    start_workers,
    stop_workers,
)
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

logger = logging.getLogger(__name__)

# Worker settings that decide which EC2 vCPU quota the nodes count against.
WORKER_QUOTA_FIELDS = (
    "worker_capacity_type",
    "worker_instance_type",
    "worker_extra_instance_types",
)

# Settings that decide which AWS account and region that quota is read from.
AWS_ACCOUNT_FIELDS = (
    "use_host_credentials",
    "aws_account_id",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_region",
)


class UpdateNumOfWorkersForm(ActionForm):
    label = "Number of workers. (Enter a whole number while scaling. Otherwise, ignore.)"
    num_of_tasks = forms.IntegerField(initial=-1, label=label, required=False)


class ChallengeAdminForm(forms.ModelForm):
    """
    The challenge form, refusing worker settings the AWS account cannot run.

    Saving a worker setting recreates the challenge's EKS nodegroup. One
    whose instance type the account's vCPU quota does not cover is created
    without error, but its nodes never start. The save is refused here,
    where the admin sees why, before the nodegroup is replaced.
    """

    class Meta:
        model = Challenge
        fields = "__all__"

    def clean(self):
        cleaned_data = super().clean()
        is_endpoint = cleaned_data.get(
            "is_endpoint_evaluation",
            getattr(self.instance, "is_endpoint_evaluation", False),
        )
        remote_eval = cleaned_data.get(
            "remote_evaluation",
            getattr(self.instance, "remote_evaluation", False),
        )
        is_docker = cleaned_data.get(
            "is_docker_based",
            getattr(self.instance, "is_docker_based", False),
        )
        is_static = cleaned_data.get(
            "is_static_dataset_code_upload",
            getattr(self.instance, "is_static_dataset_code_upload", False),
        )
        has_config = "endpoint_eval_config" in cleaned_data
        if not is_endpoint and not (
            has_config and "endpoint_eval_config" in self.changed_data
        ):
            config = None
        else:
            config = cleaned_data.get(
                "endpoint_eval_config",
                getattr(self.instance, "endpoint_eval_config", None),
            )
        try:
            validate_endpoint_evaluation_mode(
                is_endpoint,
                remote_evaluation=remote_eval,
                is_docker_based=is_docker,
                is_static_dataset_code_upload=is_static,
            )
            normalized = validate_endpoint_eval_config(
                config,
                is_endpoint_evaluation=is_endpoint,
            )
        except ValueError as exc:
            self.add_error(None, str(exc))
        else:
            if is_endpoint or has_config:
                cleaned_data["endpoint_eval_config"] = normalized
        if self.instance.pk is not None:
            locked = Challenge.objects.select_for_update().get(
                pk=self.instance.pk
            )
            if bool(is_endpoint) != bool(locked.is_endpoint_evaluation):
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
                    self.add_error(
                        None,
                        "Cannot change is_endpoint_evaluation while submissions "
                        "are queued or running.",
                    )
        if not self._needs_quota_check(cleaned_data):
            return cleaned_data
        challenge = copy.copy(self.instance)
        for field in WORKER_QUOTA_FIELDS + AWS_ACCOUNT_FIELDS:
            if field in cleaned_data:
                setattr(challenge, field, cleaned_data[field])
        try:
            errors = get_worker_quota_errors(challenge)
        except Exception:  # pylint: disable=broad-exception-caught
            # The check only guards the save: failing to run it must not
            # block one.
            logger.exception(
                "Could not check the AWS quotas of challenge %s.",
                self.instance.pk,
            )
            errors = []
        for error in errors:
            self.add_error(None, error)
        return cleaned_data

    def _needs_quota_check(self, cleaned_data):
        if settings.DEBUG or settings.TEST:
            return False
        if self.instance.pk is None:
            return False
        if not set(WORKER_QUOTA_FIELDS) & set(self.changed_data):
            return False
        if any(field in self.errors for field in WORKER_QUOTA_FIELDS):
            return False
        is_docker_based = cleaned_data.get(
            "is_docker_based", self.instance.is_docker_based
        )
        remote_evaluation = cleaned_data.get(
            "remote_evaluation", self.instance.remote_evaluation
        )
        return bool(is_docker_based) and not remote_evaluation


@admin.register(Challenge)
class ChallengeAdmin(ImportExportTimeStampedAdmin):
    form = ChallengeAdminForm
    readonly_fields = ("created_at",)
    raw_id_fields = (
        "creator",
        "participant_teams",
        "approved_participant_teams",
    )
    ordering = ["-id"]
    list_display = (
        "id",
        "title",
        "start_date",
        "end_date",
        "creator",
        "challenge_usage_type",
        "published",
        "approved_by_admin",
        "is_frozen",
        "is_submission_paused",
        "remote_evaluation",
        "created_at",
        "workers",
        "max_ecs_workers",
        "min_ecs_workers",
        "use_fargate_spot",
        "task_def_arn",
        "github_repository",
    )
    list_filter = (
        ChallengeFilter,
        "challenge_usage_type",
        "published",
        "is_frozen",
        "is_submission_paused",
        "is_registration_open",
        "enable_forum",
        "anonymous_leaderboard",
        "remote_evaluation",
        "use_fargate_spot",
        "start_date",
        "end_date",
    )
    search_fields = (
        "id",
        "title",
        "creator__team_name",
        "creator__created_by__email",
        "slug",
        "github_repository",
        "github_branch",
    )
    actions = [
        "start_selected_workers",
        "stop_selected_workers",
        "scale_selected_workers",
        "restart_selected_workers",
        "refresh_selected_worker_task_definitions",
        "delete_selected_workers",
        "freeze_selected_challenges",
        "unfreeze_selected_challenges",
        "pause_selected_challenge_submissions",
        "unpause_selected_challenge_submissions",
        "recreate_selected_eks_nodegroups",
    ]
    action_form = UpdateNumOfWorkersForm

    def start_selected_workers(self, request, queryset):
        response = start_workers(queryset)
        count, failures = response["count"], response["failures"]

        if count == queryset.count():
            message = "All selected challenge workers successfully started."
            messages.success(request, message)
        else:
            messages.success(
                request,
                "{} challenge workers were succesfully started.".format(count),
            )
            for fail in failures:
                challenge_pk, message = fail["challenge_pk"], fail["message"]
                display_message = "Challenge {}: {}".format(
                    challenge_pk, message
                )
                messages.error(request, display_message)

    start_selected_workers.short_description = (
        "Start all selected challenge workers."
    )

    def stop_selected_workers(self, request, queryset):
        response = stop_workers(queryset)
        count, failures = response["count"], response["failures"]

        if count == queryset.count():
            message = "All selected challenge workers successfully stopped."
            messages.success(request, message)
        else:
            messages.success(
                request,
                "{} challenge workers were succesfully stopped.".format(count),
            )
            for fail in failures:
                challenge_pk, message = fail["challenge_pk"], fail["message"]
                display_message = "Challenge {}: {}".format(
                    challenge_pk, message
                )
                messages.error(request, display_message)

    stop_selected_workers.short_description = (
        "Stop all selected challenge workers."
    )

    def scale_selected_workers(self, request, queryset):
        num_of_tasks = int(request.POST["num_of_tasks"])
        if num_of_tasks >= 0 and num_of_tasks % 1 == 0:
            response = scale_workers(queryset, num_of_tasks)
            count, failures = response["count"], response["failures"]
            if count == queryset.count():
                message = "All selected challenge workers successfully scaled."
                messages.success(request, message)
            else:
                messages.success(
                    request,
                    "{} challenge workers were succesfully scaled.".format(
                        count
                    ),
                )
                for fail in failures:
                    challenge_pk, message = (
                        fail["challenge_pk"],
                        fail["message"],
                    )
                    display_message = "Challenge {}: {}".format(
                        challenge_pk, message
                    )
                    messages.error(request, display_message)
        else:
            messages.warning(
                request, "Please enter a valid whole number to scale."
            )

    scale_selected_workers.short_description = (
        "Scale all selected challenge workers to a given number."
    )

    def restart_selected_workers(self, request, queryset):
        response = restart_workers(queryset)
        count, failures = response["count"], response["failures"]

        if count == queryset.count():
            message = "All selected challenge workers successfully restarted."
            messages.success(request, message)
        else:
            messages.success(
                request,
                "{} challenge workers were succesfully restarted.".format(
                    count
                ),
            )
            for fail in failures:
                challenge_pk, message = fail["challenge_pk"], fail["message"]
                display_message = "Challenge {}: {}".format(
                    challenge_pk, message
                )
                messages.error(request, display_message)

    restart_selected_workers.short_description = (
        "Restart all selected challenge workers."
    )

    def refresh_selected_worker_task_definitions(self, request, queryset):
        response = refresh_worker_task_definitions(queryset=queryset)
        count, failures = response["count"], response["failures"]
        selected_count = queryset.count()
        skipped_count = selected_count - count - len(failures)

        if count == selected_count and not failures:
            messages.success(
                request,
                "All selected challenge worker task definitions were refreshed.",
            )
        elif count:
            messages.success(
                request,
                "{} challenge worker task definitions were refreshed.".format(
                    count
                ),
            )
            if skipped_count > 0:
                messages.warning(
                    request,
                    "{} selected challenge(s) were skipped.".format(
                        skipped_count
                    ),
                )
            for fail in failures:
                challenge_pk, message = fail["challenge_pk"], fail["message"]
                display_message = "Challenge {}: {}".format(
                    challenge_pk, message
                )
                messages.error(request, display_message)
        else:
            if skipped_count > 0:
                messages.warning(
                    request,
                    "{} selected challenge(s) were skipped.".format(
                        skipped_count
                    ),
                )
            for fail in failures:
                challenge_pk, message = fail["challenge_pk"], fail["message"]
                display_message = "Challenge {}: {}".format(
                    challenge_pk, message
                )
                messages.error(request, display_message)

    refresh_selected_worker_task_definitions.short_description = (
        "Refresh worker task definitions for selected challenges."
    )

    def delete_selected_workers(self, request, queryset):
        response = delete_workers(queryset)
        count, failures = response["count"], response["failures"]

        if count == queryset.count():
            message = "All selected challenge workers successfully deleted."
            messages.success(request, message)
        else:
            messages.success(
                request,
                "{} challenge workers were succesfully deleted.".format(count),
            )
            for fail in failures:
                challenge_pk, message = fail["challenge_pk"], fail["message"]
                display_message = "Challenge {}: {}".format(
                    challenge_pk, message
                )
                messages.error(request, display_message)

    delete_selected_workers.short_description = (
        "Delete all selected challenge workers."
    )

    def freeze_selected_challenges(self, request, queryset):
        updated = queryset.update(is_frozen=True)
        messages.success(
            request,
            "{} challenge(s) successfully frozen.".format(updated),
        )

    freeze_selected_challenges.short_description = "Freeze selected challenges (prevent hosts from changing start/end dates)."

    def unfreeze_selected_challenges(self, request, queryset):
        updated = queryset.update(is_frozen=False)
        messages.success(
            request,
            "{} challenge(s) successfully unfrozen.".format(updated),
        )

    unfreeze_selected_challenges.short_description = (
        "Unfreeze selected challenges (allow hosts to change start/end dates)."
    )

    def pause_selected_challenge_submissions(self, request, queryset):
        updated = queryset.update(is_submission_paused=True)
        messages.success(
            request,
            "{} challenge(s) submissions paused.".format(updated),
        )

    pause_selected_challenge_submissions.short_description = (
        "Pause submissions for selected challenges."
    )

    def unpause_selected_challenge_submissions(self, request, queryset):
        updated = queryset.update(is_submission_paused=False)
        messages.success(
            request,
            "{} challenge(s) submissions unpaused.".format(updated),
        )

    unpause_selected_challenge_submissions.short_description = (
        "Unpause submissions for selected challenges."
    )

    def recreate_selected_eks_nodegroups(self, request, queryset):
        skipped = 0
        queued = 0
        for challenge in queryset:
            if not challenge.is_docker_based or challenge.remote_evaluation:
                skipped += 1
                continue
            recreate_eks_nodegroup.delay(challenge.pk)
            queued += 1

        if queued:
            messages.success(
                request,
                "Queued nodegroup recreation for {} challenge(s). Nodes "
                "running submissions will be terminated. Check the worker "
                "logs for the outcome.".format(queued),
            )
        if skipped:
            messages.warning(
                request,
                "{} challenge(s) skipped: not code-upload challenges.".format(
                    skipped
                ),
            )

    recreate_selected_eks_nodegroups.short_description = (
        "Recreate EKS nodegroup (applies instance type, AMI and disk size)."
    )


@admin.register(ChallengeConfiguration)
class ChallengeConfigurationAdmin(ImportExportTimeStampedAdmin):
    list_display = (
        "id",
        "user",
        "challenge",
        "created_at",
        "is_created",
        "zip_configuration",
    )
    list_filter = ("is_created", "created_at")
    search_fields = ("id", "challenge__title")


@admin.register(ChallengePhase)
class ChallengePhaseAdmin(ImportExportTimeStampedAdmin):
    list_display = (
        "id",
        "name",
        "get_challenge_name_and_id",
        "start_date",
        "end_date",
        "test_annotation",
        "submission_artifact_retention_policy",
        "is_public",
        "is_submission_public",
        "leaderboard_public",
    )
    list_filter = (
        "submission_artifact_retention_policy",
        "leaderboard_public",
        "start_date",
        "end_date",
    )
    search_fields = ("name", "challenge__title")

    def get_challenge_name_and_id(self, obj):
        """Return challenge name corresponding to phase"""
        return "%s - %s" % (obj.challenge.title, obj.challenge.id)

    get_challenge_name_and_id.short_description = "Challenge"
    get_challenge_name_and_id.admin_order_field = "challenge"


@admin.register(ChallengePhaseSplit)
class ChallengePhaseSplitAdmin(ImportExportTimeStampedAdmin):
    raw_id_fields = ["challenge_phase", "leaderboard", "dataset_split"]
    list_display = (
        "id",
        "get_challenge",
        "challenge_phase",
        "dataset_split",
        "leaderboard",
        "visibility",
        "leaderboard_decimal_precision",
        "is_leaderboard_order_descending",
        "show_execution_time",
        "show_scores_on_leaderboard",
    )
    list_filter = ("visibility",)
    search_fields = (
        "id",
        "challenge_phase__challenge__title",
        "challenge_phase__name",
        "dataset_split__name",
        "leaderboard__id",
        "dataset_split__codename",
    )

    def get_challenge(self, obj):
        """Returns challenge name corresponding to phase-split"""
        return obj.challenge_phase.challenge

    get_challenge.short_description = "Challenge"
    get_challenge.admin_order_field = "challenge_phase__challenge"


@admin.register(ChallengeTemplate)
class ChallengeTemplate(ImportExportTimeStampedAdmin):
    list_display = (
        "id",
        "title",
        "image",
        "dataset",
        "eval_metrics",
        "phases",
        "splits",
    )
    list_filter = ("title", "dataset", "phases", "splits", "eval_metrics")
    search_fields = (
        "id",
        "title",
        "dataset",
        "phases",
        "splits",
        "eval_metrics",
    )


@admin.register(DatasetSplit)
class DatasetSplitAdmin(ImportExportTimeStampedAdmin):
    list_display = ("name", "codename")
    list_filter = ("name", "codename")
    search_fields = ("id", "name", "codename")


@admin.register(Leaderboard)
class LeaderboardAdmin(ImportExportTimeStampedAdmin):
    list_display = ("id", "schema")
    search_fields = ("id", "schema")


@admin.register(LeaderboardData)
class LeaderboardDataAdmin(ImportExportTimeStampedAdmin):
    list_display = (
        "id",
        "get_challenge",
        "challenge_phase_split",
        "submission",
        "leaderboard",
        "is_disabled",
        "result",
    )
    list_filter = ("challenge_phase_split", "created_at", "modified_at")
    search_fields = (
        "id",
        "challenge_phase_split__challenge_phase__name",
        "submission__participant_team__team_name",
        "leaderboard__schema",
        "result",
    )

    def get_challenge(self, obj):
        """Returns challenge name corresponding to leaderboard data entry"""
        return obj.challenge_phase_split.challenge_phase.challenge

    get_challenge.short_description = "Challenge"
    get_challenge.admin_order_field = "challenge_phase__challenge"


@admin.register(StarChallenge)
class StarChallengeAdmin(ImportExportTimeStampedAdmin):
    list_display = ("user", "challenge", "is_starred")
    list_filter = ("is_starred",)
    search_fields = ("id", "user__username", "challenge__title")


@admin.register(UserInvitation)
class UserInvitationAdmin(ImportExportTimeStampedAdmin):
    list_display = (
        "email",
        "invitation_key",
        "status",
        "get_challenge_name_and_id",
        "get_username_and_id",
        "get_host_team_and_member_name",
    )
    list_filter = ("status", "challenge__title")
    search_fields = ("email",)

    def get_challenge_name_and_id(self, obj):
        """Return challenge name and id for a challenge"""
        return "%s - %s" % (obj.challenge.title, obj.challenge.id)

    get_challenge_name_and_id.short_description = "Challenge"
    get_challenge_name_and_id.admin_order_field = "challenge"

    def get_username_and_id(self, obj):
        """Return username and id of a user"""
        return "%s - %s" % (obj.user.username, obj.user.id)

    get_username_and_id.short_description = "User"
    get_username_and_id.admin_order_field = "username"

    def get_host_team_and_member_name(self, obj):
        """Returns the host team name and the member name"""
        return "%s - %s" % (
            obj.invited_by.team_name.team_name,
            obj.invited_by.user.username,
        )

    get_host_team_and_member_name.short_description = "Invited by"
    get_host_team_and_member_name.admin_order_field = "invited_by"


@admin.register(ChallengeEvaluationCluster)
class ChallengeEvaluationClusterAdmin(ImportExportTimeStampedAdmin):
    readonly_fields = ("created_at",)
    list_display = ("id", "name", "cluster_yaml", "kube_config")
    list_filter = ("name",)
    search_fields = ("id", "name")


@admin.register(PWCChallengeLeaderboard)
class PWCChallengeLeaderboardAdmin(ImportExportTimeStampedAdmin):
    raw_id_fields = ["phase_split"]
    readonly_fields = ("created_at",)
    list_display = (
        "id",
        "get_challenge_name_and_id",
        "phase_split",
        "get_challenge_phase_split_id",
        "area",
        "task",
        "dataset",
        "enable_sync",
    )
    list_filter = ("area", "enable_sync")
    search_fields = ("id", "area", "task", "dataset")

    def get_challenge_phase_split_id(self, obj):
        """Return challenge phase split id for a challenge phase and split"""
        return "%s" % (obj.phase_split.id)

    get_challenge_phase_split_id.short_description = "Challenge Phase Split ID"
    get_challenge_phase_split_id.admin_order_field = "phase_split"

    def get_challenge_name_and_id(self, obj):
        """Return challenge name and id for a challenge"""
        return "%s - %s" % (
            obj.phase_split.challenge_phase.challenge.title,
            obj.phase_split.challenge_phase.challenge.id,
        )

    get_challenge_name_and_id.short_description = "Challenge Name - ID"
    get_challenge_name_and_id.admin_order_field = "challenge_phase__challenge"


@admin.register(ChallengeSponsor)
class ChallengeSponsorAdmin(ImportExportTimeStampedAdmin):
    list_display = ("id", "name", "website")
    list_filter = ("name",)
    search_fields = ("id", "name")


@admin.register(ChallengePrize)
class ChallengePrizeAdmin(ImportExportTimeStampedAdmin):
    list_display = ("id", "amount", "rank")
    list_filter = ("rank",)
    search_fields = ("id", "rank")
