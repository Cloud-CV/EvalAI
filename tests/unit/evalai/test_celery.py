import os

from django.conf import settings
from django.test import SimpleTestCase

from evalai.celery import app

CELERY_START_SCRIPT = os.path.join(
    settings.BASE_DIR, "docker", "prod", "celery", "container-start.sh"
)


class CeleryBeatScheduleTest(SimpleTestCase):
    def scheduled_tasks(self):
        return {entry["task"] for entry in app.conf.beat_schedule.values()}

    def test_beat_runs_the_schedule_in_settings(self):
        self.assertTrue(settings.CELERY_BEAT_SCHEDULE)
        self.assertEqual(app.conf.beat_schedule, settings.CELERY_BEAT_SCHEDULE)

    def test_every_scheduled_task_is_registered(self):
        app.loader.import_default_modules()
        for task in self.scheduled_tasks():
            self.assertIn(task, app.tasks)

    def test_the_recovery_tasks_are_scheduled(self):
        self.assertLessEqual(
            {
                "jobs.tasks.fail_stale_code_upload_submissions",
                "jobs.tasks.queue_pending_scoring_messages",
            },
            self.scheduled_tasks(),
        )

    def test_tasks_awaiting_review_are_not_scheduled(self):
        self.assertFalse(
            {
                "accounts.tasks.deactivate_stale_bounced_accounts",
                "scout.tasks.send_daily_outreach",
            }
            & self.scheduled_tasks()
        )

    def test_the_production_worker_runs_beat(self):
        with open(CELERY_START_SCRIPT) as script:
            command = script.read().split("celery -A evalai worker", 1)[1]
        self.assertIn("--beat", command.split())
