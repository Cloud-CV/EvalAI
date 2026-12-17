import logging

from base.admin import ImportExportTimeStampedAdmin
from challenges.aws_utils import (
    ensure_workers_for_submission,
    trigger_eks_node_autoscale,
)
from django.contrib import admin, messages

from .admin_filters import (
    ActiveChallengePhaseFilter,
    TopActiveChallengesFilter,
)
from .models import Submission
from .publication import submission_publication
from .sender import prepare_submission_dispatch, publish_submission_message
from .utils import handle_submission_rerun

logger = logging.getLogger(__name__)


@admin.register(Submission)
class SubmissionAdmin(ImportExportTimeStampedAdmin):
    actions = [
        "submit_job_to_worker",
        "make_submission_public",
        "make_submission_private",
        "change_submission_status_to_cancel",
    ]
    list_display = (
        "id",
        "participant_team",
        "get_challenge_name_and_id",
        "challenge_phase",
        "created_by",
        "status",
        "is_public",
        "submission_number",
        "submitted_at",
        "execution_time",
        "input_file",
        "submission_input_file",
        "stdout_file",
        "stderr_file",
        "environment_log_file",
        "submission_result_file",
        "submission_metadata_file",
        "job_name",
    )
    list_filter = (
        TopActiveChallengesFilter,
        ActiveChallengePhaseFilter,
        "status",
        "is_public",
    )
    search_fields = (
        "participant_team__team_name",
        "challenge_phase__name",
        "challenge_phase__challenge__title",
        "created_by__username",
        "status",
        # Exact match, so searching "1" does not also return 10, 11, 21, ...
        "=submission_number",
    )

    def get_challenge_name_and_id(self, obj):
        """Return challenge name corresponding to phase"""
        return "%s - %s" % (
            obj.challenge_phase.challenge.title,
            obj.challenge_phase.challenge.id,
        )

    get_challenge_name_and_id.short_description = "Challenge"
    get_challenge_name_and_id.admin_order_field = "challenge_phase__challenge"

    def submit_job_to_worker(self, request, queryset):
        challenges_checked = set()
        skipped = 0
        for submission in queryset:
            challenge = submission.challenge_phase.challenge
            with submission_publication():
                dispatch = prepare_submission_dispatch(challenge)
                if dispatch is None:
                    skipped += 1
                    continue
                if challenge.pk not in challenges_checked:
                    ensure_workers_for_submission(challenge)
                    challenges_checked.add(challenge.pk)
                message = handle_submission_rerun(
                    submission, Submission.CANCELLED
                )
                publish_submission_message(message, **dispatch)
            trigger_eks_node_autoscale(
                challenge.pk,
                trigger_source="submission_created",
                submission_pk=message.get("submission_pk"),
                submission_status=Submission.SUBMITTED,
            )

        if skipped:
            self.message_user(
                request,
                f"Skipped {skipped} submissions while workers are being updated.",
                level=messages.WARNING,
            )

    submit_job_to_worker.short_description = "Re-run selected submissions (will set the status to canceled for existing submissions)"

    def make_submission_public(self, request, queryset):
        for submission in queryset:
            submission.is_public = True
            submission.save()

    make_submission_public.short_description = "Make submission public"

    def make_submission_private(self, request, queryset):
        for submission in queryset:
            submission.is_public = False
            submission.save()

    make_submission_private.short_description = "Make submission private"

    def change_submission_status_to_cancel(self, request, queryset):
        for submission in queryset:
            submission.status = Submission.CANCELLED
            submission.save()

    change_submission_status_to_cancel.short_description = "Cancel selected submissions (will set the status to canceled for the submissions) "
