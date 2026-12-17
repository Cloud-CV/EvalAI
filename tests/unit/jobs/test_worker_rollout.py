from io import StringIO
from unittest.mock import patch

from challenges.models import Challenge, PendingWorkerRollout
from django.core.management import CommandError, call_command
from django.urls import reverse
from jobs.models import Submission
from rest_framework import status

from tests.unit.jobs.test_views import SubmissionAPIFixtures


class WorkerRolloutTest(SubmissionAPIFixtures):
    revision = "a" * 40

    def setUp(self):
        super().setUp()
        Challenge.objects.filter(pk=self.challenge.pk).update(
            approved_by_admin=True
        )
        self.challenge.participant_teams.add(self.participant_team)
        revision = patch.dict("os.environ", EVALAI_GIT_REVISION=self.revision)
        revision.start()
        self.addCleanup(revision.stop)
        self.output = StringIO()

    def run_rollout(self, action, **options):
        call_command(
            "worker_rollout",
            action,
            commit_id=self.revision,
            stdout=self.output,
            **options,
        )

    @patch(
        "jobs.views.download_file_and_publish_submission_message.apply_async"
    )
    @patch("jobs.views.publish_submission_message")
    def test_prepare_stops_direct_and_url_submissions(self, publish, download):
        self.run_rollout("prepare")
        for payload in (
            {"input_file": self.input_file},
            {"file_url": "https://files.invalid/submission"},
        ):
            response = self.client.post(self.url, payload)
            self.assertEqual(
                response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
            )
            self.assertIn("Retry-After", response)
            self.assertNotIn(self.revision, str(response.data))
        download.assert_not_called()
        publish.assert_not_called()
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.is_submission_paused)
        self.assertFalse(self.challenge_phase.submissions.exists())

    @patch("jobs.views.ensure_workers_for_submission")
    @patch("jobs.views.publish_submission_message")
    def test_hold_covers_multipart_and_retries_without_changing_attempt(
        self, publish, ensure
    ):
        self.client.force_authenticate(user=self.user)
        self.run_rollout("prepare")
        Challenge.objects.filter(pk=self.challenge.pk).update(
            remote_evaluation=True, allow_resuming_submissions=True
        )
        submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.user1,
        )
        Submission.objects.filter(pk=submission.pk).update(
            status=Submission.FAILED
        )
        phase = {"challenge_phase_pk": self.challenge_phase.pk}
        job = {"submission_pk": submission.pk}
        for action, kwargs in (
            ("get_submission_file_presigned_url", phase),
            ("finish_submission_file_upload", {**phase, **job}),
            ("send_submission_message", {**phase, **job}),
            ("re_run_submission", job),
            ("resume_submission", job),
        ):
            with self.subTest(action=action):
                response = self.client.post(
                    reverse("jobs:" + action, kwargs=kwargs)
                )
                self.assertEqual(
                    response.status_code,
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    action,
                )
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.FAILED)
        self.assertEqual(self.challenge_phase.submissions.count(), 1)
        ensure.assert_not_called()
        publish.assert_not_called()

    def test_prepare_requires_running_image_and_valid_revision(self):
        with patch.dict("os.environ", EVALAI_GIT_REVISION="other"):
            with self.assertRaises(CommandError):
                self.run_rollout("prepare")
        self.revision = "latest"
        with patch.dict("os.environ", EVALAI_GIT_REVISION=self.revision):
            with self.assertRaises(CommandError):
                self.run_rollout("prepare")
        self.assertFalse(PendingWorkerRollout.objects.exists())

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_failed_verification_preserves_hold_and_never_echoes_provider_error(
        self, workers
    ):
        self.run_rollout("prepare")
        workers.return_value.ready.side_effect = RuntimeError(
            "untrusted diagnostic"
        )
        with self.assertRaises(CommandError) as failure:
            self.run_rollout("deploy")
        self.assertNotIn(
            "untrusted diagnostic",
            str(failure.exception) + self.output.getvalue(),
        )
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertEqual(
            self.client.post(self.url, {}).status_code,
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_failed_rollout_times_out_and_retry_preserves_host_pause(
        self, workers
    ):
        self.run_rollout("prepare")
        manager = workers.return_value
        manager.deploy.return_value.definition = "new"
        manager.ready.return_value = False
        with patch(
            "challenges.management.commands.worker_rollout.time.monotonic",
            side_effect=[0, 10000],
        ), self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        Challenge.objects.filter(pk=self.challenge.pk).update(
            is_submission_paused=True
        )
        manager.ready.return_value = True
        self.run_rollout("deploy")
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.task_def_arn, "new")
        self.assertTrue(self.challenge.is_submission_paused)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertEqual(
            self.client.post(self.url, {}).status_code,
            status.HTTP_406_NOT_ACCEPTABLE,
        )

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_superseded_worker_cannot_clear_replacement_hold(self, workers):
        self.run_rollout("prepare")
        first = PendingWorkerRollout.objects.get()

        def supersede(target):
            self.run_rollout("prepare")
            return True

        workers.return_value.ready.side_effect = supersede
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertNotEqual(PendingWorkerRollout.objects.get().pk, first.pk)

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_independent_hold_requires_confirmation_of_exact_deployment(
        self, workers
    ):
        for config in (
            {"remote_evaluation": True},
            {"uses_ec2_worker": True},
            {"worker_image_url": "custom.invalid/evaluator:stable"},
        ):
            with self.subTest(config=config):
                challenge = Challenge.objects.filter(pk=self.challenge.pk)
                challenge.update(
                    remote_evaluation=False,
                    uses_ec2_worker=False,
                    worker_image_url="",
                )
                challenge.update(**config)
                self.run_rollout("prepare")
                stale = PendingWorkerRollout.objects.get()
                with self.assertRaises(CommandError):
                    self.run_rollout("confirm", hold_id=stale.pk)
                self.run_rollout("deploy")
                self.run_rollout("prepare")
                self.run_rollout("deploy")
                with self.assertRaises(CommandError):
                    self.run_rollout("confirm", hold_id=stale.pk)
                current = PendingWorkerRollout.objects.get()
                self.run_rollout("confirm", hold_id=current.pk)
                self.assertFalse(PendingWorkerRollout.objects.exists())
        workers.assert_not_called()

    @patch.dict("os.environ", CELERY_QUEUE_NAME="test-queue")
    @patch("challenges.worker_rollout.get_boto3_client")
    def test_scale_to_zero_verifies_a_real_generated_task_definition(
        self, client
    ):
        from challenges.aws_utils import get_evalai_submission_worker_ecr_image

        image = get_evalai_submission_worker_ecr_image("3.9", "previous")
        Challenge.objects.filter(pk=self.challenge.pk).update(
            queue="testing.fifo",
            workers=0,
            task_def_arn="old",
            worker_image_url=image,
            worker_python_version="3.9",
        )
        ecs = client.return_value
        ecs.batch_get_image.return_value = {
            "images": [
                {
                    "imageId": {"imageDigest": "sha256:" + "a" * 64},
                    "imageManifest": "{}",
                }
            ]
        }
        ecs.register_task_definition.return_value = {
            "taskDefinition": {"taskDefinitionArn": "new"}
        }
        service = {
            "status": "ACTIVE",
            "desiredCount": 0,
            "runningCount": 0,
            "pendingCount": 0,
            "taskDefinition": "new",
            "deployments": [
                {
                    "status": "PRIMARY",
                    "rolloutState": "COMPLETED",
                    "taskDefinition": "new",
                }
            ],
        }
        ecs.describe_services.return_value = {"services": [service]}
        ecs.get_paginator.return_value.paginate.return_value = [
            {"taskArns": []}
        ]
        self.run_rollout("prepare")
        self.run_rollout("status")
        self.assertIn("pending deployment", self.output.getvalue())
        self.run_rollout("deploy")
        self.challenge.refresh_from_db()
        self.assertFalse(PendingWorkerRollout.objects.exists())
        self.assertEqual(self.challenge.task_def_arn, "new")
        self.assertTrue(
            self.challenge.worker_image_url.endswith(":" + self.revision)
        )
        (container,) = ecs.register_task_definition.call_args.kwargs[
            "containerDefinitions"
        ]
        self.assertEqual(container["name"], "worker_testing")
        self.assertTrue(container["image"].endswith("@sha256:" + "a" * 64))
        self.assertEqual(
            ecs.deregister_task_definition.call_args.kwargs["taskDefinition"],
            "old",
        )
        self.assertNotIn(self.revision, self.output.getvalue())

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_rollout_needs_preparation_and_unchanged_worker_configuration(
        self, workers
    ):
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        workers.assert_not_called()
        self.run_rollout("prepare")
        hold = PendingWorkerRollout.objects.get()
        with self.assertRaises(CommandError):
            self.run_rollout("confirm", hold_id=hold.pk)

        def change_worker(target):
            Challenge.objects.filter(pk=self.challenge.pk).update(
                queue="different"
            )
            return True

        workers.return_value.ready.side_effect = change_worker
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
