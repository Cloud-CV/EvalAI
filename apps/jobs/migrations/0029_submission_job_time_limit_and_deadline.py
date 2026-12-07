from datetime import timedelta

from django.conf import settings
from django.db import migrations, models
from django.db.models import DateTimeField, ExpressionWrapper
from django.db.models.functions import Coalesce


def record_deadlines_of_running_jobs(apps, schema_editor):
    """
    Record a time limit and deadline for code-upload Jobs already running.

    These Jobs were created before EvalAI recorded either, and the limit their
    worker used is not known. The challenge's limit now is the best estimate.
    Recording it means a host lowering the limit later cannot make these Jobs
    look stuck early, as judging them by the challenge's limit at every check
    would.
    """
    Challenge = apps.get_model("challenges", "Challenge")
    Submission = apps.get_model("jobs", "Submission")
    queue_wait = timedelta(
        seconds=getattr(
            settings, "CODE_UPLOAD_MAX_QUEUE_WAIT_SECONDS", 48 * 60 * 60
        )
    )
    since = Coalesce("started_at", "rerun_resumed_at", "submitted_at")
    challenges = Challenge.objects.filter(
        is_docker_based=True, remote_evaluation=False
    ).values_list("pk", "submission_time_limit")
    for challenge_pk, time_limit in challenges.iterator():
        if time_limit is None:
            continue
        submissions = Submission.objects.filter(
            challenge_phase__challenge=challenge_pk,
            job_deadline_at__isnull=True,
        )
        for status, wait in (("running", timedelta()), ("queued", queue_wait)):
            submissions.filter(status=status).update(
                job_time_limit=time_limit,
                job_deadline_at=ExpressionWrapper(
                    since + timedelta(seconds=time_limit) + wait,
                    output_field=DateTimeField(),
                ),
            )


class Migration(migrations.Migration):
    dependencies = [
        ("challenges", "0135_alter_challenge_min_ecs_workers_default"),
        ("jobs", "0028_submission_artifact_upload_paths"),
    ]

    operations = [
        migrations.AddField(
            model_name="submission",
            name="job_time_limit",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="submission",
            name="job_deadline_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(
            record_deadlines_of_running_jobs, migrations.RunPython.noop
        ),
    ]
