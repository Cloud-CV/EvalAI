from __future__ import unicode_literals

import logging
import uuid

from base.models import TimeStampedModel
from base.utils import SubmissionArtifactFileName
from challenges.models import ChallengePhase
from django.contrib.auth.models import User
from django.contrib.postgres.fields import ArrayField, JSONField
from django.db import models
from django.db.models import Max
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone
from jobs.constants import submission_status_to_exclude
from jobs.fields import SubmissionFileField
from participants.models import ParticipantTeam
from rest_framework.exceptions import PermissionDenied

logger = logging.getLogger(__name__)

# submission.pk is not available when saving input_file
# OutCome: `input_file` was saved for submission in folder named `submission_None`
# why is the hack not done for `stdout_file` and `stderr_file`
# Because they will be saved only after a submission instance is saved(pk
# will be available)


@receiver(pre_save, sender="jobs.Submission")
def skip_saving_file(sender, instance, **kwargs):
    if not instance.pk and not hasattr(instance, "_input_file"):
        setattr(instance, "_input_file", instance.input_file)
        instance.input_file = None


@receiver(post_save, sender="jobs.Submission")
def save_file(sender, instance, created, **kwargs):
    if created and hasattr(instance, "_input_file"):
        instance.input_file = getattr(instance, "_input_file")
        # A concurrent edit can commit while the file is being stored.
        instance.save(update_fields=["input_file"])


class Submission(TimeStampedModel):
    SUBMITTED = "submitted"
    RUNNING = "running"
    FAILED = "failed"
    CANCELLED = "cancelled"
    RESUMING = "resuming"
    QUEUED = "queued"
    FINISHED = "finished"
    SUBMITTING = "submitting"
    ARCHIVED = "archived"
    PARTIALLY_EVALUATED = "partially_evaluated"

    STATUS_OPTIONS = (
        (SUBMITTED, SUBMITTED),
        (RUNNING, RUNNING),
        (FAILED, FAILED),
        (CANCELLED, CANCELLED),
        (RESUMING, RESUMING),
        (QUEUED, QUEUED),
        (FINISHED, FINISHED),
        (SUBMITTING, SUBMITTING),
        (ARCHIVED, ARCHIVED),
        (PARTIALLY_EVALUATED, PARTIALLY_EVALUATED),
    )

    participant_team = models.ForeignKey(
        ParticipantTeam, related_name="submissions", on_delete=models.CASCADE
    )
    challenge_phase = models.ForeignKey(
        ChallengePhase, related_name="submissions", on_delete=models.CASCADE
    )
    created_by = models.ForeignKey(User, on_delete=models.CASCADE)
    status = models.CharField(
        max_length=30, choices=STATUS_OPTIONS, db_index=True
    )
    is_public = models.BooleanField(default=True, db_index=True)
    is_flagged = models.BooleanField(default=False, db_index=True)
    submission_number = models.PositiveIntegerField(default=0)
    download_count = models.IntegerField(default=0)
    output = models.TextField(blank=True, null=True)
    submitted_at = models.DateTimeField(auto_now_add=True, db_index=True)
    rerun_resumed_at = models.DateTimeField(
        null=True, blank=True, db_index=True
    )
    started_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # The time limit, in seconds, of the code-upload Job running this
    # submission (None if its worker did not report it), and when that Job
    # must have ended. Both are recorded when the worker reports the
    # submission queued or running. Hosts can change the challenge's time
    # limit at any time, but a Job keeps the deadlines it was created with.
    job_time_limit = models.PositiveIntegerField(null=True, blank=True)
    job_deadline_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    when_made_public = models.DateTimeField(null=True, blank=True)
    # Model to store submitted submission files by the user
    input_file = SubmissionFileField(upload_to=SubmissionArtifactFileName())
    submission_input_file = SubmissionFileField(
        upload_to=SubmissionArtifactFileName(),
        null=True,
        blank=True,
    )
    # Set with static predictions or a downloaded URL input and cleared
    # after dispatch (see jobs.scoring_outbox).
    scoring_publish_pending_since = models.DateTimeField(null=True, blank=True)
    # New multipart reservations stay SUBMITTING until explicit dispatch.
    multipart_completed_at = models.DateTimeField(null=True, blank=True)
    multipart_expires_at = models.DateTimeField(null=True, blank=True)
    multipart_upload_marker = models.UUIDField(null=True, editable=False)
    multipart_manifest = models.CharField(
        max_length=64, null=True, editable=False
    )
    # Model to store large submission file (> 400 MB's) URLs submitted by the
    # user
    input_file_url = models.URLField(max_length=1000, null=True, blank=True)
    endpoint_url = models.URLField(max_length=1000, null=True, blank=True)
    endpoint_model = models.CharField(max_length=255, blank=True, default="")
    stdout_file = SubmissionFileField(
        upload_to=SubmissionArtifactFileName(),
        null=True,
        blank=True,
    )
    stderr_file = SubmissionFileField(
        upload_to=SubmissionArtifactFileName(),
        null=True,
        blank=True,
    )
    environment_log_file = SubmissionFileField(
        upload_to=SubmissionArtifactFileName(),
        null=True,
        blank=True,
    )
    submission_result_file = SubmissionFileField(
        upload_to=SubmissionArtifactFileName(),
        null=True,
        blank=True,
    )
    submission_metadata_file = SubmissionFileField(
        upload_to=SubmissionArtifactFileName(),
        null=True,
        blank=True,
    )
    execution_time_limit = models.PositiveIntegerField(default=300)
    method_name = models.CharField(
        max_length=1000, default="", db_index=True, blank=True
    )
    method_description = models.TextField(blank=True, default="")
    publication_url = models.CharField(max_length=1000, default="", blank=True)
    project_url = models.CharField(max_length=1000, default="", blank=True)
    is_baseline = models.BooleanField(default=False, db_index=True)
    job_name = ArrayField(
        models.TextField(null=True, blank=True),
        default=list,
        blank=True,
        null=True,
    )
    ignore_submission = models.BooleanField(default=False)
    # Store the values of meta attributes for the submission here.
    submission_metadata = JSONField(blank=True, null=True)
    is_verified_by_host = models.BooleanField(default=False)

    def __str__(self):
        return "{}".format(self.id)

    class Meta:
        app_label = "jobs"
        db_table = "submission"
        indexes = [
            models.Index(
                fields=["challenge_phase", "participant_team", "status"],
                name="sub_phase_team_status_idx",
            ),
            models.Index(
                fields=["challenge_phase", "participant_team", "submitted_at"],
                name="sub_phase_team_date_idx",
            ),
        ]

    @property
    def evaluation_attempt(self):
        """A stable integer shared by the producer and worker for this run."""
        if not self.rerun_resumed_at:
            return 0
        return round(self.rerun_resumed_at.timestamp() * 1_000_000)

    @property
    def execution_time(self):
        """Returns the execution time of a submission"""
        # if self.self.completed_at and self.started_at:
        try:
            return (self.completed_at - self.started_at).total_seconds()
        except:  # noqa: E722
            return "None"
        # else:
        #     return None

    def save(self, *args, **kwargs):

        if not self.pk:
            sub_num = Submission.objects.filter(
                challenge_phase=self.challenge_phase,
                participant_team=self.participant_team,
            ).aggregate(Max("submission_number"))["submission_number__max"]
            if sub_num:
                self.submission_number = sub_num + 1
            else:
                self.submission_number = 1

            submissions = Submission.objects.filter(
                challenge_phase=self.challenge_phase,
                participant_team=self.participant_team,
            )

            num_submissions_to_ignore = submissions.filter(
                status__in=submission_status_to_exclude
            ).count()

            successful_count = (
                self.submission_number - num_submissions_to_ignore
            )

            if successful_count > self.challenge_phase.max_submissions:
                logger.info(
                    "Checking to see if the successful_count {0} is greater than maximum allowed {1}".format(
                        successful_count, self.challenge_phase.max_submissions
                    )
                )

                logger.info(
                    "The submission request is submitted by user {0} from participant_team {1} ".format(
                        self.created_by.pk, self.participant_team.pk
                    )
                )

                raise PermissionDenied(
                    {
                        "error": "The maximum number of submissions has been reached"
                    }
                )
            else:
                logger.info(
                    "Submission is below for user {0} form participant_team {1} for challenge_phase {2}".format(
                        self.created_by.pk,
                        self.participant_team.pk,
                        self.challenge_phase.pk,
                    )
                )

            total_submissions_done = Submission.objects.filter(
                challenge_phase__challenge=self.challenge_phase.challenge,
                participant_team=self.participant_team,
                challenge_phase=self.challenge_phase,
            )

            submissions_done_today_count = (
                total_submissions_done.filter(
                    submitted_at__gte=timezone.now().replace(
                        hour=0, minute=0, second=0, microsecond=0
                    )
                )
                .exclude(status__in=submission_status_to_exclude)
                .count()
            )

            submissions_done_in_month_count = (
                total_submissions_done.filter(
                    submitted_at__gte=timezone.now().replace(
                        day=1, hour=0, minute=0, second=0, microsecond=0
                    )
                )
                .exclude(status__in=submission_status_to_exclude)
                .count()
            )

            if (
                self.challenge_phase.max_submissions_per_month
                - submissions_done_in_month_count
                == 0
            ):
                logger.info(
                    "Permission Denied: The maximum number of submission for this month has been reached"
                )
                raise PermissionDenied(
                    {
                        "error": "The maximum number of submission for this month has been reached"
                    }
                )
            if (
                self.challenge_phase.max_submissions_per_day
                - submissions_done_today_count
                == 0
            ):
                logger.info(
                    "Permission Denied: The maximum number of submission for today has been reached"
                )
                raise PermissionDenied(
                    {
                        "error": "The maximum number of submission for today has been reached"
                    }
                )
            self.status = Submission.SUBMITTED

        submission_instance = super(Submission, self).save(*args, **kwargs)
        return submission_instance


class EvaluationLease(models.Model):
    """One renewable claim per local evaluation, independent of DB sessions."""

    submission = models.OneToOneField(
        Submission,
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    owner = models.UUIDField()
    expires_at = models.DateTimeField()
    dispatch_attempt = models.BigIntegerField(null=True)
    handed_off_for = models.DateTimeField(null=True)

    class Meta:
        app_label = "jobs"


class PendingChallengeUpdate(models.Model):
    """Reconcile the latest committed settings for a challenge."""

    challenge = models.ForeignKey(
        "challenges.Challenge", on_delete=models.CASCADE, related_name="+"
    )
    operation = models.CharField(max_length=32)
    request_id = models.UUIDField(default=uuid.uuid4, editable=False)
    previous_error_digest = models.CharField(
        max_length=64, default="", editable=False
    )
    retiring_task_definitions = ArrayField(
        models.TextField(), default=list, editable=False
    )
    scale_request = JSONField(default=dict, editable=False)
    requested_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = (("challenge", "operation"),)


TERMINAL_SUBMISSION_STATUSES = (
    Submission.FINISHED,
    Submission.FAILED,
    Submission.CANCELLED,
    Submission.ARCHIVED,
    Submission.PARTIALLY_EVALUATED,
)


class SubmissionEndpointCredential(TimeStampedModel):
    """Ephemeral encrypted API credential for an endpoint-eval submission."""

    submission = models.OneToOneField(
        Submission,
        related_name="endpoint_credential",
        on_delete=models.CASCADE,
    )
    ciphertext = models.BinaryField()
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        app_label = "jobs"
        db_table = "submission_endpoint_credential"


@receiver(post_save, sender="jobs.Submission")
def purge_endpoint_credential_on_terminal_status(sender, instance, **kwargs):
    if instance.pk and instance.status in TERMINAL_SUBMISSION_STATUSES:
        SubmissionEndpointCredential.objects.filter(
            submission_id=instance.pk
        ).delete()
