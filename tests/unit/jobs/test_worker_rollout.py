import json
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import Mock, call, patch
from uuid import uuid4

from challenges.models import Challenge, ChallengePhase, PendingWorkerRollout
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from hosts.models import ChallengeHostTeam
from jobs.models import Submission
from jobs.scoring_outbox import queue_for_scoring
from participants.models import ParticipantTeam
from rest_framework import status

from tests.unit.jobs.test_views import SubmissionAPIFixtures


class WorkerRolloutTest(SubmissionAPIFixtures):
    revision = "a" * 40

    def setUp(self):
        provider = patch(
            "botocore.httpsession.URLLib3Session.send",
            side_effect=AssertionError("Unexpected provider request"),
        )
        transport = provider.start()
        self.addCleanup(provider.stop)
        self.addCleanup(lambda: self.assertFalse(transport.called))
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
            {"status": "submitting", "input_file": self.input_file},
            {"file_url": "https://files.invalid/submission"},
        ):
            response = self.client.post(self.url, payload, format="multipart")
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
    @patch("jobs.views.trigger_eks_node_autoscale")
    @patch("jobs.sender.get_or_create_sqs_queue")
    @patch("base.utils.get_sqs_queue")
    def test_file_route_sends_only_to_its_verified_challenge(
        self, lookup, resolve, scale, ensure
    ):
        from jobs.sender import publish_submission_message

        Challenge.objects.filter(pk=self.challenge.pk).update(
            queue="route", use_host_sqs=True, remote_evaluation=True
        )
        queue = lookup.return_value
        queue.attributes = {"QueueArn": "verified-route"}
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        self.run_rollout(
            "confirm", hold_id=PendingWorkerRollout.objects.get().pk
        )
        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        resolve.assert_not_called()
        send = queue.send_message
        send.assert_called_once()
        body = json.loads(send.call_args.kwargs["MessageBody"])
        self.assertEqual(int(body["challenge_pk"]), self.challenge.pk)
        self.assertEqual(body["submission_pk"], response.data["id"])
        with self.assertRaisesRegex(ValueError, "Mismatched"):
            publish_submission_message(
                {**body, "challenge_pk": self.challenge.pk + 1},
                destination=(self.challenge, queue),
            )
        send.assert_called_once()

    @patch("jobs.views.is_url_valid", return_value=True)
    @patch(
        "jobs.views.download_file_and_publish_submission_message.apply_async"
    )
    @patch("jobs.views.publish_submission_message")
    def test_hold_after_validation_prevents_new_work(
        self, publish, download, validate
    ):
        for payload in (
            {"status": "submitting", "input_file": self.input_file},
            {"file_url": "https://files.invalid/submission"},
        ):
            with patch.object(
                PendingWorkerRollout, "blocks", side_effect=(False, True)
            ) as blocks:
                response = self.client.post(
                    self.url, payload, format="multipart"
                )
                self.assertEqual(
                    response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
                )
                self.assertEqual(blocks.call_count, 2)
        publish.assert_not_called()
        download.assert_not_called()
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

    @patch("jobs.views.trigger_eks_node_autoscale")
    @patch("jobs.sender.get_or_create_sqs_queue")
    @patch("base.utils.get_sqs_queue")
    def test_resume_uses_the_verified_queue_before_changing_the_attempt(
        self, lookup, resolve, scale
    ):
        from unittest.mock import Mock

        self.client.force_authenticate(user=self.user)
        Challenge.objects.filter(pk=self.challenge.pk).update(
            queue="route",
            use_host_sqs=True,
            remote_evaluation=True,
            allow_resuming_submissions=True,
            allow_participants_resubmissions=True,
        )
        queue = Mock()
        queue.attributes = {"QueueArn": "verified-route"}
        lookup.return_value = queue
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        self.run_rollout(
            "confirm", hold_id=PendingWorkerRollout.objects.get().pk
        )
        submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.user1,
        )
        row = Submission.objects.filter(pk=submission.pk)
        row.update(
            status=Submission.FAILED,
            rerun_resumed_at=timezone.now() - timedelta(minutes=1),
        )
        previous = row.get().evaluation_attempt
        url = reverse(
            "jobs:resume_submission", kwargs={"submission_pk": submission.pk}
        )
        lookup.side_effect = RuntimeError("Queue unavailable")
        self.assertEqual(self.client.post(url).status_code, 503)
        self.assertEqual(row.get().status, Submission.FAILED)
        self.assertEqual(row.get().evaluation_attempt, previous)
        queue.send_message.assert_not_called()
        lookup.side_effect = [
            queue,
            RuntimeError("Do not look up another route"),
        ]
        resolve.return_value.attributes = {}
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(row.get().status, Submission.RESUMING)
        queue.send_message.assert_called_once()
        attempt = row.get().evaluation_attempt
        self.assertGreater(attempt, previous)
        body = json.loads(queue.send_message.call_args.kwargs["MessageBody"])
        self.assertEqual(body["evaluation_attempt"], attempt)
        resolve.assert_not_called()

    def test_rollback_preflight_defaults_to_running_django_revision_only(self):
        call_command("worker_rollout", "check-rollback", stdout=self.output)
        for action in ("prepare", "deploy", "confirm"):
            with self.assertRaises(CommandError):
                call_command("worker_rollout", action, stdout=self.output)

    def test_rollback_requires_the_persisted_deployment_revision(self):
        from challenges.models import WorkerDeployment

        Challenge.objects.filter(pk=self.challenge.pk).update(is_disabled=True)
        WorkerDeployment.objects.create(commit_id="b" * 40, checking=False)
        with self.assertRaisesRegex(CommandError, "revision"):
            self.run_rollout("check-rollback")

    def test_rollback_can_acknowledge_only_exact_drained_disabled_holds(self):
        from challenges.models import PendingWorkerStart, WorkerRecovery

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        self.run_rollout("prepare")
        hold = PendingWorkerRollout.objects.get()
        rows.update(is_disabled=True)
        self.run_rollout("deploy")

        def check(pk):
            call_command(
                "worker_rollout",
                "check-rollback",
                "--disabled-hold-id",
                str(pk),
                stdout=self.output,
            )

        with self.assertRaisesRegex(CommandError, "hold"):
            self.run_rollout("check-rollback")
        with self.assertRaises(CommandError):
            check(hold.pk + 1)
        pending = PendingWorkerStart.objects.create(challenge=self.challenge)
        with self.assertRaisesRegex(CommandError, "starts"):
            check(hold.pk)
        pending.delete()
        recovery = WorkerRecovery.objects.create(
            challenge=self.challenge,
            recovery_id=uuid4(),
            source_task_def_arn="source",
            proposed_task_def_arn="target",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        with self.assertRaisesRegex(CommandError, "recovery"):
            check(hold.pk)
        recovery.delete()
        submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.user1,
            status=Submission.RUNNING,
        )
        with self.assertRaisesRegex(CommandError, "work"):
            check(hold.pk)
        Submission.objects.filter(pk=submission.pk).update(
            status=Submission.CANCELLED
        )
        check(hold.pk)
        self.assertTrue(rows.get().is_disabled)
        self.assertEqual(PendingWorkerRollout.objects.get().pk, hold.pk)
        with self.assertRaises(CommandError):
            self.run_rollout("check-rollback")
        rows.update(is_disabled=False)
        with self.assertRaises(CommandError):
            check(hold.pk)
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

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
        from challenges.aws_utils import get_image_settings_for_challenge

        settings = get_image_settings_for_challenge(self.challenge)
        self.assertEqual(settings["WORKER_IMAGE"], container["image"])
        # Clearing an optional tag keeps the same managed image on restart.
        self.challenge.worker_image_url = ""
        self.assertEqual(
            get_image_settings_for_challenge(self.challenge)["WORKER_IMAGE"],
            container["image"],
        )
        self.assertEqual(container["name"], "worker_testing")
        self.assertTrue(container["image"].endswith("@sha256:" + "a" * 64))
        self.assertEqual(
            ecs.deregister_task_definition.call_args.kwargs["taskDefinition"],
            "old",
        )
        self.assertNotIn(self.revision, self.output.getvalue())

        # A later restart registers the digest but keeps the host's tag
        # representation available to other image resolvers.
        from challenges.aws_utils import refresh_task_definition_for_challenge

        self.challenge = Challenge.objects.get(pk=self.challenge.pk)
        configured = self.challenge.worker_image_url
        ecs.register_task_definition.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200},
            "taskDefinition": {"taskDefinitionArn": "restarted"},
        }
        ecs.deregister_task_definition.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200}
        }
        refresh_task_definition_for_challenge(self.challenge, client=ecs)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.task_def_arn, "restarted")
        self.assertEqual(self.challenge.worker_image_url, configured)
        self.assertEqual(
            ecs.register_task_definition.call_args.kwargs[
                "containerDefinitions"
            ][0]["image"],
            container["image"],
        )

    @patch("challenges.aws_utils.get_boto3_client")
    def test_explicit_refresh_cannot_replace_a_verified_digest(self, client):
        from challenges.aws_utils import (
            get_evalai_submission_worker_ecr_image,
            get_image_settings_for_challenge,
            refresh_worker_task_definitions,
        )
        from challenges.models import VerifiedWorker, WorkerDeployment

        deployment = WorkerDeployment.objects.create(
            commit_id=self.revision, checking=False
        )
        image = get_evalai_submission_worker_ecr_image("3.9", self.revision)
        repo = image.rsplit(":", 1)[0]
        digest = repo + "@sha256:" + "d" * 64
        VerifiedWorker.objects.create(
            challenge=self.challenge,
            deployment=deployment,
            images={repo: digest},
        )
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(
            worker_python_version="3.9",
            worker_image_url=image,
            task_def_arn="active",
        )
        current = rows.get()
        self.assertEqual(
            get_image_settings_for_challenge(current, self.revision)[
                "WORKER_IMAGE"
            ],
            digest,
        )
        result = refresh_worker_task_definitions(
            queryset=rows, commit_id="d" * 40
        )
        self.assertIn("rollout", result["failures"][0]["message"])
        rows.update(worker_image_url=repo + ":different")
        result = refresh_worker_task_definitions(queryset=rows)
        self.assertIn("rollout", result["failures"][0]["message"])
        client.return_value.register_task_definition.assert_not_called()
        self.assertEqual(rows.get().worker_image_url, repo + ":different")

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

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_expiry_during_deployment_does_not_strand_accepted_work(
        self, workers
    ):
        self.run_rollout("prepare")
        Challenge.objects.filter(pk=self.challenge.pk).update(
            end_date=timezone.now()
        )
        workers.return_value.deploy.return_value.definition = "verified"
        workers.return_value.ready.return_value = True
        self.run_rollout("deploy")
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.task_def_arn, "verified")
        self.assertFalse(PendingWorkerRollout.objects.exists())

    def test_retry_replaces_expired_external_hold_and_requires_confirmation(
        self,
    ):
        self.run_rollout("prepare")
        stale = PendingWorkerRollout.objects.get()
        Challenge.objects.filter(pk=self.challenge.pk).update(
            end_date=timezone.now(), remote_evaluation=True
        )
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        replacement = PendingWorkerRollout.objects.get()
        self.assertNotEqual(stale.pk, replacement.pk)
        with self.assertRaises(CommandError):
            self.run_rollout("confirm", hold_id=stale.pk)
        self.run_rollout("confirm", hold_id=replacement.pk)
        self.assertFalse(PendingWorkerRollout.objects.exists())

    def another_challenge(self):
        return Challenge.objects.create(
            title="Another challenge",
            creator=self.challenge_host_team,
            start_date=self.challenge.start_date,
            end_date=self.challenge.end_date,
            workers=1,
        )

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_worker_drift_does_not_block_other_verified_challenges(
        self, workers
    ):
        other = self.another_challenge()
        self.run_rollout("prepare")
        manager = workers.return_value
        manager.deploy.return_value.definition = "verified"

        def drift(target):
            Challenge.objects.filter(pk=self.challenge.pk).update(
                task_def_arn="restarted"
            )
            return True

        manager.ready.side_effect = drift
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertEqual(
            PendingWorkerRollout.objects.get().challenge_id, self.challenge.pk
        )
        other.refresh_from_db()
        self.assertEqual(other.task_def_arn, "verified")
        # A retry should leave already verified services alone.
        manager.reset_mock()
        manager.ready.side_effect = None
        manager.ready.return_value = True
        self.run_rollout("deploy")
        manager.deploy.assert_called_once_with(self.challenge)
        self.assertFalse(PendingWorkerRollout.objects.exists())

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_one_provider_failure_does_not_block_other_services(self, workers):
        other = self.another_challenge()
        self.run_rollout("prepare")
        manager = workers.return_value
        manager.deploy.side_effect = [
            RuntimeError("private provider error"),
            manager.deploy.return_value,
        ]
        manager.deploy.return_value.definition = "verified"
        manager.ready.return_value = True
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertNotIn("private provider error", self.output.getvalue())
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertFalse(PendingWorkerRollout.blocks(other.pk))

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_disabling_a_challenge_does_not_restart_it_or_block_peers(
        self, workers
    ):
        other = self.another_challenge()
        self.run_rollout("prepare")
        Challenge.objects.filter(pk=self.challenge.pk).update(is_disabled=True)
        manager = workers.return_value
        manager.deploy.return_value.definition = "verified"
        manager.ready.return_value = True
        self.run_rollout("deploy")
        manager.deploy.assert_called_once_with(other)
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertFalse(PendingWorkerRollout.blocks(other.pk))
        Challenge.objects.filter(pk=self.challenge.pk).update(
            is_disabled=False
        )
        self.run_rollout("deploy")
        self.assertFalse(PendingWorkerRollout.objects.exists())

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_rollback_guard_requires_both_holds_and_pending_scoring_to_clear(
        self,
        workers,
    ):
        self.run_rollout("prepare")
        with self.assertRaisesRegex(CommandError, "hold"):
            self.run_rollout("check-rollback")
        workers.return_value.deploy.return_value.definition = "verified"
        workers.return_value.ready.return_value = True
        self.run_rollout("deploy")
        submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.user1,
            scoring_publish_pending_since=timezone.now(),
        )
        with self.assertRaisesRegex(CommandError, "scoring"):
            self.run_rollout("check-rollback")
        Submission.objects.filter(pk=submission.pk).update(
            scoring_publish_pending_since=None
        )
        self.run_rollout("check-rollback")

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_activation_after_preparation_cannot_skip_verification(
        self, workers
    ):
        other = self.another_challenge()
        rows = Challenge.objects.filter(pk=other.pk)
        rows.update(end_date=timezone.now() - timedelta(days=1))
        self.run_rollout("prepare")
        self.assertFalse(
            PendingWorkerRollout.objects.filter(challenge=other).exists()
        )
        rows.update(end_date=timezone.now() + timedelta(days=1))
        self.assertTrue(PendingWorkerRollout.blocks(other.pk))
        manager = workers.return_value
        manager.deploy.return_value.definition = "verified"
        manager.ready.return_value = True
        self.run_rollout("deploy")
        self.assertEqual(manager.deploy.call_count, 2)
        self.assertFalse(PendingWorkerRollout.blocks(other.pk))
        other.refresh_from_db()
        self.assertEqual(other.task_def_arn, "verified")

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_activation_during_poll_requires_retry_only_for_new_service(
        self, workers
    ):
        other = self.another_challenge()
        rows = Challenge.objects.filter(pk=other.pk)
        rows.update(is_disabled=True)
        self.run_rollout("prepare")
        manager = workers.return_value
        manager.deploy.return_value.definition = "verified"

        def activate(target):
            rows.update(is_disabled=False)
            return True

        manager.ready.side_effect = activate
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertEqual(
            PendingWorkerRollout.objects.get().challenge_id, other.pk
        )
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        manager.reset_mock()
        self.run_rollout("deploy")
        manager.deploy.assert_called_once_with(other)
        self.assertFalse(PendingWorkerRollout.objects.exists())

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_scoring_hold_created_while_polling_requires_a_retry(
        self, workers
    ):
        from challenges.models import WorkerDeployment

        other = self.another_challenge()
        Challenge.objects.filter(pk=other.pk).update(is_disabled=True)
        self.run_rollout("prepare")
        manager = workers.return_value
        manager.deploy.return_value.definition = "verified"

        def publish(target):
            Challenge.objects.filter(pk=other.pk).update(is_disabled=False)
            self.assertTrue(
                PendingWorkerRollout.blocks(other.pk, accepted=True)
            )
            return True

        manager.ready.side_effect = publish
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertTrue(WorkerDeployment.latest().checking)
        self.assertEqual(
            PendingWorkerRollout.objects.get().challenge_id, other.pk
        )
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        manager.reset_mock()
        manager.ready.side_effect = None
        manager.ready.return_value = True
        self.run_rollout("deploy")
        manager.deploy.assert_called_once_with(other)
        self.assertFalse(WorkerDeployment.latest().checking)
        self.assertFalse(PendingWorkerRollout.objects.exists())

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_storage_change_after_registration_preserves_hold(self, workers):
        self.run_rollout("prepare")

        def resize(target):
            Challenge.objects.filter(pk=self.challenge.pk).update(
                ephemeral_storage=30
            )
            return True

        workers.return_value.deploy.return_value.definition = "wrong-size"
        workers.return_value.ready.side_effect = resize
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_late_activation_needs_a_receipt_after_closing_query(
        self, workers
    ):
        from challenges.models import WorkerDeployment

        other = self.another_challenge()
        rows = Challenge.objects.filter(pk=other.pk)
        rows.update(is_disabled=True)
        self.run_rollout("prepare")
        manager = workers.return_value
        manager.deploy.return_value.definition = "verified"
        manager.ready.return_value = True
        save = WorkerDeployment.save

        def activate(deployment, **kwargs):
            if not deployment.checking:
                rows.update(is_disabled=False)
            return save(deployment, **kwargs)

        with patch.object(WorkerDeployment, "save", activate):
            self.run_rollout("deploy")
        self.assertTrue(PendingWorkerRollout.blocks(other.pk))
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        self.run_rollout("status")
        self.assertIn(f"Challenge {other.pk}", self.output.getvalue())
        with self.assertRaises(CommandError):
            self.run_rollout("check-rollback")
        manager.reset_mock()
        self.run_rollout("deploy")
        manager.deploy.assert_called_once_with(other)
        self.assertFalse(PendingWorkerRollout.blocks(other.pk))

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_automatic_activation_verifies_only_newly_eligible_workers(
        self, workers
    ):
        from django.conf import settings
        from jobs.tasks import verify_new_worker_activations

        self.assertIn(
            verify_new_worker_activations.name,
            {task["task"] for task in settings.CELERY_BEAT_SCHEDULE.values()},
        )
        # An unprepared or still deploying application cannot start updates.
        verify_new_worker_activations()
        self.run_rollout("prepare")
        verify_new_worker_activations()
        workers.assert_not_called()
        manager = workers.return_value
        manager.deploy.return_value.definition = "first"
        manager.ready.return_value = True
        self.run_rollout("deploy")
        manager.reset_mock()
        Challenge.objects.filter(pk=self.challenge.pk).update(
            worker_python_version="3.8"
        )
        other = self.another_challenge()
        with patch.dict("os.environ", EVALAI_GIT_REVISION="c" * 40):
            verify_new_worker_activations()
        manager.deploy.assert_not_called()
        self.assertTrue(PendingWorkerRollout.blocks(other.pk))
        manager.deploy.return_value.definition = "new"
        verify_new_worker_activations()
        verify_new_worker_activations()
        manager.deploy.assert_called_once_with(other)
        self.assertFalse(PendingWorkerRollout.blocks(other.pk))
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("jobs.scoring_outbox.publish_submission_message")
    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_early_scoring_retry_allows_automatic_verification(
        self, workers, publish
    ):
        from jobs.tasks import verify_new_worker_activations

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(is_disabled=True)
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        rows.update(is_disabled=False)
        pending = timezone.now()
        submission = Submission.objects.create(
            challenge_phase=self.challenge_phase,
            participant_team=self.participant_team,
            created_by=self.user1,
            scoring_publish_pending_since=pending,
        )
        self.assertFalse(queue_for_scoring(submission, pending))
        publish.assert_not_called()
        workers.return_value.deploy.return_value.definition = "verified"
        workers.return_value.ready.return_value = True
        verify_new_worker_activations()
        self.assertTrue(queue_for_scoring(submission, pending))
        publish.assert_called_once()
        submission.refresh_from_db()
        self.assertIsNone(submission.scoring_publish_pending_since)

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_unattempted_activation_survives_an_interrupted_batch(
        self, workers
    ):
        from challenges.management.commands.worker_rollout import Command
        from challenges.models import WorkerDeployment

        WorkerDeployment.objects.create(
            commit_id=self.revision, checking=False
        )
        self.assertTrue(
            PendingWorkerRollout.blocks(self.challenge.pk, accepted=True)
        )
        Command().prepare_activations(self.revision)
        self.assertTrue(PendingWorkerRollout.objects.get().activation_pending)
        workers.return_value.deploy.return_value.definition = "verified"
        workers.return_value.ready.return_value = True
        self.run_rollout("activate")
        workers.assert_called_once_with(self.revision)
        workers.return_value.deploy.assert_called_once_with(self.challenge)
        self.assertFalse(PendingWorkerRollout.objects.exists())

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_automatic_outbox_verification_does_not_retry_a_failure(
        self, workers
    ):
        from challenges.models import WorkerDeployment

        WorkerDeployment.objects.create(
            commit_id=self.revision, checking=False
        )
        self.assertTrue(
            PendingWorkerRollout.blocks(self.challenge.pk, accepted=True)
        )
        self.assertTrue(PendingWorkerRollout.objects.get().activation_pending)
        workers.return_value.deploy.side_effect = RuntimeError
        with self.assertRaises(CommandError):
            self.run_rollout("activate")
        self.run_rollout("activate")
        workers.return_value.deploy.assert_called_once()
        self.assertFalse(PendingWorkerRollout.objects.get().activation_pending)
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_background_verification_never_releases_a_failed_or_independent_hold(
        self, workers
    ):
        from jobs.tasks import verify_new_worker_activations

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(is_disabled=True)
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        rows.update(is_disabled=False)
        other = self.another_challenge()
        Challenge.objects.filter(pk=other.pk).update(remote_evaluation=True)
        manager = workers.return_value
        manager.deploy.side_effect = RuntimeError("unavailable")
        verify_new_worker_activations()
        hold = PendingWorkerRollout.objects.get(challenge=other)
        self.assertTrue(hold.confirmation_fingerprint)
        verify_new_worker_activations()
        manager.deploy.assert_called_once_with(self.challenge)
        self.assertTrue(PendingWorkerRollout.blocks(other.pk))
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("challenges.aws_utils.schedule_challenge_cleanup")
    @patch("challenges.aws_utils.setup_auto_scaling_for_service")
    @patch("challenges.aws_utils.get_boto3_client")
    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_code_upload_start_survives_verification_and_service_failure(
        self, workers, client, scaling, schedule
    ):
        from challenges import aws_utils as aws
        from jobs.tasks import verify_new_worker_activations

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(is_disabled=True)
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        rows.update(
            is_disabled=False,
            is_docker_based=True,
            workers=None,
            queue="example",
        )
        create = client.return_value.create_service
        create.side_effect = [
            {"ResponseMetadata": {"HTTPStatusCode": 503}},
            {"ResponseMetadata": {"HTTPStatusCode": 200}},
        ]
        with patch.object(
            aws, "create_nodegroup_for_challenge"
        ) as provision, patch.object(
            aws, "construct_and_send_eks_cluster_creation_mail"
        ) as notify, patch.object(
            aws, "start_on_demand_fallback_sync", return_value=None
        ), patch(
            "challenges.utils.get_aws_credentials_for_challenge",
            return_value={},
        ), patch.object(
            aws, "get_worker_instance_types", return_value=["type"]
        ):
            payload = aws.serializers.serialize("json", [rows.get()])
            aws.create_eks_nodegroup(payload, "example")
            create.assert_not_called()
            manager = workers.return_value
            manager.deploy.return_value.definition = "verified"
            manager.deploy.return_value.dormant = True
            manager.ready.return_value = True
            verify_new_worker_activations()
            self.assertEqual(create.call_count, 1)
            self.assertEqual(
                create.call_args.kwargs["taskDefinition"], "verified"
            )
            self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
            with self.assertRaises(CommandError):
                self.run_rollout("check-rollback")
            self.run_rollout("status")
            self.assertIn("waiting for service start", self.output.getvalue())
            with patch.dict("os.environ", EVALAI_GIT_REVISION="c" * 40):
                verify_new_worker_activations()
            self.assertEqual(create.call_count, 1)
            verify_new_worker_activations()
            verify_new_worker_activations()
        self.assertEqual(create.call_count, 2)
        self.assertEqual(create.call_args_list[0], create.call_args_list[1])
        provision.assert_called_once()
        notify.assert_called_once()
        scaling.assert_called_once()
        schedule.assert_called_once()
        manager.deploy.assert_called_once()
        self.assertEqual(rows.get().workers, 1)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("challenges.aws_utils.schedule_challenge_cleanup")
    @patch("challenges.aws_utils.setup_auto_scaling_for_service")
    @patch("challenges.aws_utils.get_boto3_client")
    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_verified_start_retries_while_another_deployment_is_failing(
        self, workers, client, scaling, schedule
    ):
        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart, WorkerDeployment
        from challenges.worker_rollout import RolloutError, Target
        from jobs.tasks import verify_new_worker_activations

        other = self.another_challenge()
        for challenge in (self.challenge, other):
            Challenge.objects.filter(pk=challenge.pk).update(
                approved_by_admin=True,
                is_docker_based=True,
                workers=None,
                queue=f"example-{challenge.pk}",
            )
        self.run_rollout("prepare")
        request_code_upload_start(self.challenge.pk)
        request_code_upload_start(other.pk)
        client.assert_not_called()
        manager = workers.return_value
        manager.deploy.side_effect = [
            Target("service", "family", "verified", {}, True, b"inputs"),
            RolloutError(),
        ]
        manager.ready.return_value = True
        create = client.return_value.create_service
        create.side_effect = [
            {"ResponseMetadata": {"HTTPStatusCode": 503}},
            {"ResponseMetadata": {"HTTPStatusCode": 200}},
        ]
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertTrue(WorkerDeployment.latest().checking)
        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs["taskDefinition"], "verified")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        verify_new_worker_activations()
        self.assertEqual(create.call_count, 2)
        self.assertEqual(create.call_args_list[0], create.call_args_list[1])
        self.assertEqual(manager.deploy.call_count, 2)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertTrue(PendingWorkerRollout.blocks(other.pk))
        self.assertEqual(
            PendingWorkerStart.objects.get().challenge_id, other.pk
        )
        self.assertTrue(WorkerDeployment.latest().checking)
        scaling.assert_called_once()
        schedule.assert_called_once()

    @patch("challenges.aws_utils.get_boto3_client")
    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_preparation_releases_only_current_code_upload_starts(
        self, workers, client
    ):
        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart
        from jobs.tasks import verify_new_worker_activations

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(is_docker_based=True, workers=0, queue="example")
        self.run_rollout("prepare")
        request_code_upload_start(self.challenge.pk)
        request_code_upload_start(self.challenge.pk)
        self.assertEqual(PendingWorkerStart.objects.count(), 1)
        client.assert_not_called()
        manager = workers.return_value
        manager.deploy.return_value.definition = "verified"
        manager.deploy.return_value.dormant = True
        manager.ready.return_value = True
        create = client.return_value.create_service
        create.return_value = {"ResponseMetadata": {"HTTPStatusCode": 503}}
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        create.assert_called_once()
        self.assertIsNone(rows.get().workers)
        rows.update(is_disabled=True)
        verify_new_worker_activations()
        self.assertTrue(PendingWorkerStart.objects.exists())
        rows.update(is_disabled=False, queue="changed")
        verify_new_worker_activations()
        self.assertTrue(PendingWorkerStart.objects.exists())
        rows.update(
            queue="example", end_date=timezone.now() - timedelta(minutes=1)
        )
        verify_new_worker_activations()
        self.assertTrue(PendingWorkerStart.objects.exists())
        create.assert_called_once()
        rows.update(end_date=timezone.now() + timedelta(hours=1))
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        create.return_value = {"ResponseMetadata": {"HTTPStatusCode": 200}}
        with patch(
            "challenges.aws_utils.setup_auto_scaling_for_service"
        ), patch("challenges.aws_utils.schedule_challenge_cleanup"):
            verify_new_worker_activations()
        self.assertEqual(create.call_count, 2)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))

    def verified_docker(self, *, definition="verified"):
        from challenges.models import (
            VerifiedWorker,
            WorkerDeployment,
            worker_fingerprint,
        )

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(
            is_docker_based=True,
            workers=None,
            task_def_arn=definition,
            queue="example",
            evaluation_script="",
        )
        deployment = WorkerDeployment.objects.create(
            commit_id=self.revision, checking=False
        )
        VerifiedWorker.objects.create(
            challenge=self.challenge,
            deployment=deployment,
            fingerprint=worker_fingerprint(self.challenge.pk),
        )
        return rows

    @patch("challenges.worker_rollout.get_boto3_client")
    def test_cancel_start_keeps_a_suspended_challenge_closed(self, provider):
        from challenges.models import PendingWorkerStart

        rows = self.verified_docker()
        rows.update(is_disabled=True)
        pending = PendingWorkerStart.objects.create(
            challenge=self.challenge,
            service_name="example_service",
            create_fingerprint=uuid4().hex,
        )
        ecs = provider.return_value
        ecs.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        pages = ecs.get_paginator.return_value.paginate
        pages.return_value = [{"taskArns": []}]
        self.run_rollout("status")
        self.assertIn(str(pending.request_id), self.output.getvalue())
        with self.assertRaisesRegex(CommandError, "starts"):
            self.run_rollout("check-rollback")
        with self.assertRaisesRegex(CommandError, "recent"):
            self.run_rollout(
                "cancel-start",
                challenge_id=self.challenge.pk,
                request_id=str(pending.request_id),
            )
        ecs.describe_services.assert_not_called()
        PendingWorkerStart.objects.update(
            last_attempt=timezone.now() - timedelta(minutes=10)
        )
        self.run_rollout(
            "cancel-start",
            challenge_id=self.challenge.pk,
            request_id=str(pending.request_id),
        )
        self.assertTrue(rows.get().is_disabled)
        self.assertIsNone(rows.get().workers)
        self.assertEqual(rows.get().task_def_arn, "verified")
        self.assertFalse(PendingWorkerStart.objects.exists())
        self.assertEqual(
            ecs.describe_services.call_args.kwargs["services"],
            ["example_service"],
        )
        self.assertEqual(pages.call_args.kwargs["family"], "example")
        ecs.create_service.assert_not_called()
        ecs.delete_service.assert_not_called()
        self.run_rollout("check-rollback")

    @patch("challenges.worker_rollout.get_boto3_client")
    def test_cancellation_rejects_stale_or_unconfirmed_starts(self, provider):
        from challenges.aws_utils import COMMON_SETTINGS_DICT
        from challenges.models import PendingWorkerStart, WorkerRecovery

        rows = self.verified_docker()
        pending = PendingWorkerStart.objects.create(challenge=self.challenge)

        def cancel(request=pending.request_id):
            self.run_rollout(
                "cancel-start",
                challenge_id=rows.get().pk,
                request_id=str(request),
            )

        with self.assertRaises(CommandError):
            cancel()
        expired = timezone.now() - timedelta(days=1)
        rows.update(end_date=expired)
        with self.assertRaises(CommandError):
            cancel(uuid4())
        recovery = WorkerRecovery.objects.create(
            challenge=self.challenge,
            recovery_id=uuid4(),
            source_task_def_arn="verified",
            expires_at=timezone.now() + timedelta(minutes=1),
        )
        with self.assertRaises(CommandError):
            cancel()
        provider.assert_not_called()
        recovery.delete()
        ecs = provider.return_value
        ecs.describe_services.side_effect = [
            RuntimeError("private provider response"),
            {"services": []},
            {"services": [{"status": "ACTIVE"}]},
            {"failures": [{"reason": "MISSING"}]},
            {"failures": [{"reason": "MISSING"}]},
            {"failures": [{"reason": "MISSING"}]},
        ]
        ecs.get_paginator.return_value.paginate.side_effect = [
            [],
            [{"taskArns": ["running"]}],
            [{"taskArns": []}],
        ]
        for _ in range(5):
            with self.assertRaises(CommandError) as error:
                cancel()
            self.assertNotIn("private provider response", str(error.exception))
            self.assertEqual(
                PendingWorkerStart.objects.get().request_id, pending.request_id
            )
        cancel()
        cluster = COMMON_SETTINGS_DICT["CLUSTER"]
        self.assertEqual(
            ecs.describe_services.call_args_list,
            [call(cluster=cluster, services=["example_service"])] * 6,
        )
        self.assertEqual(
            ecs.get_paginator.call_args_list, [call("list_tasks")] * 3
        )
        self.assertEqual(
            ecs.get_paginator.return_value.paginate.call_args_list,
            [call(cluster=cluster, family="example", desiredStatus="RUNNING")]
            * 3,
        )
        self.assertEqual(rows.get().end_date, expired)
        self.assertFalse(PendingWorkerStart.objects.exists())
        self.run_rollout("check-rollback")

    @patch("challenges.aws_utils.update_challenge_cleanup_schedule")
    @patch("challenges.aws_utils.schedule_challenge_cleanup")
    @patch("challenges.aws_utils.setup_auto_scaling_for_service")
    @patch("challenges.aws_utils.get_boto3_client")
    def test_start_retries_partial_service_setup_without_recreating(
        self, client, scale, schedule, update
    ):
        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart

        rows = self.verified_docker()
        client.return_value.create_service.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200}
        }
        scale.side_effect = [False, True, True]
        update.side_effect = [False, True]
        actions = Mock()
        actions.attach_mock(scale, "scale")
        actions.attach_mock(update, "update")
        request_code_upload_start(self.challenge.pk)
        self.assertEqual(rows.get().workers, 1)
        self.assertTrue(PendingWorkerStart.objects.exists())
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertEqual(scale.call_count, 1)
        schedule.assert_not_called()
        update.assert_not_called()
        self.run_rollout("activate")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertEqual(scale.call_count, 2)
        update.assert_called_once()
        self.run_rollout("activate")
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertEqual(scale.call_count, 3)
        self.assertEqual(update.call_count, 2)
        self.assertEqual(
            actions.mock_calls,
            [
                call.scale(self.challenge),
                call.scale(self.challenge),
                call.update(self.challenge),
                call.scale(self.challenge),
                call.update(self.challenge),
            ],
        )
        schedule.assert_not_called()
        client.return_value.create_service.assert_called_once()

    @patch("challenges.aws_utils.schedule_challenge_cleanup")
    @patch("challenges.aws_utils.setup_auto_scaling_for_service")
    @patch("challenges.aws_utils.get_boto3_client")
    def test_start_retries_after_client_failure_and_both_reconciliation_errors(
        self, client, scaling, schedule
    ):
        from unittest.mock import Mock

        from challenges.aws_utils import request_code_upload_start
        from challenges.management.commands.worker_rollout import Command
        from challenges.models import PendingWorkerStart

        rows = self.verified_docker()
        ecs = Mock()
        client.side_effect = [None, ecs, ecs]
        request_code_upload_start(self.challenge.pk)
        self.assertTrue(PendingWorkerStart.objects.exists())
        ecs.create_service.side_effect = [
            {"ResponseMetadata": {"HTTPStatusCode": 503}},
            {"ResponseMetadata": {"HTTPStatusCode": 200}},
        ]
        with patch.object(
            Command, "prepare_activations", side_effect=CommandError
        ):
            with self.assertRaises(CommandError):
                self.run_rollout("activate")
        ecs.create_service.assert_called_once()
        self.assertTrue(PendingWorkerStart.objects.exists())
        from challenges.models import WorkerDeployment

        with patch.object(
            Command,
            "reconcile",
            side_effect=[(WorkerDeployment.latest(), 0), CommandError()],
        ):
            with self.assertRaises(CommandError):
                self.run_rollout("deploy")
        self.assertEqual(ecs.create_service.call_count, 2)
        self.assertFalse(PendingWorkerStart.objects.exists())
        self.assertEqual(rows.get().workers, 1)

    @patch("challenges.aws_utils.schedule_challenge_cleanup")
    @patch("challenges.aws_utils.setup_auto_scaling_for_service")
    @patch("challenges.aws_utils.get_boto3_client")
    def test_staff_edit_cannot_erase_a_start_completed_after_its_read(
        self, client, scaling, schedule
    ):
        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart

        rows = self.verified_docker()
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_authenticate(user=self.user)
        client.return_value.create_service.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200}
        }
        save = Challenge.save
        observed = []

        def after_read(instance, *args, **kwargs):
            if (
                instance.pk == self.challenge.pk
                and instance.is_disabled
                and not observed
            ):
                observed.append(instance.workers)
                request_code_upload_start(instance.pk)
                observed.append(rows.get().workers)
            return save(instance, *args, **kwargs)

        retention = self.challenge.sqs_retention_period + 60
        with patch.object(Challenge, "save", after_read), patch(
            "challenges.aws_utils.update_sqs_retention_period_task.delay"
        ) as dispatch:
            response = self.client.post(
                reverse("challenges:update_challenge_attributes"),
                {
                    "challenge_pk": self.challenge.pk,
                    "is_disabled": True,
                    "sqs_retention_period": retention,
                },
                format="json",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(observed, [None, 1])
        self.assertTrue(rows.get().is_disabled)
        self.assertEqual(rows.get().sqs_retention_period, retention)
        self.assertEqual(rows.get().workers, 1)
        # The durable receiver replaces the direct Celery handoff when
        # the challenge update migration is included in this release.
        from jobs import models as job_models

        if hasattr(job_models, "PendingChallengeUpdate"):
            dispatch.assert_not_called()
            self.assertEqual(
                job_models.PendingChallengeUpdate.objects.filter(
                    challenge=self.challenge, operation="sqs_retention_period"
                ).count(),
                1,
            )
        else:
            dispatch.assert_called_once()
            (snapshot,) = json.loads(dispatch.call_args.args[0])
            self.assertEqual(snapshot["pk"], self.challenge.pk)
            self.assertEqual(
                snapshot["fields"]["sqs_retention_period"], retention
            )
        self.assertFalse(PendingWorkerStart.objects.exists())
        client.return_value.create_service.assert_called_once()

    @patch("challenges.aws_utils.get_boto3_client")
    def test_start_rechecks_a_staff_disable_before_creation(self, client):
        from unittest.mock import Mock

        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart

        rows = self.verified_docker()
        ecs = Mock()

        def disable(*args, **kwargs):
            rows.update(is_disabled=True)
            return ecs

        client.side_effect = disable
        request_code_upload_start(self.challenge.pk)
        ecs.create_service.assert_not_called()
        self.assertTrue(rows.get().is_disabled)
        self.assertTrue(PendingWorkerStart.objects.exists())

    @patch("challenges.aws_utils.schedule_challenge_cleanup")
    @patch("challenges.aws_utils.setup_auto_scaling_for_service")
    @patch("challenges.aws_utils.get_boto3_client")
    def test_start_does_not_overwrite_a_concurrent_disable(
        self, client, scaling, schedule
    ):
        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart

        rows = self.verified_docker()

        rows.update(evaluation_module_error="old diagnostic")

        def disable(**kwargs):
            rows.update(
                is_disabled=True, evaluation_module_error="new diagnostic"
            )
            return {"ResponseMetadata": {"HTTPStatusCode": 200}}

        client.return_value.create_service.side_effect = disable
        request_code_upload_start(self.challenge.pk)
        self.assertTrue(rows.get().is_disabled)
        self.assertEqual(rows.get().evaluation_module_error, "new diagnostic")
        self.assertTrue(PendingWorkerStart.objects.exists())
        rows.update(is_disabled=False)
        self.run_rollout("activate")
        self.assertFalse(PendingWorkerStart.objects.exists())
        client.return_value.create_service.assert_called_once()

    @patch("challenges.aws_utils.schedule_challenge_cleanup")
    @patch("challenges.aws_utils.setup_auto_scaling_for_service")
    @patch(
        "challenges.aws_utils.build_task_definition_dict",
        return_value=({}, None),
    )
    @patch("challenges.aws_utils.get_boto3_client")
    def test_start_reuses_the_request_after_first_registration(
        self, client, build, scaling, schedule
    ):
        from botocore.exceptions import ReadTimeoutError
        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart

        rows = self.verified_docker(definition="")
        ecs = client.return_value
        ok = {"ResponseMetadata": {"HTTPStatusCode": 200}}
        ecs.register_task_definition.return_value = {
            **ok,
            "taskDefinition": {"taskDefinitionArn": "registered"},
        }
        ecs.create_service.side_effect = [
            ReadTimeoutError(endpoint_url="https://example.invalid"),
            ok,
        ]
        request_code_upload_start(self.challenge.pk)
        self.assertTrue(PendingWorkerStart.objects.exists())
        self.run_rollout("activate")
        self.assertFalse(PendingWorkerStart.objects.exists())
        self.assertEqual(rows.get().workers, 1)
        ecs.register_task_definition.assert_called_once()
        self.assertEqual(ecs.create_service.call_count, 2)
        self.assertEqual(
            ecs.create_service.call_args_list[0],
            ecs.create_service.call_args_list[1],
        )
        self.assertEqual(
            ecs.create_service.call_args.kwargs["taskDefinition"], "registered"
        )

    @patch("challenges.aws_utils.schedule_challenge_cleanup")
    @patch("challenges.aws_utils.setup_auto_scaling_for_service")
    @patch("challenges.aws_utils.get_boto3_client")
    def test_start_checks_a_changed_definition_against_the_existing_service(
        self, client, scaling, schedule
    ):
        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart

        rows = self.verified_docker()
        ecs = client.return_value
        ecs.create_service.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 503}
        }
        request_code_upload_start(self.challenge.pk)
        rows.update(task_def_arn="new")
        service = {
            "status": "ACTIVE",
            "desiredCount": 1,
            "taskDefinition": "new",
            "tags": [],
        }
        ecs.describe_services.return_value = {"services": [service]}
        self.run_rollout("activate")
        self.assertTrue(PendingWorkerStart.objects.exists())
        ecs.create_service.assert_called_once()
        service["tags"] = [
            {"key": "managed_by", "value": "evalai"},
            {"key": "challenge_pk", "value": str(self.challenge.pk)},
        ]
        self.run_rollout("activate")
        self.assertEqual(rows.get().workers, 1)
        self.assertFalse(PendingWorkerStart.objects.exists())
        ecs.create_service.assert_called_once()
        scaling.assert_called_once()
        schedule.assert_called_once()

    @patch("challenges.management.commands.worker_rollout.Command.deploy")
    @patch("challenges.aws_utils._start_code_upload_service")
    def test_foreground_deploy_covers_more_than_one_batch(self, start, deploy):
        from challenges.models import PendingWorkerStart

        self.verified_docker()
        ids = [self.challenge.pk] + [
            Challenge.objects.create(
                title=f"Pending {i}",
                creator=self.challenge_host_team,
                start_date=self.challenge.start_date,
                end_date=self.challenge.end_date,
            ).pk
            for i in range(10)
        ]
        Challenge.objects.filter(pk__in=ids).update(
            is_docker_based=True, approved_by_admin=True, workers=None
        )
        for pk in ids:
            PendingWorkerStart.objects.create(challenge_id=pk)
        start.side_effect = lambda pk: PendingWorkerStart.objects.filter(
            challenge_id=pk
        ).delete()
        self.run_rollout("deploy")
        self.assertEqual(start.call_count, len(ids))
        self.assertFalse(PendingWorkerStart.objects.exists())

    @patch("challenges.management.commands.worker_rollout.Command.deploy")
    @patch("challenges.aws_utils._start_code_upload_service")
    def test_foreground_reports_untried_starts_at_the_deadline(
        self, start, deploy
    ):
        from challenges.models import PendingWorkerStart

        self.verified_docker()
        PendingWorkerStart.objects.create(challenge=self.challenge)
        with patch(
            "challenges.aws_utils.time.monotonic", side_effect=[0, 10000]
        ), self.assertRaises(CommandError):
            self.run_rollout("deploy")
        start.assert_not_called()
        self.assertIn("not attempted 1", self.output.getvalue())
        self.assertTrue(PendingWorkerStart.objects.exists())

    def test_start_rotates_past_locked_rows(self):
        from contextlib import contextmanager

        from challenges.aws_utils import retry_code_upload_starts
        from challenges.models import PendingWorkerStart

        self.verified_docker()
        ids = [
            Challenge.objects.create(
                title=f"Busy {i}",
                creator=self.challenge_host_team,
                start_date=self.challenge.start_date,
                end_date=self.challenge.end_date,
            ).pk
            for i in range(10)
        ] + [self.challenge.pk]
        for pk in ids:
            PendingWorkerStart.objects.create(challenge_id=pk)
        attempted = []

        @contextmanager
        def busy(pk):
            attempted.append(pk)
            yield False

        with patch("challenges.aws_utils.worker_change", busy):
            retry_code_upload_starts(self.revision)
            self.assertNotIn(self.challenge.pk, attempted)
            retry_code_upload_starts(self.revision)
        self.assertIn(self.challenge.pk, attempted)
        self.assertEqual(PendingWorkerStart.objects.count(), 11)

    @patch("challenges.aws_utils.get_boto3_client")
    def test_duplicate_provisioning_does_not_recreate_an_existing_service(
        self, client
    ):
        from challenges.aws_utils import request_code_upload_start
        from challenges.models import PendingWorkerStart

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(is_docker_based=True, workers=1)
        request_code_upload_start(self.challenge.pk)
        self.assertFalse(PendingWorkerStart.objects.exists())
        rows.update(workers=None, approved_by_admin=False)
        request_code_upload_start(self.challenge.pk)
        self.assertFalse(PendingWorkerStart.objects.exists())
        client.assert_not_called()

    @patch("challenges.worker_rollout.get_boto3_client")
    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_rollout_checks_expired_memory_proposals_before_rebuilding(
        self, workers, client
    ):
        from challenges.models import WorkerRecovery

        event = self.begin_recovery()
        self.assertEqual(self.recovery_request(**event), 200)
        self.assertEqual(
            self.recovery_request(
                recovery_id=event["recovery_id"],
                proposed_task_def_arn="resized",
            ),
            200,
        )
        WorkerRecovery.objects.update(expires_at=timezone.now())
        manager = workers.return_value
        manager.deploy.return_value.definition = "release"
        manager.ready.return_value = True
        ecs = client.return_value
        service = {"status": "ACTIVE", "taskDefinition": "unexpected"}
        ecs.describe_services.return_value = {"services": [service]}
        self.run_rollout("prepare")
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        manager.deploy.assert_not_called()
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        service["taskDefinition"] = "resized"
        ecs.describe_task_definition.return_value = {
            "taskDefinition": {
                "taskDefinitionArn": "resized",
                "memory": "4096",
                "cpu": "1024",
            }
        }
        self.run_rollout("deploy")
        selected = manager.deploy.call_args.args[0]
        self.assertEqual(
            (
                selected.task_def_arn,
                selected.worker_memory,
                selected.worker_cpu_cores,
            ),
            ("resized", 4096, 1024),
        )
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.worker_memory, 4096)
        self.assertFalse(WorkerRecovery.objects.exists())

    @patch("challenges.worker_rollout.get_boto3_client")
    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_rollout_keeps_original_sizing_after_unapplied_proposal(
        self, workers, client
    ):
        from challenges.models import WorkerRecovery

        event = self.begin_recovery()
        self.assertEqual(self.recovery_request(**event), 200)
        self.assertEqual(
            self.recovery_request(
                recovery_id=event["recovery_id"],
                proposed_task_def_arn="resized",
            ),
            200,
        )
        WorkerRecovery.objects.update(expires_at=timezone.now())
        manager = workers.return_value
        manager.deploy.return_value.definition = "release"
        manager.ready.return_value = True
        ecs = client.return_value
        ecs.describe_services.return_value = {
            "services": [{"status": "ACTIVE", "taskDefinition": "original"}]
        }
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        selected = manager.deploy.call_args.args[0]
        self.assertEqual(selected.task_def_arn, "original")
        self.assertEqual(selected.worker_memory, self.challenge.worker_memory)
        ecs.describe_services.assert_called_once()
        ecs.describe_task_definition.assert_not_called()
        self.assertFalse(WorkerRecovery.objects.exists())

    @patch("base.utils.get_sqs_queue")
    def test_host_queue_receipt_uses_actual_destination_after_rotation(
        self, lookup
    ):
        from challenges.models import VerifiedWorker
        from jobs.sender import publish_submission_message

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(queue="test", remote_evaluation=True, use_host_sqs=True)
        attrs = {"QueueArn": "first-destination"}
        lookup.return_value.attributes = attrs
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        old = PendingWorkerRollout.objects.get().pk
        attrs["QueueArn"] = "second-destination"
        with self.assertRaises(CommandError):
            self.run_rollout("confirm", hold_id=old)
        self.run_rollout("deploy")
        hold = PendingWorkerRollout.objects.get()
        self.assertNotEqual(old, hold.pk)
        self.run_rollout("confirm", hold_id=hold.pk)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        self.assertNotIn(
            attrs["QueueArn"], repr(VerifiedWorker.objects.values().get())
        )
        # A refreshed connection to the same queue keeps its confirmation.
        rows.update(aws_access_key_id=uuid4().hex)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        attrs["QueueArn"] = "third-destination"
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        attrs["QueueArn"] = "second-destination"
        with patch("jobs.sender.get_or_create_sqs_queue") as get_queue:
            queue = get_queue.return_value
            queue.attributes = {"QueueArn": "different-at-send"}
            with self.assertRaisesRegex(RuntimeError, "queue"):
                publish_submission_message(
                    {"challenge_pk": self.challenge.pk}, notify=False
                )
            queue.send_message.assert_not_called()
        lookup.side_effect = RuntimeError("Unavailable")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("base.utils.get_sqs_queue")
    def test_manual_deployment_can_reverify_changed_queue_ownership(
        self, lookup
    ):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(queue="test", remote_evaluation=True, use_host_sqs=True)
        queue = lookup.return_value
        queue.attributes = {"QueueArn": "original-destination"}
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        initial = PendingWorkerRollout.objects.get().pk
        self.run_rollout("confirm", hold_id=initial)
        lookup.side_effect = RuntimeError("details for operator only")
        self.run_rollout("status")
        self.assertIn("queue lookup unavailable", self.output.getvalue())
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        self.assertFalse(PendingWorkerRollout.objects.exists())
        lookup.side_effect = None
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        queue.attributes = {"QueueArn": "changed-destination"}
        self.run_rollout("status")
        self.assertIn("queue destination changed", self.output.getvalue())
        self.assertNotIn("changed-destination", self.output.getvalue())
        self.assertNotIn("details for operator only", self.output.getvalue())
        self.assertFalse(PendingWorkerRollout.objects.exists())
        self.run_rollout("deploy")
        hold = PendingWorkerRollout.objects.get()
        self.assertNotEqual(hold.pk, initial)
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        self.run_rollout("confirm", hold_id=hold.pk)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("base.utils.get_sqs_queue")
    def test_independent_confirmation_covers_queue_routing(self, queue):
        queue.return_value.attributes = {"QueueArn": "example-owner"}
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(
            remote_evaluation=True,
            use_host_sqs=True,
            queue_aws_region="us-west-2",
        )
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        original = PendingWorkerRollout.objects.get().pk
        rows.update(queue_aws_region="us-east-1")
        with self.assertRaises(CommandError):
            self.run_rollout("confirm", hold_id=original)
        self.run_rollout("deploy")
        self.run_rollout(
            "confirm", hold_id=PendingWorkerRollout.objects.get().pk
        )
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        rows.update(queue_aws_region="us-west-2")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        rows.update(queue_aws_region="us-east-1", use_host_sqs=False)
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        rows.update(use_host_sqs=True)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        rows.update(use_host_sqs=False)
        self.run_rollout("deploy")
        self.run_rollout(
            "confirm", hold_id=PendingWorkerRollout.objects.get().pk
        )
        # A host-only region is irrelevant when EvalAI owns the queue.
        rows.update(queue_aws_region="us-west-2")
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))

    def test_confirmation_is_bound_to_the_inspected_worker(self):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(worker_image_url="custom.invalid/worker:first")
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        original = PendingWorkerRollout.objects.get().pk
        rows.update(worker_image_url="custom.invalid/worker:next")
        with self.assertRaises(CommandError):
            self.run_rollout("confirm", hold_id=original)
        self.run_rollout("deploy")
        replacement = PendingWorkerRollout.objects.get().pk
        self.assertNotEqual(replacement, original)
        with self.assertRaises(CommandError):
            self.run_rollout("confirm", hold_id=original)
        self.run_rollout("confirm", hold_id=replacement)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        rows.update(worker_image_url="custom.invalid/worker:changed")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_independent_receipt_cannot_authorize_managed_service(
        self, workers
    ):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(remote_evaluation=True)
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        self.run_rollout(
            "confirm", hold_id=PendingWorkerRollout.objects.get().pk
        )
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        rows.update(remote_evaluation=False)
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
        manager = workers.return_value
        manager.deploy.return_value.definition = "managed"
        manager.ready.return_value = True
        self.run_rollout("deploy")
        manager.deploy.assert_called_once_with(self.challenge)
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        rows.update(uses_ec2_worker=True)
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("jobs.scoring_outbox.publish_submission_message")
    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_late_scoring_stays_held_through_expiry(self, workers, send):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(is_disabled=True)
        self.run_rollout("prepare")
        self.run_rollout("deploy")
        rows.update(is_disabled=False)
        since = timezone.now()
        submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.user1,
            scoring_publish_pending_since=since,
            status=Submission.SUBMITTED,
        )
        self.assertFalse(queue_for_scoring(submission, since))
        self.assertEqual(
            PendingWorkerRollout.objects.get().challenge_id, self.challenge.pk
        )
        rows.update(end_date=since)
        self.assertFalse(queue_for_scoring(submission, since))
        send.assert_not_called()
        submission.refresh_from_db()
        self.assertEqual(submission.scoring_publish_pending_since, since)
        manager = workers.return_value
        manager.deploy.return_value.definition = "verified"
        manager.ready.return_value = True
        self.run_rollout("deploy")
        manager.deploy.assert_called_once_with(self.challenge)
        self.assertTrue(queue_for_scoring(submission, since))
        send.assert_called_once()

    @patch("challenges.aws_utils.get_boto3_client")
    def test_host_start_respects_hold_and_reloads_verified_definition(
        self, client
    ):
        from challenges.aws_utils import start_workers

        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(workers=None, task_def_arn="old")
        stale = rows.get()
        self.run_rollout("prepare")
        with self.settings(DEBUG=False), patch(
            "challenges.aws_utils.create_service_by_challenge_pk"
        ) as create:
            create.return_value = {"ResponseMetadata": {"HTTPStatusCode": 200}}
            self.assertEqual(start_workers([stale])["count"], 0)
            create.assert_not_called()
            with patch(
                "challenges.management.commands.worker_rollout.ManagedWorkers"
            ) as workers:
                workers.return_value.deploy.return_value.definition = (
                    "verified"
                )
                workers.return_value.ready.return_value = True
                self.run_rollout("deploy")
            self.assertEqual(start_workers([stale])["count"], 1)
            self.assertEqual(create.call_args.args[1].task_def_arn, "verified")

    def test_resource_endpoint_returns_conflict_during_rollout(self):
        self.run_rollout("prepare")
        Challenge.objects.filter(pk=self.challenge.pk).update(workers=1)
        self.client.force_authenticate(user=self.user)
        url = reverse(
            "challenges:scale_resources_by_challenge_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.put(
            url,
            {"worker_cpu_cores": 256, "worker_memory": 1024},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("rollout", response.data["error"])

    def recovery_request(self, **data):
        url = reverse(
            "challenges:update_evaluation_module_error",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        with patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ):
            return self.client.patch(url, data, format="json").status_code

    def begin_recovery(self):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            task_def_arn="original"
        )
        return {
            "recovery_id": str(uuid4()),
            "source_task_def_arn": "original",
            "remaining_ms": 90000,
        }

    @patch("challenges.aws_utils.get_boto3_client")
    @patch(
        "challenges.aws_utils.build_task_definition_dict",
        return_value=({}, None),
    )
    def test_host_changes_wait_for_reserved_recovery(self, build, client):
        from challenges.aws_utils import (
            refresh_task_definition_for_challenge,
            scale_resources,
        )

        recovery = self.begin_recovery()
        self.assertEqual(self.recovery_request(**recovery), 200)
        current = Challenge.objects.get(pk=self.challenge.pk)
        for change in (
            refresh_task_definition_for_challenge,
            lambda challenge: scale_resources(challenge, 1024, 8192),
        ):
            response = change(current)
            self.assertEqual(
                response["ResponseMetadata"]["HTTPStatusCode"], 409
            )
        build.assert_not_called()
        client.return_value.register_task_definition.assert_not_called()

    def test_recovery_rejects_non_object_json(self):
        url = reverse(
            "challenges:update_evaluation_module_error",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        for payload in (42, False, "recovery_id", ["remaining_ms"]):
            with self.subTest(kind=type(payload).__name__):
                self.assertEqual(
                    self.client.patch(url, payload, format="json").status_code,
                    400,
                )

    @patch("challenges.views._authenticate_lambda_request", return_value=None)
    @patch("challenges.worker_cleanup.confirmed_teardown")
    def test_teardown_only_clears_the_expired_matching_recovery(
        self, confirmed, authenticate
    ):
        from challenges.models import WorkerRecovery

        url = reverse(
            "challenges:clear_challenge_worker_state",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(workers=0, task_def_arn="current")
        records = WorkerRecovery.objects.filter(challenge=self.challenge)
        WorkerRecovery.objects.create(
            challenge=self.challenge,
            recovery_id=uuid4(),
            source_task_def_arn="current",
            proposed_task_def_arn="replacement",
            expires_at=timezone.now() + timedelta(minutes=1),
        )
        confirmed.return_value = True
        self.assertEqual(self.client.post(url).status_code, 409)
        self.assertTrue(records.exists())
        records.update(expires_at=timezone.now() - timedelta(seconds=1))
        confirmed.return_value = False
        self.assertEqual(self.client.post(url).status_code, 409)
        self.assertTrue(records.exists())
        self.assertEqual(rows.get().task_def_arn, "current")
        confirmed.return_value = True
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertFalse(records.exists())
        self.assertEqual(rows.get().task_def_arn, "")
        rows.update(workers=0, task_def_arn="current")
        WorkerRecovery.objects.create(
            challenge=self.challenge,
            recovery_id=uuid4(),
            source_task_def_arn="different",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(rows.get().task_def_arn, "")
        self.assertIsNone(rows.get().workers)
        self.assertTrue(records.exists())

    def test_recovery_requires_a_separate_callback_identity(self):
        url = reverse(
            "challenges:update_evaluation_module_error",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        recovery = self.begin_recovery()
        shared, dedicated = str(uuid4()), str(uuid4())
        with patch.dict(
            "os.environ",
            LAMBDA_AUTH_TOKEN=shared,
            WORKER_RECOVERY_AUTH_TOKEN=dedicated,
        ):
            header = f"Bearer {shared}"
            self.assertEqual(
                self.client.patch(
                    url, recovery, format="json", HTTP_AUTHORIZATION=header
                ).status_code,
                403,
            )
            header = f"Bearer {dedicated}"
            self.assertEqual(
                self.client.patch(
                    url, recovery, format="json", HTTP_AUTHORIZATION=header
                ).status_code,
                200,
            )

    def expired_replacement(self, ecs):
        from challenges.models import WorkerRecovery

        event = self.begin_recovery()
        self.assertEqual(self.recovery_request(**event), 200)
        self.assertEqual(
            self.recovery_request(
                recovery_id=event["recovery_id"],
                proposed_task_def_arn="resized",
            ),
            200,
        )
        WorkerRecovery.objects.update(expires_at=timezone.now())
        ecs.describe_services.return_value = {
            "services": [{"status": "ACTIVE", "taskDefinition": "resized"}]
        }
        ecs.describe_task_definition.return_value = {
            "taskDefinition": {
                "taskDefinitionArn": "resized",
                "memory": "4096",
                "cpu": "1024",
            }
        }
        return WorkerRecovery.objects, {**event, "recovery_id": str(uuid4())}

    @patch("challenges.worker_rollout.get_boto3_client")
    def test_stale_event_cannot_replace_an_expired_recovery_result(
        self, client
    ):
        records, event = self.expired_replacement(client.return_value)
        self.assertEqual(self.recovery_request(**event), 409)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.task_def_arn, "resized")
        self.assertEqual(self.challenge.worker_memory, 4096)
        self.assertFalse(records.exists())
        event["source_task_def_arn"] = "resized"
        self.assertEqual(self.recovery_request(**event), 200)

    @patch("challenges.worker_rollout.get_boto3_client")
    def test_stale_event_preserves_a_proposal_while_provider_is_unavailable(
        self, client
    ):
        records, event = self.expired_replacement(client.return_value)
        client.return_value.describe_services.side_effect = RuntimeError(
            "Unavailable"
        )
        self.assertEqual(self.recovery_request(**event), 409)
        self.assertEqual(records.get().proposed_task_def_arn, "resized")
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.task_def_arn, "original")

    @patch(
        "challenges.aws_utils.build_task_definition_dict",
        return_value=({}, None),
    )
    @patch("challenges.worker_rollout.get_boto3_client")
    def test_refresh_recovers_an_expired_replacement_before_registration(
        self, client, build
    ):
        from challenges.aws_utils import refresh_task_definition_for_challenge

        ecs = client.return_value
        records, event = self.expired_replacement(ecs)
        ecs.register_task_definition.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200},
            "taskDefinition": {"taskDefinitionArn": "next"},
        }
        ecs.deregister_task_definition.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200}
        }
        self.challenge.refresh_from_db()
        ecs.describe_services.return_value["services"][0]["taskDefinition"] = (
            "unexpected"
        )
        self.assertEqual(
            refresh_task_definition_for_challenge(
                self.challenge, client=ecs, force_redeploy=False
            )["ResponseMetadata"]["HTTPStatusCode"],
            409,
        )
        ecs.register_task_definition.assert_not_called()
        self.assertTrue(records.exists())
        ecs.describe_services.return_value["services"][0]["taskDefinition"] = (
            "resized"
        )
        self.assertEqual(
            refresh_task_definition_for_challenge(
                self.challenge, client=ecs, force_redeploy=False
            )["ResponseMetadata"]["HTTPStatusCode"],
            200,
        )
        self.assertFalse(records.exists())
        self.assertEqual(build.call_args.args[0].worker_memory, 4096)
        ecs.deregister_task_definition.assert_called_once_with(
            taskDefinition="resized"
        )
        self.assertEqual(self.challenge.task_def_arn, "next")

    @patch("challenges.worker_rollout.get_boto3_client")
    def test_lost_completion_recovers_only_the_proposed_ecs_definition(
        self, client
    ):
        from challenges.models import WorkerRecovery

        recovery = self.begin_recovery()
        self.assertEqual(self.recovery_request(**recovery), 200)
        record = {
            "recovery_id": recovery["recovery_id"],
            "proposed_task_def_arn": "resized",
        }
        self.assertEqual(self.recovery_request(**record), 200)
        self.assertEqual(
            self.recovery_request(
                **{**record, "proposed_task_def_arn": "different"}
            ),
            409,
        )
        next_event = {
            **recovery,
            "recovery_id": str(uuid4()),
            "source_task_def_arn": "resized",
        }
        self.assertEqual(self.recovery_request(**next_event), 409)
        WorkerRecovery.objects.update(expires_at=timezone.now())
        ecs = client.return_value
        service = {"status": "ACTIVE", "taskDefinition": "other"}
        ecs.describe_services.return_value = {"services": [service]}
        self.assertEqual(self.recovery_request(**next_event), 409)
        service["taskDefinition"] = "resized"
        ecs.describe_task_definition.return_value = {
            "taskDefinition": {
                "taskDefinitionArn": "resized",
                "memory": "4096",
                "cpu": "1024",
            }
        }
        self.assertEqual(self.recovery_request(**next_event), 200)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.task_def_arn, "resized")
        self.assertEqual(self.challenge.worker_memory, 4096)
        self.assertEqual(self.challenge.worker_cpu_cores, 1024)
        self.assertEqual(
            self.recovery_request(
                recovery_id=recovery["recovery_id"],
                evaluation_module_error="Old callback",
                task_def_arn="resized",
            ),
            409,
        )

    def test_error_after_proposal_preserves_reconciliation_evidence(self):
        from challenges.models import WorkerRecovery

        recovery = self.begin_recovery()
        self.assertEqual(self.recovery_request(**recovery), 200)
        key = recovery["recovery_id"]
        self.assertEqual(
            self.recovery_request(
                recovery_id=key, proposed_task_def_arn="resized"
            ),
            200,
        )
        self.assertEqual(
            self.recovery_request(
                recovery_id=key, evaluation_module_error="Interrupted"
            ),
            200,
        )
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.evaluation_module_error, "Interrupted")
        self.assertEqual(self.challenge.task_def_arn, "original")
        self.assertEqual(
            WorkerRecovery.active().get().proposed_task_def_arn, "resized"
        )
        self.assertEqual(self.recovery_request(**recovery), 409)

    def test_recovery_cannot_replace_the_verified_definition_without_a_reservation(
        self,
    ):
        self.assertEqual(
            self.recovery_request(
                task_def_arn="stale", evaluation_module_error="Old event"
            ),
            409,
        )
        self.assertEqual(
            self.recovery_request(recovery_id="invalid", remaining_ms=60000),
            400,
        )

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_recovery_and_rollout_cannot_both_replace_a_service(self, workers):
        recovery = self.begin_recovery()
        self.assertEqual(self.recovery_request(**recovery), 200)
        self.assertEqual(self.recovery_request(**recovery), 409)
        self.run_rollout("prepare")
        with self.assertRaises(CommandError):
            self.run_rollout("deploy")
        workers.assert_not_called()
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

        self.assertEqual(
            self.recovery_request(
                recovery_id=recovery["recovery_id"],
                proposed_task_def_arn="resized",
            ),
            200,
        )
        completed = {
            "recovery_id": recovery["recovery_id"],
            "evaluation_module_error": "Memory adjusted",
            "task_def_arn": "resized",
            "worker_memory": 4096,
        }
        self.assertEqual(self.recovery_request(**completed), 200)
        self.assertEqual(self.recovery_request(**completed), 409)
        self.assertEqual(
            self.recovery_request(
                **{**recovery, "source_task_def_arn": "resized"}
            ),
            409,
        )
        workers.return_value.deploy.return_value.definition = "deployed"
        workers.return_value.ready.return_value = True
        self.run_rollout("deploy")
        self.assertEqual(
            workers.return_value.deploy.call_args.args[0].task_def_arn,
            "resized",
        )
        self.assertEqual(self.recovery_request(**recovery), 409)
        self.assertEqual(self.recovery_request(**completed), 409)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.task_def_arn, "deployed")

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_aborted_recovery_cannot_hold_up_a_later_deployment(self, workers):
        from challenges.models import WorkerRecovery

        recovery = self.begin_recovery()
        for invalid in (0, -1, "not an interval", 1000000000):
            recovery["remaining_ms"] = invalid
            self.assertEqual(self.recovery_request(**recovery), 400)
        recovery["remaining_ms"] = 12000
        self.assertEqual(self.recovery_request(**recovery), 200)
        with self.assertRaisesRegex(CommandError, "recovery"):
            self.run_rollout("check-rollback")
        WorkerRecovery.objects.update(expires_at=timezone.now())
        self.run_rollout("prepare")
        workers.return_value.deploy.return_value.definition = "deployed"
        workers.return_value.ready.return_value = True
        self.run_rollout("deploy")
        self.assertEqual(
            self.recovery_request(
                recovery_id=recovery["recovery_id"],
                task_def_arn="abandoned",
                evaluation_module_error="Late callback",
            ),
            409,
        )
        self.assertFalse(PendingWorkerRollout.objects.exists())


@skipUnless(
    connection.vendor == "postgresql", "Requires PostgreSQL lock inspection"
)
class PublicationDuringRolloutTest(TransactionTestCase):
    revision = "b" * 40

    def setUp(self):
        user = User.objects.create_user("publisher")
        team = ChallengeHostTeam.objects.create(
            team_name="Host", created_by=user
        )
        participants = ParticipantTeam.objects.create(
            team_name="Team", created_by=user
        )
        now = timezone.now()
        self.challenge = Challenge.objects.create(
            title="Scoring",
            creator=team,
            workers=1,
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
        )
        phase = ChallengePhase.objects.create(
            name="Scoring",
            codename="phase",
            challenge=self.challenge,
            start_date=self.challenge.start_date,
            end_date=self.challenge.end_date,
        )
        self.submission = Submission.objects.create(
            participant_team=participants,
            challenge_phase=phase,
            created_by=user,
            scoring_publish_pending_since=now,
        )
        revision = patch.dict("os.environ", EVALAI_GIT_REVISION=self.revision)
        revision.start()
        self.addCleanup(revision.stop)

    @patch("challenges.management.commands.worker_rollout.ManagedWorkers")
    def test_ecs_update_excludes_another_rollout_command(self, workers):
        def command(action):
            call_command(
                "worker_rollout",
                action,
                commit_id=self.revision,
                stdout=StringIO(),
            )

        def compete():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout TO '3s'")
                command("prepare")
                return False
            except CommandError:
                return True
            finally:
                connection.close()

        blocked = []

        def update(challenge):
            blocked.append(pool.submit(compete).result(timeout=6))
            return target

        command("prepare")
        manager = workers.return_value
        target = manager.deploy.return_value
        target.definition = "current"
        manager.deploy.side_effect = update
        manager.ready.return_value = True
        with ThreadPoolExecutor(max_workers=1) as pool:
            command("deploy")
        self.assertEqual(blocked, [True])
        self.assertFalse(PendingWorkerRollout.blocks(self.challenge.pk))
        command("prepare")
        self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))

    @patch("challenges.aws_utils.get_boto3_client")
    @patch(
        "challenges.aws_utils.build_task_definition_dict",
        return_value=({}, None),
    )
    def test_busy_host_change_does_not_block_publishers(self, build, client):
        from challenges.aws_utils import scale_resources
        from django.db import transaction
        from jobs.publication import submission_publication

        challenge_pk = self.challenge.pk
        Challenge.objects.filter(pk=challenge_pk).update(
            task_def_arn="current"
        )
        self.challenge.refresh_from_db()

        def prepare():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout TO '2s'")
                with transaction.atomic():
                    Challenge.objects.select_for_update(nowait=True).get(
                        pk=challenge_pk
                    )
                with self.assertRaises(CommandError):
                    call_command(
                        "worker_rollout",
                        "prepare",
                        commit_id=self.revision,
                        stdout=StringIO(),
                    )
                with submission_publication():
                    self.assertFalse(PendingWorkerRollout.objects.exists())
            finally:
                connection.close()

        def register():
            self.assertFalse(connection.in_atomic_block)
            pool.submit(prepare).result(timeout=5)
            return {"ResponseMetadata": {"HTTPStatusCode": 400}}

        client.return_value.register_task_definition.side_effect = register
        with ThreadPoolExecutor(max_workers=1) as pool:
            scale_resources(self.challenge, 1024, 8192)
        client.return_value.register_task_definition.assert_called_once()
        call_command(
            "worker_rollout",
            "prepare",
            commit_id=self.revision,
            stdout=StringIO(),
        )
        self.assertTrue(PendingWorkerRollout.blocks(challenge_pk))

    def test_prepare_waits_for_in_flight_publication(self):
        backend = Future()

        def prepare():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout TO '5s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    backend.set_result(cursor.fetchone()[0])
                call_command(
                    "worker_rollout",
                    "prepare",
                    commit_id=self.revision,
                    stdout=StringIO(),
                )
            finally:
                connection.close()

        def publish(message):
            nonlocal preparing
            preparing = pool.submit(prepare)
            pid = backend.result(timeout=10)
            deadline = monotonic() + 10
            with connection.cursor() as cursor:
                while not preparing.done():
                    cursor.execute(
                        "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                        [pid],
                    )
                    if cursor.fetchone()[0]:
                        return
                    self.assertLess(monotonic(), deadline)
                    sleep(0.01)
            preparing.result()
            self.fail(
                "Preparation committed while a send was still in flight."
            )

        preparing = None
        with ThreadPoolExecutor(max_workers=1) as pool, patch(
            "jobs.scoring_outbox.publish_submission_message",
            side_effect=publish,
        ) as send:
            when = self.submission.scoring_publish_pending_since
            self.assertTrue(queue_for_scoring(self.submission, when))
            preparing.result(timeout=10)
            self.assertTrue(PendingWorkerRollout.blocks(self.challenge.pk))
            self.submission.refresh_from_db()
            self.assertIsNone(self.submission.scoring_publish_pending_since)
            self.assertFalse(queue_for_scoring(self.submission, when))
            send.assert_called_once()

    @patch(
        "jobs.scoring_outbox.publish_submission_message",
        side_effect=RuntimeError,
    )
    def test_failed_send_does_not_leak_a_session_lock(self, send):
        with self.assertRaises(RuntimeError):
            queue_for_scoring(
                self.submission, self.submission.scoring_publish_pending_since
            )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory'"
            )
            self.assertEqual(cursor.fetchone()[0], 0)
        self.submission.refresh_from_db()
        self.assertIsNotNone(self.submission.scoring_publish_pending_since)
