from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import Mock, patch

from allauth.account.models import EmailAddress
from botocore.exceptions import ClientError, ReadTimeoutError
from challenges.models import Challenge, ChallengeConfiguration, ChallengePhase
from challenges.views import extract_zip_file, validate_challenge_config_util
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from hosts.models import ChallengeHost, ChallengeHostTeam
from jobs.models import PendingChallengeUpdate
from jobs.tasks import (
    apply_pending_challenge_update,
    retry_pending_challenge_updates,
)
from rest_framework.test import APIClient


class ChallengeCreationTests(TransactionTestCase):
    def setUp(self):
        transport = self.mock_call(
            "botocore.httpsession.URLLib3Session.send",
            side_effect=AssertionError("Unexpected SDK request"),
        )
        self.addCleanup(lambda: self.assertFalse(transport.called))
        self.ecs = self.mock_call(
            "challenges.aws_utils.get_boto3_client"
        ).return_value
        self.active = {
            "services": [
                {
                    "status": "ACTIVE",
                    "desiredCount": 1,
                    "taskDefinition": "current",
                }
            ]
        }
        self.missing = {"failures": [{"reason": "MISSING"}]}
        self.ecs.describe_services.return_value = self.active
        self.user = User.objects.create_user("host", "host@example.invalid")
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        team = ChallengeHostTeam.objects.create(
            team_name="Organizers", created_by=self.user
        )
        self.membership = ChallengeHost.objects.create(
            user=self.user,
            team_name=team,
            permissions=ChallengeHost.ADMIN,
            status=ChallengeHost.SELF,
        )
        self.team_pk = team.pk
        kwargs = {"challenge_host_team_pk": team.pk}
        self.challenges = reverse(
            "challenges:get_challenge_list", kwargs=kwargs
        )
        self.leave = reverse(
            "hosts:remove_self_from_challenge_host_team", kwargs=kwargs
        )

    def mock_call(self, name, **kwargs):
        stub = patch(name, **kwargs)
        mock = stub.start()
        self.addCleanup(stub.stop)
        return mock

    def client_for_host(self):
        client = APIClient()
        client.force_authenticate(user=self.user)
        return client

    def create_challenge(self):
        now = timezone.now()
        return self.client_for_host().post(
            self.challenges,
            {
                "title": "First challenge",
                "start_date": now,
                "end_date": now + timedelta(days=1),
            },
            format="json",
        )

    def leave_team(self):
        return self.client_for_host().delete(self.leave)

    def overlap(self, first, second):
        backend = Future()

        def concurrent_request():
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend.set_result(cursor.fetchone()[0])
                    return second().status_code
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                first_status = first().status_code
                other = pool.submit(concurrent_request)
                pid = backend.result(timeout=10)
                # Commit only after the second request has reached the
                # conflicting write. It can finish early without the guard.
                deadline = monotonic() + 10
                while not other.done():
                    cursor.execute(
                        "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                        [pid],
                    )
                    if cursor.fetchone()[0]:
                        break
                    self.assertLess(monotonic(), deadline)
                    sleep(0.01)
            return first_status, other.result(timeout=10)

    @skipUnless(
        connection.vendor == "postgresql", "Requires PostgreSQL row locks"
    )
    def test_first_challenge_keeps_the_last_admin(self):
        self.assertEqual(
            self.overlap(self.create_challenge, self.leave_team), (201, 400)
        )

    @skipUnless(
        connection.vendor == "postgresql", "Requires PostgreSQL row locks"
    )
    def test_leaving_first_prevents_creation(self):
        self.assertEqual(
            self.overlap(self.leave_team, self.create_challenge), (204, 401)
        )

    def test_writer_needs_an_eligible_team_admin(self):
        self.membership.permissions = ChallengeHost.WRITE
        self.membership.save(update_fields=["permissions"])
        self.assertEqual(self.create_challenge().status_code, 400)

        successor = User.objects.create_user(
            "successor", "new@example.invalid"
        )
        ChallengeHost.objects.create(
            user=successor,
            team_name_id=self.team_pk,
            permissions=ChallengeHost.ADMIN,
            status=ChallengeHost.ACCEPTED,
        )
        self.assertEqual(self.create_challenge().status_code, 400)
        EmailAddress.objects.create(
            user=successor, email=successor.email, verified=True, primary=True
        )
        self.assertEqual(self.create_challenge().status_code, 201)

    def upload(self, view, during_processing, team_pk=None, **data):
        url = reverse(
            view, kwargs={"challenge_host_team_pk": team_pk or self.team_pk}
        )
        archive = (
            Path(settings.BASE_DIR)
            / "examples"
            / "example1"
            / "test_zip_file.zip"
        ).read_bytes()

        def extract(*args, **kwargs):
            result = extract_zip_file(*args, **kwargs)
            during_processing()
            return result

        def download(*args, **kwargs):
            during_processing()
            return Mock(status_code=200, content=archive)

        processing = (
            patch("challenges.views.requests.get", side_effect=download)
            if view == "challenges:create_challenge_using_zip_file"
            else patch(
                "challenges.views.extract_zip_file", side_effect=extract
            )
        )
        with TemporaryDirectory() as media, self.settings(
            MEDIA_ROOT=media
        ), processing, patch("challenges.views.send_slack_notification"):
            response = self.client_for_host().post(
                url,
                {
                    "zip_configuration": SimpleUploadedFile(
                        "challenge.zip",
                        archive,
                        content_type="application/zip",
                    ),
                    **data,
                },
                format="multipart",
            )
            self.assertFalse(any(p.is_file() for p in Path(media).rglob("*")))
            return response

    def leave_during_processing(self):
        self.assertEqual(self.leave_team().status_code, 204)

    def test_zip_creation_rechecks_membership_after_processing(self):
        response = self.upload(
            "challenges:create_challenge_using_zip_file",
            self.leave_during_processing,
        )
        self.assertEqual(response.status_code, 401)

    def test_github_creation_rechecks_membership_after_processing(self):
        response = self.upload(
            "challenges:create_or_update_github_challenge",
            self.leave_during_processing,
            GITHUB_REPOSITORY="https://github.com/example/benchmark",
        )
        self.assertEqual(response.status_code, 401)

    def existing_challenge(self):
        self.assertEqual(self.create_challenge().status_code, 201)
        challenge = Challenge.objects.get()
        challenge.github_repository = "https://github.com/example/benchmark"
        self.active["services"][0]["tags"] = [
            {"key": "managed_by", "value": "evalai"},
            {"key": "challenge_pk", "value": str(challenge.pk)},
        ]
        challenge.queue = "example"
        challenge.save(update_fields=["github_repository", "queue"])
        ChallengeConfiguration.objects.create(
            challenge=challenge,
            user=self.user,
            zip_configuration="original.zip",
        )
        return challenge

    def test_github_update_does_not_transfer_between_two_host_teams(self):
        challenge = self.existing_challenge()
        other = ChallengeHostTeam.objects.create(
            team_name="Other", created_by=self.user
        )
        ChallengeHost.objects.create(
            team_name=other,
            user=self.user,
            permissions=ChallengeHost.ADMIN,
            status=ChallengeHost.SELF,
        )
        for route in (
            "create_or_update_github_challenge",
            "validate_challenge_config",
        ):
            with self.subTest(route=route):
                response = self.upload(
                    "challenges:" + route,
                    lambda: self.fail("Unexpected processing"),
                    team_pk=other.pk,
                    GITHUB_REPOSITORY=challenge.github_repository,
                )
                self.assertEqual(response.status_code, 403)
        challenge.refresh_from_db()
        self.assertEqual(challenge.creator_id, self.team_pk)
        self.assertEqual(
            ChallengeConfiguration.objects.get().zip_configuration.name,
            "original.zip",
        )

    def test_github_update_does_not_reenable_a_challenge_disabled_during_processing(
        self,
    ):
        challenge = self.existing_challenge()

        def disable():
            url = reverse(
                "challenges:disable_challenge",
                kwargs={"challenge_pk": challenge.pk},
            )
            self.assertEqual(self.client_for_host().post(url).status_code, 204)
            self.leave_during_processing()

        response = self.upload(
            "challenges:create_or_update_github_challenge",
            disable,
            GITHUB_REPOSITORY=challenge.github_repository,
        )
        self.assertEqual(response.status_code, 401)
        challenge.refresh_from_db()
        self.assertTrue(challenge.is_disabled)
        self.assertEqual(challenge.title, "First challenge")
        self.assertEqual(
            ChallengeConfiguration.objects.get().zip_configuration.name,
            "original.zip",
        )

    def test_current_host_update_checks_enabled_state_and_owner_again(self):
        challenge = self.existing_challenge()
        other = ChallengeHostTeam.objects.create(
            team_name="Other", created_by=self.user
        )
        for change in ({"is_disabled": True}, {"creator": other}):
            with self.subTest(change=change):
                current = Challenge.objects.filter(pk=challenge.pk)
                current.update(is_disabled=False, creator_id=self.team_pk)
                response = self.upload(
                    "challenges:create_or_update_github_challenge",
                    lambda: current.update(**change),
                    GITHUB_REPOSITORY=challenge.github_repository,
                )
                self.assertEqual(response.status_code, 409)
                self.assertTrue(
                    current.filter(title=challenge.title, **change).exists()
                )
                self.assertEqual(
                    ChallengeConfiguration.objects.get().zip_configuration.name,
                    "original.zip",
                )

    def test_validation_alone_never_changes_the_live_configuration(self):
        challenge = self.existing_challenge()
        response = self.upload(
            "challenges:validate_challenge_config",
            lambda: None,
            GITHUB_REPOSITORY=challenge.github_repository,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            ChallengeConfiguration.objects.get().zip_configuration.name,
            "original.zip",
        )

    def test_late_upload_errors_roll_back_creation_and_update(self):
        for creating in (True, False):
            challenge = None if creating else self.existing_challenge()
            for failure in (
                {"return_value": {"error": "Invalid prize"}},
                {"side_effect": RuntimeError},
            ):
                with self.subTest(creating=creating, failure=failure), patch(
                    "challenges.views.add_prizes_to_challenge", **failure
                ) as prize:
                    response = self.upload(
                        "challenges:create_or_update_github_challenge",
                        lambda: None,
                        GITHUB_REPOSITORY="https://github.com/example/benchmark",
                    )
                    prize.assert_called_once()
                    self.assertEqual(response.status_code, 400)
                    if creating:
                        self.assertFalse(Challenge.objects.exists())
                        self.assertFalse(
                            ChallengeConfiguration.objects.exists()
                        )
                    else:
                        challenge.refresh_from_db()
                        self.assertEqual(challenge.title, "First challenge")
                        self.assertEqual(
                            ChallengeConfiguration.objects.get().zip_configuration.name,
                            "original.zip",
                        )

    def rejected_github_upload(self, challenge, expected):
        response = self.upload(
            "challenges:create_or_update_github_challenge",
            lambda: None,
            GITHUB_REPOSITORY="https://github.com/example/benchmark",
        )
        self.assertEqual(response.status_code, expected)
        self.assertFalse(ChallengePhase.objects.exists())
        if challenge is None:
            self.assertFalse(Challenge.objects.exists())
            self.assertFalse(ChallengeConfiguration.objects.exists())
        else:
            challenge.refresh_from_db()
            self.assertEqual(challenge.title, "First challenge")
            self.assertEqual(
                ChallengeConfiguration.objects.get().zip_configuration.name,
                "original.zip",
            )

    def test_missing_phase_split_references_roll_back_every_write(self):
        for creating in (True, False):
            challenge = None if creating else self.existing_challenge()
            for reference in (
                "challenge_phase_id",
                "leaderboard_id",
                "dataset_split_id",
            ):

                def missing_reference(*args, **kwargs):
                    errors, config, files = validate_challenge_config_util(
                        *args, **kwargs
                    )
                    config["challenge_phase_splits"][0][reference] = 999
                    return errors, config, files

                with self.subTest(
                    creating=creating, reference=reference
                ), patch(
                    "challenges.views.validate_challenge_config_util",
                    side_effect=missing_reference,
                ):
                    self.rejected_github_upload(challenge, 406)

    def test_script_storage_failure_cleans_up_an_already_written_logo(self):
        save = FileSystemStorage._save
        writes = []

        def save_image(storage, name, content):
            if name.startswith("evaluation_scripts/"):
                raise OSError("Write failed")
            writes.append(name)
            return save(storage, name, content)

        with patch.object(FileSystemStorage, "_save", save_image):
            self.rejected_github_upload(None, 400)
        self.assertTrue(any(name.startswith("logos/") for name in writes))

    def test_database_error_after_storing_file_removes_new_files(self):
        for creating in (True, False):
            challenge = None if creating else self.existing_challenge()
            for model in (ChallengePhase, ChallengeConfiguration):
                saved = []
                save = model.save

                def fail_after_save(instance, *args, **kwargs):
                    save(instance, *args, **kwargs)
                    saved.append(instance.pk)
                    raise RuntimeError("Late database error")

                with self.subTest(
                    creating=creating, model=model
                ), patch.object(model, "save", fail_after_save):
                    self.rejected_github_upload(challenge, 400)
                    self.assertEqual(len(saved), 1)

    @patch("jobs.tasks.apply_pending_challenge_update.delay")
    def test_retention_edit_only_saves_the_requested_fields(self, dispatch):
        challenge = self.existing_challenge()
        rows = Challenge.objects.filter(pk=challenge.pk)
        rows.update(workers=2)
        original_deadline = challenge.end_date
        challenge.end_date += timedelta(days=1)
        challenge.sqs_retention_period += 60
        challenge.save(update_fields=["sqs_retention_period"])
        pending = PendingChallengeUpdate.objects.get(challenge=challenge)
        self.assertEqual(pending.operation, "sqs_retention_period")
        challenge.save(update_fields=["sqs_retention_period"])
        self.assertEqual(
            PendingChallengeUpdate.objects.get().request_id, pending.request_id
        )
        dispatch.assert_called_once_with(pending.pk)
        saved = rows.get()
        self.assertEqual(saved.workers, 2)
        self.assertEqual(saved.end_date, original_deadline)
        self.assertEqual(
            saved.sqs_retention_period, challenge.sqs_retention_period
        )

    @patch(
        "challenges.aws_utils.update_sqs_retention_period",
        return_value={"message": "OK"},
    )
    @patch("challenges.aws_utils.delete_workers")
    @patch(
        "jobs.tasks.apply_pending_challenge_update.delay",
        lambda pk: apply_pending_challenge_update(pk),
    )
    def test_queue_and_worker_changes_only_follow_committed_metadata(
        self, delete, retention
    ):
        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(workers=1)
        for rollback in (True, False):
            challenge = Challenge.objects.get(pk=challenge.pk)
            with transaction.atomic():
                challenge.end_date = timezone.now() - timedelta(days=1)
                challenge.sqs_retention_period += 60
                challenge.save()
                # Later metadata saves must not duplicate either operation.
                challenge.save()
                delete.assert_not_called()
                retention.assert_not_called()
                if rollback:
                    transaction.set_rollback(True)
            if rollback:
                delete.assert_not_called()
                retention.assert_not_called()
        delete.assert_called_once_with([challenge])
        retention.assert_called_once()
        self.assertEqual(
            retention.call_args.args[0].sqs_retention_period,
            challenge.sqs_retention_period,
        )
        self.assertFalse(PendingChallengeUpdate.objects.exists())

    @patch(
        "challenges.aws_utils.restart_workers",
        return_value={"count": 1, "failures": []},
    )
    @patch(
        "jobs.tasks.apply_pending_challenge_update.delay",
        lambda pk: apply_pending_challenge_update(pk),
    )
    def test_worker_restart_waits_for_committed_script(self, restart):
        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(workers=1)
        restart.reset_mock()
        with TemporaryDirectory() as media, self.settings(
            MEDIA_ROOT=media, DEBUG=False
        ):
            for rollback in (True, False):
                challenge = Challenge.objects.get(pk=challenge.pk)
                with transaction.atomic():
                    challenge.evaluation_script = SimpleUploadedFile(
                        "evaluate.zip", b"test"
                    )
                    challenge.save()
                    restart.assert_not_called()
                    if rollback:
                        transaction.set_rollback(True)
                if rollback:
                    restart.assert_not_called()
        restart.assert_called_once_with([challenge])

    @patch("challenges.aws_utils.trigger_eks_node_autoscale")
    @patch(
        "jobs.tasks.apply_pending_challenge_update.delay",
        lambda pk: apply_pending_challenge_update(pk),
    )
    def test_rejected_docker_change_does_not_trigger_autoscale(
        self, autoscale
    ):
        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(is_docker_based=True)
        for rollback in (True, False):
            challenge = Challenge.objects.get(pk=challenge.pk)
            with transaction.atomic():
                challenge.end_date = timezone.now() - timedelta(days=1)
                challenge.save()
                autoscale.assert_not_called()
                if rollback:
                    transaction.set_rollback(True)
            if rollback:
                autoscale.assert_not_called()
        autoscale.assert_called_once_with(
            challenge.pk, trigger_source="challenge_end_date_changed"
        )

    def test_no_unlinked_database_row_during_github_validation(self):
        from challenges.views import validate_challenge_config_util

        def validate(*args, **kwargs):
            self.assertFalse(
                ChallengeConfiguration.objects.filter(
                    challenge__isnull=True
                ).exists()
            )
            return validate_challenge_config_util(*args, **kwargs)

        with patch(
            "challenges.views.validate_challenge_config_util",
            side_effect=validate,
        ):
            response = self.upload(
                "challenges:validate_challenge_config",
                lambda: None,
                GITHUB_REPOSITORY="https://github.com/example/benchmark",
            )
        self.assertEqual(response.status_code, 200)

    @patch("challenges.aws_utils.delete_workers")
    @patch("challenges.aws_utils.update_challenge_cleanup_schedule")
    @patch(
        "jobs.tasks.apply_pending_challenge_update.delay",
        lambda pk: apply_pending_challenge_update(pk),
    )
    def test_only_the_final_date_in_a_transaction_has_an_effect(
        self, schedule, delete
    ):
        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(workers=1)
        with transaction.atomic():
            challenge.end_date = timezone.now() - timedelta(days=1)
            challenge.save(update_fields=["end_date"])
            challenge.end_date = timezone.now() + timedelta(days=5)
            challenge.save(update_fields=["end_date"])
            schedule.assert_not_called()
            delete.assert_not_called()
        schedule.assert_called_once_with(challenge)
        delete.assert_not_called()

    def test_new_deadline_redispatches_after_a_broker_failure(self):
        challenge = self.existing_challenge()
        with patch.object(
            apply_pending_challenge_update,
            "delay",
            side_effect=[RuntimeError("offline"), None],
        ) as dispatch:
            challenge.end_date += timedelta(days=1)
            challenge.save(update_fields=["end_date"])
            first = PendingChallengeUpdate.objects.get()
            with transaction.atomic():
                challenge.end_date += timedelta(days=1)
                challenge.save(update_fields=["end_date"])
                dispatch.assert_called_once_with(first.pk)
            self.assertEqual(dispatch.call_count, 2)
            dispatch.assert_called_with(first.pk)
            self.assertNotEqual(
                PendingChallengeUpdate.objects.get().request_id,
                first.request_id,
            )

    @patch("challenges.aws_utils.update_challenge_cleanup_schedule")
    def test_dispatch_failure_preserves_committed_changes_and_other_work(
        self, schedule
    ):
        challenge = self.existing_challenge()
        challenge.workers = 1
        challenge.save(update_fields=["workers"])
        with patch.object(
            apply_pending_challenge_update,
            "delay",
            side_effect=RuntimeError("Broker offline"),
        ) as dispatch:
            with transaction.atomic():
                challenge.sqs_retention_period += 10
                challenge.end_date += timedelta(days=1)
                challenge.save()
                dispatch.assert_not_called()
        self.assertEqual(dispatch.call_count, 2)
        self.assertEqual(PendingChallengeUpdate.objects.count(), 2)
        self.assertTrue(
            Challenge.objects.filter(
                pk=challenge.pk, end_date=challenge.end_date
            ).exists()
        )
        PendingChallengeUpdate.objects.update(
            requested_at=timezone.now() - timedelta(hours=1)
        )
        with patch.object(
            apply_pending_challenge_update,
            "delay",
            side_effect=apply_pending_challenge_update,
        ), patch(
            "challenges.aws_utils.update_sqs_retention_period",
            side_effect=[{"error": "Service unavailable"}, {"message": "OK"}],
        ) as retention:
            retry_pending_challenge_updates()
            schedule.assert_called_once_with(challenge)
            pending = PendingChallengeUpdate.objects.get()
            apply_pending_challenge_update(pending.pk)
            apply_pending_challenge_update(pending.pk)
        self.assertEqual(retention.call_count, 2)
        self.assertFalse(PendingChallengeUpdate.objects.exists())

    @patch(
        "challenges.aws_utils.restart_workers",
        return_value={"count": 1, "failures": []},
    )
    def test_identical_reupload_still_restarts_the_changed_script(
        self, restart
    ):
        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(workers=1)
        with TemporaryDirectory() as media, self.settings(
            MEDIA_ROOT=media, DEBUG=False
        ), patch.object(apply_pending_challenge_update, "delay"):
            for filename in ("first.zip", "copy.zip"):
                challenge = Challenge.objects.get(pk=challenge.pk)
                challenge.evaluation_script = SimpleUploadedFile(
                    filename, b"new content"
                )
                challenge.save(update_fields=["evaluation_script"])
            current = challenge.evaluation_script.name
            pending = PendingChallengeUpdate.objects.get()
            apply_pending_challenge_update(pending.pk)
            restart.assert_called_once_with([challenge])
            self.assertEqual(
                restart.call_args.args[0][0].evaluation_script.name, current
            )
            self.assertFalse(PendingChallengeUpdate.objects.exists())

    @patch("challenges.aws_utils.delete_workers")
    @patch("challenges.aws_utils.update_challenge_cleanup_schedule")
    def test_undelivered_teardown_rechecks_the_current_end_date(
        self, schedule, delete
    ):
        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(workers=1)
        with patch.object(apply_pending_challenge_update, "delay"):
            challenge = Challenge.objects.get(pk=challenge.pk)
            challenge.end_date = timezone.now() - timedelta(days=1)
            challenge.save(update_fields=["end_date"])
            earlier = PendingChallengeUpdate.objects.get()
            challenge.end_date = timezone.now() + timedelta(days=1)
            challenge.save(update_fields=["end_date"])
        apply_pending_challenge_update(earlier.pk)
        delete.assert_not_called()
        schedule.assert_called_once_with(challenge)
        self.assertFalse(PendingChallengeUpdate.objects.exists())

    @skipUnless(
        connection.vendor == "postgresql", "Requires PostgreSQL row locks"
    )
    @patch("challenges.aws_utils.delete_workers")
    def test_teardown_holds_challenge_lock_through_service_change(
        self, delete
    ):
        from django.db import OperationalError

        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(workers=1)
        with patch.object(apply_pending_challenge_update, "delay"):
            challenge.end_date = timezone.now() - timedelta(days=1)
            challenge.save(update_fields=["end_date"])
        pending = PendingChallengeUpdate.objects.get()

        def attempt_renewal():
            try:
                with transaction.atomic():
                    Challenge.objects.select_for_update(nowait=True).get(
                        pk=challenge.pk
                    )
            except OperationalError as exc:
                return exc.__cause__.pgcode
            finally:
                connection.close()

        results = []

        def teardown(challenges):
            with ThreadPoolExecutor(max_workers=1) as pool:
                results.append(pool.submit(attempt_renewal).result(timeout=10))
            return {"count": 1, "failures": []}

        delete.side_effect = teardown
        apply_pending_challenge_update(pending.pk)
        self.assertEqual(results, ["55P03"])  # lock_not_available
        self.assertFalse(PendingChallengeUpdate.objects.exists())

    @patch("challenges.aws_utils.update_challenge_cleanup_schedule")
    def test_interrupted_callback_and_worker_failure_are_recoverable(
        self, schedule
    ):
        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(workers=1)
        with patch("jobs.challenge_updates.transaction.on_commit"):
            challenge.end_date = timezone.now() + timedelta(days=7)
            challenge.save(update_fields=["end_date"])
        pending = PendingChallengeUpdate.objects.get()
        with patch.object(apply_pending_challenge_update, "delay") as dispatch:
            retry_pending_challenge_updates()
            dispatch.assert_not_called()
            PendingChallengeUpdate.objects.update(
                requested_at=timezone.now() - timedelta(hours=1)
            )
            retry_pending_challenge_updates()
            dispatch.assert_called_once_with(pending.pk)
        schedule.side_effect = [
            RuntimeError("Private provider response"),
            False,
            None,
        ]
        with self.assertLogs("jobs", level="WARNING") as logs:
            for _ in range(2):
                apply_pending_challenge_update(pending.pk)
                self.assertTrue(PendingChallengeUpdate.objects.exists())
        self.assertNotIn("Private provider response", str(logs.output))
        apply_pending_challenge_update(pending.pk)
        self.assertFalse(PendingChallengeUpdate.objects.exists())

    def worker_update(
        self, *, workers=0, expired=True, disabled=False, approved=True
    ):
        challenge = self.existing_challenge()
        Challenge.objects.filter(pk=challenge.pk).update(
            approved_by_admin=approved,
            is_disabled=disabled,
            workers=workers,
            task_def_arn="current",
            end_date=timezone.now() + timedelta(days=-1 if expired else 1),
        )
        self.pending = PendingChallengeUpdate.objects.create(
            challenge=challenge, operation="end_date"
        )
        self.success = {"ResponseMetadata": {"HTTPStatusCode": 200}}
        self.ecs.create_service.return_value = self.success
        self.ecs.delete_service.return_value = self.success
        self.ecs.deregister_task_definition.return_value = self.success
        self.ecs.describe_task_definition.return_value = {
            "taskDefinition": {
                "status": "ACTIVE",
                "taskDefinitionArn": "current",
            }
        }
        self.scaling = self.mock_call(
            "challenges.aws_utils.setup_auto_scaling_for_service"
        )
        self.cleanup = self.mock_call(
            "challenges.aws_utils.cleanup_auto_scaling_for_service"
        )
        self.remove_logs = self.mock_call(
            "challenges.aws_utils.delete_log_group"
        )
        self.schedule = self.mock_call(
            "challenges.aws_utils.schedule_challenge_cleanup"
        )
        self.reschedule = self.mock_call(
            "challenges.aws_utils.update_challenge_cleanup_schedule"
        )
        return Challenge.objects.get(pk=challenge.pk)

    def deliver(self, *, pending):
        apply_pending_challenge_update(self.pending.pk)
        self.assertEqual(
            PendingChallengeUpdate.objects.filter(pk=self.pending.pk).exists(),
            pending,
        )

    def test_schedule_failure_after_create_retries_without_another_service(
        self,
    ):
        challenge = self.worker_update(workers=None, expired=False)
        self.ecs.describe_services.side_effect = [
            self.missing,
            self.active,
            self.active,
        ]
        self.schedule.return_value = False
        self.deliver(pending=True)
        challenge.refresh_from_db()
        self.assertEqual(challenge.workers, 1)
        self.deliver(pending=False)
        self.ecs.create_service.assert_called_once()
        self.schedule.assert_called_once_with(challenge)
        self.reschedule.assert_called_once_with(challenge)

    def test_failed_deregistration_only_retries_the_remaining_definition(self):
        challenge = self.worker_update(approved=False)
        self.ecs.deregister_task_definition.side_effect = [
            ClientError(
                {
                    "Error": {"Code": "AccessDenied"},
                    "ResponseMetadata": {"HTTPStatusCode": 403},
                },
                "DeregisterTaskDefinition",
            ),
            self.success,
        ]
        self.deliver(pending=True)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.workers)
        self.assertEqual(challenge.task_def_arn, "current")
        self.remove_logs.assert_not_called()
        self.deliver(pending=False)
        challenge.refresh_from_db()
        self.assertEqual(challenge.task_def_arn, "")
        self.assertEqual(self.ecs.deregister_task_definition.call_count, 2)
        self.ecs.delete_service.assert_called_once()
        self.cleanup.assert_called_once()
        self.remove_logs.assert_called_once()

    def test_cleanup_waits_if_the_attached_revision_differs(self):
        challenge = self.worker_update(workers=0)
        service = self.active["services"][0]
        service.update(desiredCount=0, taskDefinition="previous")
        self.deliver(pending=True)
        self.cleanup.assert_not_called()
        self.ecs.delete_service.assert_not_called()
        self.ecs.deregister_task_definition.assert_not_called()
        challenge.refresh_from_db()
        self.assertEqual(challenge.task_def_arn, "current")
        service["taskDefinition"] = "current"
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()
        self.ecs.deregister_task_definition.assert_called_once_with(
            taskDefinition="current"
        )

    def test_stopped_cleanup_retires_owned_revisions_across_a_retry(self):
        challenge = self.worker_update(workers=0)
        family = (
            f"arn:aws:ecs:local:{'0' * 12}:task-definition/{challenge.queue}"
        )
        stored, attached, latest = [f"{family}:{i}" for i in (2, 1, 3)]
        Challenge.objects.filter(pk=challenge.pk).update(task_def_arn=stored)
        service = self.active["services"][0]
        service.update(desiredCount=0, taskDefinition=attached)
        self.ecs.delete_service.return_value = {
            **self.success,
            "service": {"taskDefinition": latest},
        }
        retired = []

        def retire(*, taskDefinition):
            if taskDefinition == latest and latest not in retired:
                retired.append(latest)
                raise ReadTimeoutError(endpoint_url="https://ecs.invalid")
            retired.append(taskDefinition)
            return self.success

        self.ecs.deregister_task_definition.side_effect = retire
        self.deliver(pending=False)
        self.pending = PendingChallengeUpdate.objects.get(operation="retire")
        self.ecs.describe_services.return_value = self.missing
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()
        self.assertCountEqual(retired, [stored, attached, latest, latest])
        challenge.refresh_from_db()
        self.assertIsNone(challenge.workers)
        self.assertEqual(challenge.task_def_arn, "")

    def stopped_siblings(self):
        challenge = self.worker_update(workers=0)
        family = (
            f"arn:aws:ecs:local:{'0' * 12}:task-definition/{challenge.queue}"
        )
        stored, attached = f"{family}:2", f"{family}:1"
        challenge.task_def_arn = stored
        challenge.save(update_fields=["task_def_arn"])
        self.active["services"][0].update(
            desiredCount=0, taskDefinition=attached
        )
        return challenge, stored, attached

    def test_cleanup_keeps_both_revisions_after_losing_delete_response(self):
        challenge, stored, attached = self.stopped_siblings()
        self.ecs.delete_service.side_effect = [
            ReadTimeoutError(endpoint_url="https://ecs.invalid"),
            ClientError(
                {"Error": {"Code": "ServiceNotFoundException"}},
                "DeleteService",
            ),
        ]
        self.deliver(pending=True)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.retiring_task_definitions, [attached])
        self.ecs.deregister_task_definition.assert_not_called()
        self.ecs.describe_services.return_value = self.missing
        self.deliver(pending=False)
        self.assertCountEqual(
            [
                c.kwargs["taskDefinition"]
                for c in self.ecs.deregister_task_definition.call_args_list
            ],
            [stored, attached],
        )
        self.assertFalse(PendingChallengeUpdate.objects.exists())

    def test_renewal_can_restart_while_detached_retirement_is_denied(self):
        challenge, stored, attached = self.stopped_siblings()

        def retire(*, taskDefinition):
            if taskDefinition == attached:
                raise ClientError(
                    {"Error": {"Code": "AccessDenied"}},
                    "DeregisterTaskDefinition",
                )
            return self.success

        self.ecs.deregister_task_definition.side_effect = retire
        self.deliver(pending=False)
        retirement = PendingChallengeUpdate.objects.get(operation="retire")
        self.assertEqual(retirement.retiring_task_definitions, [attached])
        challenge.refresh_from_db()
        with patch.object(apply_pending_challenge_update, "delay"):
            challenge.end_date = timezone.now() + timedelta(days=1)
            challenge.save(update_fields=["end_date"])
        self.ecs.describe_services.return_value = self.missing
        apply_pending_challenge_update(retirement.pk)
        self.pending = PendingChallengeUpdate.objects.get(operation="end_date")
        with patch(
            "challenges.aws_utils.start_workers",
            return_value={"count": 1, "failures": []},
        ) as start:
            self.deliver(pending=False)
        start.assert_called_once()
        self.assertEqual(
            PendingChallengeUpdate.objects.get().pk, retirement.pk
        )
        self.ecs.deregister_task_definition.side_effect = None
        apply_pending_challenge_update(retirement.pk)
        self.assertFalse(PendingChallengeUpdate.objects.exists())

    def test_manual_delete_retires_the_attached_sibling_too(self):
        from challenges.aws_utils import delete_workers

        challenge, stored, attached = self.stopped_siblings()
        self.pending.delete()
        challenge.workers = 1
        challenge.save(update_fields=["workers"])
        self.ecs.update_service.return_value = self.success
        result = delete_workers([challenge])
        self.assertEqual(result, {"count": 1, "failures": []})
        self.assertCountEqual(
            [
                c.kwargs["taskDefinition"]
                for c in self.ecs.deregister_task_definition.call_args_list
            ],
            [stored, attached],
        )

    def test_renewal_between_cleanup_passes_keeps_the_attached_revision(self):
        from jobs import challenge_updates

        challenge, stored, attached = self.stopped_siblings()
        original = challenge_updates._process_locked_update
        renewed = timezone.now() + timedelta(days=1)
        observations = []

        def renew_after_observation(pk, challenge_id):
            result = original(pk, challenge_id)
            if not observations:
                self.assertFalse(connection.in_atomic_block)
                self.pending.refresh_from_db()
                observations.extend(self.pending.retiring_task_definitions)
                Challenge.objects.filter(pk=challenge_id).update(
                    end_date=renewed
                )
            return result

        with patch.object(
            challenge_updates,
            "_process_locked_update",
            side_effect=renew_after_observation,
        ):
            self.deliver(pending=False)
        self.assertEqual(observations, [attached])
        self.ecs.delete_service.assert_not_called()
        self.reschedule.assert_called_once()
        self.pending = PendingChallengeUpdate.objects.get(operation="retire")
        self.deliver(pending=True)
        self.ecs.deregister_task_definition.assert_not_called()
        self.active["services"][0].update(
            taskDefinition=stored, deployments=[{"taskDefinition": attached}]
        )
        self.deliver(pending=True)
        self.ecs.deregister_task_definition.assert_not_called()
        self.active["services"][0].update(
            deployments=[{"taskDefinition": stored}]
        )
        self.deliver(pending=False)
        self.ecs.deregister_task_definition.assert_called_once_with(
            taskDefinition=attached
        )

    def test_cleanup_rejects_an_unrelated_worker_family(self):
        challenge = self.worker_update(workers=0)
        family = f"arn:aws:ecs:local:{'0' * 12}:task-definition/"
        Challenge.objects.filter(pk=challenge.pk).update(
            task_def_arn=f"{family}{challenge.queue}:2"
        )
        service = self.active["services"][0]
        service.update(desiredCount=0, taskDefinition=f"{family}other:1")
        self.deliver(pending=True)
        service.update(taskDefinition=f"{family}{challenge.queue}:1", tags=[])
        self.deliver(pending=True)
        self.ecs.delete_service.assert_not_called()
        self.ecs.deregister_task_definition.assert_not_called()

    def test_disabled_challenge_still_finishes_cleanup(self):
        self.worker_update(disabled=True)
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()
        self.ecs.deregister_task_definition.assert_called_once_with(
            taskDefinition="current"
        )

    def test_disabled_challenge_does_not_start_workers(self):
        self.worker_update(disabled=True, workers=None, expired=False)
        self.deliver(pending=True)
        self.ecs.create_service.assert_not_called()

    def test_renewal_recovers_when_deletion_outlives_the_transaction(self):
        challenge = self.worker_update()
        with transaction.atomic():
            self.deliver(pending=False)
            self.ecs.delete_service.assert_called_once()
            transaction.set_rollback(True)
        challenge.refresh_from_db()
        self.assertEqual(challenge.workers, 0)
        with patch.object(apply_pending_challenge_update, "delay"):
            challenge.end_date = timezone.now() + timedelta(days=3)
            challenge.save(update_fields=["end_date"])
        self.ecs.describe_services.return_value = self.missing
        self.ecs.deregister_task_definition.side_effect = ClientError(
            {
                "Error": {
                    "Code": "ClientException",
                    "Message": "TaskDefinition is inactive",
                }
            },
            "DeregisterTaskDefinition",
        )

        def register(client, queue, current):
            current.task_def_arn = "replacement"
            current.save(update_fields=["task_def_arn"])
            return self.success

        self.mock_call(
            "challenges.aws_utils.register_task_def_by_challenge_pk",
            side_effect=register,
        )
        self.deliver(pending=False)
        challenge.refresh_from_db()
        self.assertEqual(challenge.workers, 1)
        self.assertEqual(challenge.task_def_arn, "replacement")
        self.ecs.create_service.assert_called_once()
        self.schedule.assert_called_once_with(challenge)
        self.reschedule.assert_not_called()

    def test_renewal_waits_for_an_unambiguous_service_state(self):
        self.worker_update(workers=1, expired=False)
        self.ecs.describe_services.side_effect = [
            {"services": [{"status": "DRAINING"}]},
            {"failures": [{"reason": "UNKNOWN"}]},
            {},
            self.active,
            self.active,
        ]
        for _ in range(3):
            self.deliver(pending=True)
        self.reschedule.assert_not_called()
        self.deliver(pending=False)
        self.reschedule.assert_called_once()
        self.ecs.create_service.assert_not_called()
        self.ecs.deregister_task_definition.assert_not_called()

    def rollback_renewal(self):
        from jobs.challenge_updates import request_update

        challenge = self.worker_update(workers=None, expired=False)
        rows = Challenge.objects.filter(pk=challenge.pk)
        self.pending.delete()
        rows.update(evaluation_module_error="previous")
        with patch.object(apply_pending_challenge_update, "delay"):
            request_update(challenge.pk, "end_date")
        self.pending = PendingChallengeUpdate.objects.get(
            challenge=challenge, operation="end_date"
        )
        self.ecs.describe_services.side_effect = [
            self.missing,
            self.active,
            self.active,
        ]
        with transaction.atomic():
            self.deliver(pending=False)
            self.ecs.create_service.assert_called_once()
            self.assertIsNone(rows.get().evaluation_module_error)
            transaction.set_rollback(True)
        self.assertEqual(rows.get().evaluation_module_error, "previous")
        return rows

    def test_adopted_create_clears_only_the_original_error(self):
        rows = self.rollback_renewal()
        self.deliver(pending=False)
        self.assertEqual(rows.get().workers, 1)
        self.assertIsNone(rows.get().evaluation_module_error)
        self.ecs.create_service.assert_called_once()

    def test_adopted_create_preserves_a_new_error(self):
        rows = self.rollback_renewal()
        rows.update(evaluation_module_error="more recent")
        self.deliver(pending=False)
        self.assertEqual(rows.get().workers, 1)
        self.assertEqual(rows.get().evaluation_module_error, "more recent")
        self.ecs.create_service.assert_called_once()

    def test_deadline_edit_preserves_the_original_renewal_diagnostic(self):
        from jobs.challenge_updates import request_update

        rows = self.rollback_renewal()
        rows.update(evaluation_module_error="new report")
        with patch.object(apply_pending_challenge_update, "delay") as dispatch:
            request_update(rows.get().pk, "end_date")
        dispatch.assert_called_once_with(self.pending.pk)
        self.deliver(pending=False)
        self.assertEqual(rows.get().workers, 1)
        self.assertEqual(rows.get().evaluation_module_error, "new report")
        self.ecs.create_service.assert_called_once()

    def test_renewal_reuses_a_service_created_before_a_rollback(self):
        challenge = self.worker_update(workers=None, expired=False)
        self.scaling.side_effect = [False, True]
        self.deliver(pending=True)
        self.reschedule.assert_not_called()
        self.active["services"][0].update(
            desiredCount=0, taskDefinition="replacement"
        )
        self.deliver(pending=False)
        challenge.refresh_from_db()
        self.assertEqual(challenge.workers, 0)
        self.assertEqual(challenge.task_def_arn, "replacement")
        self.reschedule.assert_called_once()
        self.ecs.create_service.assert_not_called()

    def test_expiry_cleans_up_when_creation_outlives_the_transaction(self):
        challenge = self.worker_update(workers=None, expired=False)
        self.ecs.describe_services.side_effect = [self.missing, self.active]
        self.active["services"][0]["desiredCount"] = 0
        with transaction.atomic():
            self.deliver(pending=False)
            self.ecs.create_service.assert_called_once()
            transaction.set_rollback(True)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.workers)
        self.scaling.reset_mock()
        with patch.object(apply_pending_challenge_update, "delay"):
            challenge.end_date = timezone.now() - timedelta(days=1)
            challenge.save(update_fields=["end_date"])
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()
        self.scaling.assert_not_called()

    def test_does_not_adopt_an_unrelated_service_after_a_rollback(self):
        self.worker_update(workers=None, expired=False)
        self.active["services"][0]["tags"][-1]["value"] = "other"
        self.deliver(pending=True)
        self.scaling.assert_not_called()
        self.reschedule.assert_not_called()
        self.ecs.create_service.assert_not_called()
        self.ecs.delete_service.assert_not_called()

    def test_failed_lookup_and_retirement_leave_renewal_pending(self):
        challenge = self.worker_update(approved=False)
        error = {"Error": {"Code": "AccessDenied"}}
        Challenge.objects.filter(pk=challenge.pk).update(
            end_date=timezone.now() + timedelta(days=1)
        )
        self.ecs.describe_services.side_effect = [
            ClientError(error, "DescribeServices"),
            {"services": [{"status": "INACTIVE"}]},
            ClientError(
                {"Error": {"Code": "ServiceNotFoundException"}},
                "DescribeServices",
            ),
        ]
        self.ecs.deregister_task_definition.side_effect = [
            ClientError(error, "DeregisterTaskDefinition"),
            self.success,
        ]
        self.deliver(pending=True)
        self.deliver(pending=True)
        self.deliver(pending=False)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.workers)
        self.assertEqual(challenge.task_def_arn, "")
        self.ecs.create_service.assert_not_called()
        self.reschedule.assert_not_called()

    def test_renewal_repairs_failed_scaling_after_creation(self):
        self.worker_update(workers=None, expired=False)
        self.scaling.side_effect = [False, True]
        self.ecs.describe_services.side_effect = [
            self.missing,
            self.active,
            self.active,
        ]
        self.deliver(pending=True)
        self.deliver(pending=False)
        self.ecs.create_service.assert_called_once()
        self.assertEqual(self.scaling.call_count, 2)
        self.schedule.assert_called_once()
        self.reschedule.assert_called_once()

    def test_submission_start_keeps_cleanup_pending_even_without_renewal(self):
        from challenges.aws_utils import ensure_workers_for_submission

        challenge = self.worker_update(workers=None, expired=False)
        self.pending.delete()
        self.schedule.return_value = False
        with self.settings(TEST=False), patch.object(
            apply_pending_challenge_update, "delay"
        ) as dispatch:
            ensure_workers_for_submission(challenge)
        self.pending = PendingChallengeUpdate.objects.get(challenge=challenge)
        dispatch.assert_called_once_with(self.pending.pk)
        self.deliver(pending=False)
        self.reschedule.assert_called_once_with(challenge)
        self.ecs.create_service.assert_called_once()

    def test_docker_service_start_retries_scaling_and_clears_the_previous_error(
        self,
    ):
        from challenges.aws_utils import create_service_by_challenge_pk

        challenge = self.worker_update(workers=None, expired=False)
        self.pending.delete()
        Challenge.objects.filter(pk=challenge.pk).update(
            is_docker_based=True, evaluation_module_error="Previous failure"
        )
        challenge = Challenge.objects.get(pk=challenge.pk)
        self.scaling.side_effect = [False, True]
        with patch.object(apply_pending_challenge_update, "delay"):
            create_service_by_challenge_pk(self.ecs, challenge, "start")
        self.pending = PendingChallengeUpdate.objects.get(challenge=challenge)
        self.deliver(pending=False)
        self.assertEqual(self.scaling.call_count, 2)
        self.reschedule.assert_called_once()
        self.ecs.create_service.assert_called_once()
        challenge.refresh_from_db()
        self.assertFalse(challenge.evaluation_module_error)

    def test_scheduled_cleanup_deletes_the_docker_service_after_drain(self):
        from jobs.models import Submission
        from participants.models import ParticipantTeam

        challenge = self.worker_update()
        self.pending.delete()
        Challenge.objects.filter(pk=challenge.pk).update(is_docker_based=True)
        phase = ChallengePhase.objects.create(
            challenge=challenge, name="Run", codename="run"
        )
        team = ParticipantTeam.objects.create(
            team_name="Team", created_by=self.user
        )
        entry = Submission.objects.create(
            challenge_phase=phase, participant_team=team, created_by=self.user
        )
        url = reverse(
            "challenges:request_worker_cleanup",
            kwargs={"challenge_pk": challenge.pk},
        )
        with patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ), patch.object(apply_pending_challenge_update, "delay"):
            self.assertEqual(APIClient().post(url, {}).status_code, 202)
        self.pending = PendingChallengeUpdate.objects.get(challenge=challenge)
        self.deliver(pending=True)
        self.ecs.delete_service.assert_not_called()
        Submission.objects.filter(pk=entry.pk).update(
            status=Submission.FINISHED
        )
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()

    def test_retry_includes_disabled_challenge_without_a_deadline(self):
        challenge = self.worker_update(disabled=True)
        Challenge.objects.filter(pk=challenge.pk).update(end_date=None)
        PendingChallengeUpdate.objects.update(
            requested_at=timezone.now() - timedelta(hours=1)
        )
        with patch.object(apply_pending_challenge_update, "delay") as deliver:
            retry_pending_challenge_updates()
        deliver.assert_called_once_with(self.pending.pk)
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()

    def test_renewal_uses_the_count_after_scaling(self):
        challenge = self.worker_update(workers=0, expired=False)
        Challenge.objects.filter(pk=challenge.pk).update(min_ecs_workers=1)
        before = {**self.active["services"][0], "desiredCount": 0}
        self.ecs.describe_services.side_effect = [
            {"services": [before]},
            self.active,
        ]
        self.deliver(pending=False)
        self.scaling.assert_called_once()
        challenge.refresh_from_db()
        self.assertEqual(challenge.workers, 1)

    def test_renewal_waits_for_scaling_to_reach_the_configured_range(self):
        challenge = self.worker_update(workers=2, expired=False)
        Challenge.objects.filter(pk=challenge.pk).update(
            min_ecs_workers=1, max_ecs_workers=1
        )
        service = self.active["services"][0]
        self.ecs.describe_services.side_effect = [
            {"services": [{**service, "desiredCount": count}]}
            for count in (0, 0, 3, 3, 0, 1)
        ]
        for _ in range(2):
            self.deliver(pending=True)
            challenge.refresh_from_db()
            self.assertEqual(challenge.workers, 2)
            self.reschedule.assert_not_called()
        self.deliver(pending=False)
        challenge.refresh_from_db()
        self.assertEqual(challenge.workers, 1)
        self.reschedule.assert_called_once()
        self.ecs.create_service.assert_not_called()

    def test_renewal_rechecks_service_ownership_after_scaling(self):
        self.worker_update(workers=0, expired=False)
        other = {**self.active["services"][0], "tags": []}
        self.ecs.describe_services.side_effect = [
            self.active,
            {"services": [other]},
        ]
        self.deliver(pending=True)
        self.reschedule.assert_not_called()

    def test_renewal_restores_scaling_even_with_a_stale_positive_count(self):
        challenge = self.worker_update(workers=2, expired=False)
        self.active["services"][0]["desiredCount"] = 0
        self.scaling.side_effect = [False, True]
        self.deliver(pending=True)
        self.deliver(pending=False)
        self.assertEqual(self.scaling.call_count, 2)
        challenge.refresh_from_db()
        self.assertEqual(challenge.workers, 0)
        self.ecs.create_service.assert_not_called()

    def test_renewal_cannot_reuse_an_inactive_task_definition(self):
        challenge = self.worker_update(workers=None, expired=False)
        self.ecs.describe_services.return_value = self.missing
        self.ecs.describe_task_definition.side_effect = [
            ClientError(
                {"Error": {"Code": "AccessDenied"}}, "DescribeTaskDefinition"
            ),
            {
                "taskDefinition": {
                    "status": "ACTIVE",
                    "taskDefinitionArn": "unrelated",
                }
            },
            {
                "taskDefinition": {
                    "status": "UNKNOWN",
                    "taskDefinitionArn": "current",
                }
            },
            {
                "taskDefinition": {
                    "status": "INACTIVE",
                    "taskDefinitionArn": "current",
                }
            },
        ]

        def register(client, queue, current):
            self.assertFalse(current.task_def_arn)
            current.task_def_arn = "fresh"
            current.save(update_fields=["task_def_arn"])
            return self.success

        self.mock_call(
            "challenges.aws_utils.register_task_def_by_challenge_pk",
            side_effect=register,
        )
        for _ in range(3):
            self.deliver(pending=True)
            self.ecs.create_service.assert_not_called()
        self.deliver(pending=False)
        challenge.refresh_from_db()
        self.assertEqual(challenge.task_def_arn, "fresh")
        self.assertEqual(
            self.ecs.create_service.call_args.kwargs["taskDefinition"], "fresh"
        )

    def test_expiry_waits_for_all_inflight_scoring(self):
        from jobs.models import Submission
        from participants.models import ParticipantTeam

        challenge = self.worker_update()
        team = ParticipantTeam.objects.create(
            team_name="Scoring", created_by=self.user
        )
        phase = ChallengePhase.objects.create(
            challenge=challenge, name="Score", codename="score"
        )
        entry = Submission.objects.create(
            challenge_phase=phase,
            participant_team=team,
            created_by=self.user,
        )
        for state in [
            Submission.SUBMITTING,
            Submission.SUBMITTED,
            Submission.QUEUED,
            Submission.RUNNING,
            Submission.RESUMING,
        ]:
            Submission.objects.filter(pk=entry.pk).update(status=state)
            self.deliver(pending=True)
            self.ecs.delete_service.assert_not_called()
        Submission.objects.filter(pk=entry.pk).update(
            status=Submission.FINISHED
        )
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()

    def test_abandoned_reservation_does_not_prevent_expired_cleanup(self):
        from django.core.management import CommandError, call_command
        from jobs.models import Submission
        from participants.models import ParticipantTeam

        challenge = self.worker_update()
        phase = ChallengePhase.objects.create(
            challenge=challenge, name="Run", codename="run"
        )
        team = ParticipantTeam.objects.create(
            team_name="Team", created_by=self.user
        )
        entry = Submission.objects.create(
            challenge_phase=phase, participant_team=team, created_by=self.user
        )
        row = Submission.objects.filter(pk=entry.pk)
        row.update(
            status=Submission.SUBMITTING,
            submitted_at=timezone.now()
            - timedelta(seconds=settings.PRESIGNED_URL_EXPIRY_TIME + 1),
        )
        # A slow signing request can finish long after the row was created.
        row.update(multipart_expires_at=timezone.now() + timedelta(minutes=1))
        self.deliver(pending=True)
        self.assertEqual(row.get().status, Submission.SUBMITTING)
        self.ecs.delete_service.assert_not_called()
        row.update(multipart_expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaisesRegex(CommandError, "multipart"):
            call_command("check_challenge_updates")
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()
        self.assertEqual(row.get().status, Submission.CANCELLED)

    def test_completed_upload_can_wait_for_renewal_without_holding_teardown(
        self,
    ):
        from jobs.admission import accept_multipart
        from jobs.models import Submission
        from participants.models import ParticipantTeam

        now = timezone.now()
        challenge = self.worker_update()
        team = ParticipantTeam.objects.create(
            team_name="Team", created_by=self.user
        )
        phase = ChallengePhase.objects.create(
            challenge=challenge,
            name="Run",
            codename="run",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
        )
        row = Submission.objects.create(
            challenge_phase=phase, participant_team=team, created_by=self.user
        )
        rows = Submission.objects.filter(pk=row.pk)
        rows.update(
            status=Submission.SUBMITTING,
            multipart_completed_at=now - timedelta(days=2),
            multipart_expires_at=now - timedelta(minutes=1),
        )
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()
        self.assertEqual(rows.get().status, Submission.SUBMITTING)
        Challenge.objects.filter(pk=challenge.pk).update(
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
        )
        accepted = accept_multipart(rows.get())
        self.assertEqual(rows.get().scoring_publish_pending_since, accepted)
        self.assertEqual(rows.get().status, Submission.SUBMITTED)

    def test_renewal_cannot_turn_into_teardown_after_skipping_the_drain_check(
        self,
    ):
        challenge = self.worker_update(workers=0, expired=False)
        from jobs import challenge_updates
        from jobs.models import Submission
        from participants.models import ParticipantTeam

        phase = ChallengePhase.objects.create(
            challenge=challenge, name="Run", codename="run"
        )
        team = ParticipantTeam.objects.create(
            team_name="Scoring", created_by=self.user
        )
        entry = Submission.objects.create(
            challenge_phase=phase, participant_team=team, created_by=self.user
        )
        rows = Submission.objects.filter(pk=entry.pk)
        rows.update(status=Submission.RUNNING)
        self.ecs.update_service.return_value = self.success
        apply = challenge_updates.apply_change

        def after_deadline(*args, **kwargs):
            clock.return_value = challenge.end_date + timedelta(seconds=1)
            return apply(*args, **kwargs)

        with patch(
            "jobs.challenge_updates.timezone.now", return_value=timezone.now()
        ) as clock:
            with patch.object(
                challenge_updates, "apply_change", side_effect=after_deadline
            ):
                self.deliver(pending=True)
            self.reschedule.assert_called_once()
            self.deliver(pending=True)
            self.ecs.delete_service.assert_not_called()
            rows.update(status=Submission.FINISHED)
            self.deliver(pending=False)
            self.ecs.delete_service.assert_called_once()

    def prepare_restart(self, workers):
        challenge = self.worker_update(workers=workers, expired=False)
        self.pending.operation = "restart"
        self.pending.save(update_fields=["operation"])
        self.ecs.register_task_definition.return_value = {
            **self.success,
            "taskDefinition": {"taskDefinitionArn": "replacement"},
        }
        self.mock_call(
            "challenges.aws_utils.build_task_definition_dict",
            return_value=({}, None),
        )
        return Challenge.objects.filter(pk=challenge.pk)

    def test_restart_updates_a_stopped_service_without_starting_it(self):
        from challenges.aws_utils import start_workers

        rows = self.prepare_restart(0)
        self.ecs.register_task_definition.side_effect = [
            {**self.success, "taskDefinition": {"taskDefinitionArn": "first"}},
            {
                **self.success,
                "taskDefinition": {"taskDefinitionArn": "replacement"},
            },
        ]

        def change(**kwargs):
            if kwargs.get("taskDefinition") == "first":
                return {"ResponseMetadata": {"HTTPStatusCode": 503}}
            if "taskDefinition" in kwargs:
                self.active["services"][0]["taskDefinition"] = kwargs[
                    "taskDefinition"
                ]
            return self.success

        self.ecs.update_service.side_effect = change
        self.deliver(pending=True)
        self.deliver(pending=False)
        self.assertEqual(
            [
                call.kwargs["desiredCount"]
                for call in self.ecs.update_service.call_args_list
            ],
            [0, 0],
        )
        update = self.ecs.update_service.call_args.kwargs
        self.assertEqual(update["taskDefinition"], "replacement")
        self.assertEqual(update["desiredCount"], 0)
        self.assertEqual(rows.get().workers, 0)
        self.ecs.create_service.assert_not_called()
        result = start_workers([rows.get()])
        self.assertEqual(
            self.ecs.update_service.call_args.kwargs["desiredCount"], 1
        )
        self.assertEqual(result["count"], 1)
        self.assertEqual(rows.get().workers, 1)
        self.assertEqual(rows.get().task_def_arn, "replacement")

    def test_restart_keeps_a_worker_error_reported_by_the_new_task(self):
        rows = self.prepare_restart(1)
        rows.update(evaluation_module_error="previous")

        def report(**kwargs):
            rows.update(evaluation_module_error="new diagnostic")
            return self.success

        self.ecs.update_service.side_effect = report
        self.deliver(pending=False)
        self.assertEqual(rows.get().evaluation_module_error, "new diagnostic")

    def test_repeated_diagnostic_survives_an_inflight_restart(self):
        rows = self.prepare_restart(1)
        rows.update(evaluation_module_error="same diagnostic")
        url = reverse(
            "challenges:update_evaluation_module_error",
            kwargs={"challenge_pk": rows.get().pk},
        )
        results = []

        def report(**kwargs):
            with patch(
                "challenges.views._authenticate_lambda_request",
                return_value=None,
            ):
                results.append(
                    APIClient()
                    .patch(
                        url,
                        {"evaluation_module_error": "same diagnostic"},
                        format="json",
                    )
                    .status_code
                )
            return self.success

        self.ecs.update_service.side_effect = report
        self.deliver(pending=False)
        self.assertEqual(results, [200])
        self.assertEqual(rows.get().evaluation_module_error, "same diagnostic")

    def test_diagnostic_callback_cannot_revert_a_renewal(self):
        challenge = self.worker_update()
        renewed = timezone.now() + timedelta(days=3)
        url = reverse(
            "challenges:update_evaluation_module_error",
            kwargs={"challenge_pk": challenge.pk},
        )

        def renew(message):
            Challenge.objects.filter(pk=challenge.pk).update(end_date=renewed)
            return message

        with patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ), patch("challenges.views.WorkerLogRedactor", return_value=renew):
            response = APIClient().patch(
                url, {"evaluation_module_error": "diagnostic"}, format="json"
            )
        self.assertEqual(response.status_code, 200)
        challenge.refresh_from_db()
        self.assertEqual(challenge.evaluation_module_error, "diagnostic")
        self.assertEqual(challenge.end_date, renewed)

    def scale_replacement_with_timeout(self):
        from challenges.aws_utils import scale_workers

        challenge = self.worker_update(workers=1, expired=False)
        rows = Challenge.objects.filter(pk=challenge.pk)
        rows.update(max_ecs_workers=1)
        self.ecs.update_service.side_effect = [
            ClientError(
                {
                    "Error": {"Code": "ServiceNotFoundException"},
                    "ResponseMetadata": {"HTTPStatusCode": 400},
                },
                "UpdateService",
            ),
            ReadTimeoutError(endpoint_url="https://ecs.invalid"),
        ]
        with patch.object(apply_pending_challenge_update, "delay") as dispatch:
            result = scale_workers([rows.get()], 2)
        self.ecs.create_service.assert_called_once()
        self.assertEqual(rows.get().max_ecs_workers, 2)
        self.assertEqual(self.scaling.call_count, 2)
        return result, rows.get(), dispatch

    def test_scale_timeout_accepts_only_verified_capacity(self):
        self.active["services"][0].update(desiredCount=2)
        result, worker, dispatch = self.scale_replacement_with_timeout()
        self.assertEqual(result, {"count": 1, "failures": []})
        self.assertEqual(worker.workers, 2)
        dispatch.assert_not_called()

    def test_scale_timeout_keeps_unconfirmed_capacity_pending(self):
        self.active["services"][0].update(
            desiredCount=2, taskDefinition="other"
        )
        result, worker, dispatch = self.scale_replacement_with_timeout()
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["failures"][0]["challenge_pk"], worker.pk)
        self.assertNotIn("ecs.invalid", str(result))
        self.assertEqual(worker.workers, 1)
        scale = PendingChallengeUpdate.objects.get(operation="scale")
        dispatch.assert_called_once_with(scale.pk)
        apply_pending_challenge_update(scale.pk)
        self.assertTrue(
            PendingChallengeUpdate.objects.filter(pk=scale.pk).exists()
        )

    def test_scale_timeout_with_wrong_count_restores_previous_ceiling(self):
        self.active["services"][0].update(desiredCount=1)
        result, worker, dispatch = self.scale_replacement_with_timeout()
        self.assertEqual(result["count"], 0)
        self.assertEqual(worker.workers, 1)
        scale = PendingChallengeUpdate.objects.get(operation="scale")
        dispatch.assert_called_once_with(scale.pk)
        self.pending = scale
        self.deliver(pending=True)
        PendingChallengeUpdate.objects.filter(pk=scale.pk).update(
            requested_at=timezone.now() - timedelta(minutes=6)
        )
        self.scaling.side_effect = [False, True]
        self.deliver(pending=True)
        worker.refresh_from_db()
        self.assertEqual(worker.max_ecs_workers, 2)
        self.deliver(pending=False)
        worker.refresh_from_db()
        self.assertEqual(worker.max_ecs_workers, 1)
        self.assertEqual(worker.workers, 1)
        self.assertEqual(self.scaling.call_args.args[0].max_ecs_workers, 1)

    def test_scale_timeout_can_confirm_the_requested_count_later(self):
        result, worker, dispatch = self.scale_replacement_with_timeout()
        self.assertEqual(result["count"], 0)
        self.pending = PendingChallengeUpdate.objects.get(operation="scale")
        self.active["services"][0].update(desiredCount=2)
        self.deliver(pending=False)
        worker.refresh_from_db()
        self.assertEqual(worker.workers, 2)
        self.assertEqual(worker.max_ecs_workers, 2)
        self.assertEqual(self.scaling.call_count, 2)

    def test_old_scale_timeout_does_not_undo_a_newer_ceiling(self):
        _, worker, _ = self.scale_replacement_with_timeout()
        self.pending = PendingChallengeUpdate.objects.get(operation="scale")
        Challenge.objects.filter(pk=worker.pk).update(
            workers=3, max_ecs_workers=3
        )
        self.deliver(pending=False)
        worker.refresh_from_db()
        self.assertEqual((worker.workers, worker.max_ecs_workers), (3, 3))
        self.assertEqual(self.scaling.call_count, 2)

    def test_recreated_service_keeps_the_requested_scaling_limit(self):
        from challenges.aws_utils import scale_workers

        challenge = self.worker_update(workers=1, expired=False)
        rows = Challenge.objects.filter(pk=challenge.pk)
        rows.update(max_ecs_workers=1)
        ceilings = []

        def record_ceiling(current):
            ceilings.append(current.max_ecs_workers)
            return True

        self.scaling.side_effect = record_ceiling
        self.ecs.update_service.side_effect = [
            ClientError(
                {
                    "Error": {"Code": "ServiceNotFoundException"},
                    "ResponseMetadata": {"HTTPStatusCode": 400},
                },
                "UpdateService",
            ),
            self.success,
        ]
        result = scale_workers([rows.get()], num_of_tasks=2)
        self.assertEqual(result, {"count": 1, "failures": []})
        self.ecs.create_service.assert_called_once()
        self.assertEqual(ceilings, [2, 2])
        self.assertEqual(rows.get().max_ecs_workers, 2)
        self.assertEqual(rows.get().workers, 2)

    def test_failed_recreation_restores_a_nullable_scaling_limit(self):
        from challenges.aws_utils import scale_workers

        challenge = self.worker_update(workers=1, expired=False)
        rows = Challenge.objects.filter(pk=challenge.pk)
        rows.update(max_ecs_workers=None)
        self.ecs.update_service.side_effect = ClientError(
            {
                "Error": {"Code": "ServiceNotFoundException"},
                "ResponseMetadata": {"HTTPStatusCode": 400},
            },
            "UpdateService",
        )
        observed = []

        def fail_create(**kwargs):
            observed.append(rows.get().max_ecs_workers)
            return {
                "ResponseMetadata": {"HTTPStatusCode": 503},
                "Error": "Unavailable",
            }

        self.ecs.create_service.side_effect = fail_create
        self.assertEqual(scale_workers([rows.get()], 2)["count"], 0)
        self.assertEqual(observed, [2])
        self.assertIsNone(rows.get().max_ecs_workers)
        self.assertIsNone(rows.get().workers)

    @skipUnless(connection.vendor == "postgresql", "PostgreSQL session locks")
    def test_manual_refresh_cannot_register_while_restart_owns_the_worker(
        self,
    ):
        from challenges.aws_utils import (
            refresh_task_definition_for_challenge,
            restart_workers,
            scale_workers,
        )
        from challenges.worker_changes import worker_change

        rows = self.prepare_restart(1)

        def manual():
            try:
                self.assertEqual(restart_workers([rows.get()])["count"], 0)
                self.assertEqual(scale_workers([rows.get()], 2)["count"], 0)
                result = refresh_task_definition_for_challenge(
                    rows.get(), force_redeploy=False
                )
                self.assertEqual(
                    result["ResponseMetadata"]["HTTPStatusCode"], 409
                )
            finally:
                connection.close()

        with worker_change(rows.get().pk) as acquired:
            self.assertTrue(acquired)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(manual).result(timeout=10)
        self.assertEqual(rows.get().task_def_arn, "current")
        self.scaling.assert_not_called()
        self.ecs.register_task_definition.assert_not_called()
        self.ecs.deregister_task_definition.assert_not_called()
        self.ecs.update_service.assert_not_called()

    @skipUnless(connection.vendor == "postgresql", "PostgreSQL row locks")
    def test_admin_restart_releases_rows_during_ecs_and_keeps_new_edits(self):
        from jobs.challenge_updates import request_update

        challenge = self.worker_update(workers=1, expired=False)
        self.pending.delete()
        Challenge.objects.filter(pk=challenge.pk).update(
            evaluation_module_error="previous"
        )
        calls = []

        def edit_during_restart():
            try:
                with transaction.atomic():
                    current = Challenge.objects.select_for_update(
                        nowait=True
                    ).get(pk=challenge.pk)
                    PendingChallengeUpdate.objects.select_for_update(
                        nowait=True
                    ).get(pk=self.pending.pk)
                    current.title = "Committed during restart"
                    current.save(update_fields=["title"])
                    request_update(current.pk, "restart")
                # A duplicate delivery cannot issue a second ECS change.
                apply_pending_challenge_update(self.pending.pk)
                from challenges.aws_utils import stop_workers

                stopped = stop_workers([current])
                self.assertEqual(stopped["count"], 0)
                self.assertEqual(len(stopped["failures"]), 1)
            finally:
                connection.close()

        def register(**kwargs):
            calls.append(("register", connection.in_atomic_block))
            if len(calls) == 1:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(edit_during_restart).result(timeout=10)
            return {
                **self.success,
                "taskDefinition": {"taskDefinitionArn": f"next-{len(calls)}"},
            }

        def record(step):
            def request(**kwargs):
                calls.append((step, connection.in_atomic_block))
                return self.success

            return request

        self.ecs.register_task_definition.side_effect = register
        self.ecs.deregister_task_definition.side_effect = record("retire")
        self.ecs.update_service.side_effect = record("update")
        self.mock_call(
            "challenges.aws_utils.build_task_definition_dict",
            return_value=({}, None),
        )
        with TemporaryDirectory() as media, self.settings(
            MEDIA_ROOT=media, DEBUG=False
        ), patch.object(apply_pending_challenge_update, "delay") as dispatch:
            challenge = Challenge.objects.get(pk=challenge.pk)
            with transaction.atomic():
                challenge.evaluation_script = SimpleUploadedFile(
                    "script.zip", b"updated"
                )
                challenge.save(update_fields=["evaluation_script"])
                self.pending = PendingChallengeUpdate.objects.get(
                    challenge=challenge
                )
                dispatch.assert_not_called()
                self.assertFalse(calls)
            dispatch.assert_called_once_with(self.pending.pk)
            self.deliver(pending=True)
            expected = [
                ("register", False),
                ("retire", False),
                ("update", False),
            ]
            self.assertEqual(calls, expected)
            challenge.refresh_from_db()
            self.assertEqual(challenge.title, "Committed during restart")
            self.assertIsNone(challenge.evaluation_module_error)
            self.deliver(pending=False)
            self.assertEqual(calls, expected * 2)

    @patch("challenges.aws_utils.restart_workers")
    def test_restart_delivery_inside_a_transaction_waits_for_commit(
        self, restart
    ):
        self.worker_update(workers=1, expired=False)
        self.pending.operation = "restart"
        self.pending.save()
        with patch.object(apply_pending_challenge_update, "delay") as dispatch:
            with transaction.atomic():
                apply_pending_challenge_update(self.pending.pk)
                restart.assert_not_called()
                dispatch.assert_not_called()
            dispatch.assert_called_once_with(self.pending.pk)
        self.assertTrue(
            PendingChallengeUpdate.objects.filter(pk=self.pending.pk).exists()
        )

    @skipUnless(connection.vendor == "postgresql", "PostgreSQL worker locks")
    def test_teardown_waits_for_an_inflight_restart(self):
        from challenges.worker_changes import worker_change

        challenge = self.worker_update(workers=0)

        def attempt_teardown():
            try:
                apply_pending_challenge_update(self.pending.pk)
            finally:
                connection.close()

        with worker_change(challenge.pk) as acquired:
            self.assertTrue(acquired)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(attempt_teardown).result(timeout=10)
            self.ecs.delete_service.assert_not_called()
            self.assertTrue(
                PendingChallengeUpdate.objects.filter(
                    pk=self.pending.pk
                ).exists()
            )
        self.deliver(pending=False)
        self.ecs.delete_service.assert_called_once()

    def test_reenable_retries_deferred_edits(self):
        challenge = self.worker_update(workers=1, disabled=True, expired=False)
        self.pending.operation = "restart"
        self.pending.save()
        restart = self.mock_call(
            "challenges.aws_utils.restart_workers",
            return_value={"count": 1, "failures": []},
        )
        self.deliver(pending=True)
        restart.assert_not_called()
        Challenge.objects.filter(pk=challenge.pk).update(is_disabled=False)
        self.deliver(pending=False)
        restart.assert_called_once()

    @patch("challenges.aws_utils.restart_workers")
    def test_restart_requires_a_confirmed_success(self, restart):
        self.worker_update(workers=1, expired=False)
        self.pending.operation = "restart"
        self.pending.save()
        restart.side_effect = [
            None,
            {"count": 0, "failures": []},
            {"count": 1, "failures": ["unconfirmed"]},
            {"count": 1, "failures": []},
        ]
        for _ in range(3):
            self.deliver(pending=True)
        self.deliver(pending=False)

    def test_only_due_maintenance_can_request_cleanup(self):
        challenge = self.worker_update()
        url = reverse(
            "challenges:request_worker_cleanup",
            kwargs={"challenge_pk": challenge.pk},
        )
        self.pending.delete()
        api = APIClient()
        from uuid import uuid4

        with patch.dict("os.environ", LAMBDA_AUTH_TOKEN=str(uuid4())):
            self.assertEqual(api.post(url, {}).status_code, 401)
        with patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ), patch.object(apply_pending_challenge_update, "delay"):
            self.assertEqual(api.post(url, {}).status_code, 202)
            self.assertEqual(api.post(url, {}).status_code, 202)
            self.pending = PendingChallengeUpdate.objects.get()
            challenge.end_date = timezone.now() + timedelta(days=2)
            challenge.save(update_fields=["end_date"])
            self.assertEqual(api.post(url, {}).status_code, 200)
            self.deliver(pending=False)
            self.assertFalse(PendingChallengeUpdate.objects.exists())
            self.assertEqual(api.post(url, {}).status_code, 200)
            self.assertFalse(PendingChallengeUpdate.objects.exists())
        self.reschedule.assert_called_once()
        self.ecs.delete_service.assert_not_called()

    def test_rollback_requires_drained_worker_changes(self):
        from io import StringIO

        from django.core.management import CommandError, call_command

        self.worker_update()
        with self.assertRaisesRegex(CommandError, "pending"):
            call_command("check_challenge_updates")
        self.deliver(pending=False)
        call_command("check_challenge_updates", stdout=StringIO())

    def test_missing_owner_tags_never_change_existing_service_scaling(self):
        self.worker_update(workers=1, expired=False)
        self.active["services"][0]["tags"] = []
        self.deliver(pending=True)
        self.scaling.assert_not_called()
        self.reschedule.assert_not_called()

    def test_legacy_cleanup_cannot_clear_new_worker_metadata(self):
        challenge = self.worker_update(workers=2, expired=False)
        url = reverse(
            "challenges:clear_challenge_worker_state",
            kwargs={"challenge_pk": challenge.pk},
        )
        with patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ):
            response = APIClient().post(url, {})
        self.assertEqual(response.status_code, 409)
        challenge.refresh_from_db()
        self.assertEqual(challenge.workers, 2)
        self.assertEqual(challenge.task_def_arn, "current")
        self.ecs.describe_services.assert_called_once()
