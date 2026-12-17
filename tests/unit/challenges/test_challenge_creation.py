from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import Mock, patch

from allauth.account.models import EmailAddress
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
        challenge.save(update_fields=["github_repository"])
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
