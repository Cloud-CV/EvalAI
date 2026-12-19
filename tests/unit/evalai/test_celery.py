import importlib
import json
import os
from unittest import mock

import boto3
from celery.app.defaults import DEFAULTS
from django.conf import settings
from django.test import SimpleTestCase
from kombu.asynchronous.aws.sqs.connection import AsyncSQSConnection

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
                "jobs.tasks.retry_pending_challenge_updates",
            },
            self.scheduled_tasks(),
        )

    def test_the_spot_launch_alert_is_scheduled(self):
        self.assertIn(
            "jobs.tasks.alert_on_failed_spot_launches", self.scheduled_tasks()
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


class CelerySettingsTest(SimpleTestCase):
    def test_every_celery_setting_has_a_name_celery_reads(self):
        # evalai/celery.py loads CELERY_<NAME> as Celery's <name> and ignores
        # any other name, as it once ignored CELERYD_PREFETCH_MULTIPLIER.
        names = [name for name in dir(settings) if name.startswith("CELERY")]
        self.assertTrue(names)
        for name in names:
            with self.subTest(setting=name):
                self.assertTrue(name.startswith("CELERY_"))
                self.assertIn(name[len("CELERY_") :].lower(), DEFAULTS)

    def test_celery_uses_the_settings(self):
        conf = app.conf
        self.assertEqual(conf.task_time_limit, settings.CELERY_TASK_TIME_LIMIT)
        self.assertEqual(
            conf.task_soft_time_limit, settings.CELERY_TASK_SOFT_TIME_LIMIT
        )
        self.assertIs(conf.task_acks_late, True)
        self.assertEqual(
            conf.task_reject_on_worker_lost,
            settings.CELERY_TASK_REJECT_ON_WORKER_LOST,
        )
        self.assertEqual(conf.worker_prefetch_multiplier, 1)
        self.assertEqual(
            conf.broker_transport_options,
            settings.CELERY_BROKER_TRANSPORT_OPTIONS,
        )


class CeleryVisibilityTimeoutTest(SimpleTestCase):
    """Tasks are acknowledged when they finish, so a task still running when
    SQS stops hiding its message is handed to another worker and runs twice.
    """

    def _load(self, *module_names):
        # As in tests/unit/settings/test_storage_domain.py: prod refuses to
        # import without a SECRET_KEY, and `from .common import *` does not
        # re-execute common, so common is rebuilt first.
        environment = {
            "SECRET_KEY": "a-unique-secret-key-used-only-by-tests",
            "AWS_STORAGE_BUCKET_NAME": "evalai",
        }
        with mock.patch.dict(os.environ, environment):
            common = importlib.reload(
                importlib.import_module("settings.common")
            )
            return [common] + [
                importlib.reload(importlib.import_module(name))
                for name in module_names
            ]

    def tearDown(self):
        self._load("settings.prod", "settings.staging")

    def test_messages_stay_hidden_longer_than_a_task_can_run(self):
        for module in self._load("settings.prod", "settings.staging"):
            with self.subTest(settings=module.__name__):
                self.assertGreater(
                    module.CELERY_BROKER_TRANSPORT_OPTIONS[
                        "visibility_timeout"
                    ],
                    module.CELERY_TASK_TIME_LIMIT,
                )


class KombuSqsProtocolTest(SimpleTestCase):
    """kombu sends SQS requests itself, and they must be in the protocol
    botocore's SQS model names, since that model parses the replies. kombu
    4.6 always sent the query protocol, so once botocore described SQS as
    JSON its workers received every message and ran none.
    """

    def test_kombu_asks_for_messages_in_botocores_protocol(self):
        client = boto3.client(
            "sqs",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        protocol = client.meta.service_model.protocol
        queue_url = "https://sqs.us-east-1.amazonaws.com/123456789012/celery"
        connection = AsyncSQSConnection(
            client, region="us-east-1", http_client=mock.Mock()
        )

        with mock.patch.object(connection, "_mexe") as send:
            connection.receive_message("celery", queue_url, number_messages=1)

        request = send.call_args[0][0]
        if protocol == "json":
            self.assertEqual(
                request.headers["X-Amz-Target"], "AmazonSQS.ReceiveMessage"
            )
            self.assertEqual(json.loads(request.body)["QueueUrl"], queue_url)
        else:
            self.assertEqual(protocol, "query")
            self.assertIn("Action=ReceiveMessage", request.body.decode())
