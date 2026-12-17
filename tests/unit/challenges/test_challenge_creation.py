from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import Mock, patch

from allauth.account.models import EmailAddress
from challenges.models import Challenge, ChallengeConfiguration
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from hosts.models import ChallengeHost, ChallengeHostTeam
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

    def upload(self, view, during_download, team_pk=None, **data):
        url = reverse(
            view, kwargs={"challenge_host_team_pk": team_pk or self.team_pk}
        )
        archive = (
            Path(settings.BASE_DIR)
            / "examples"
            / "example1"
            / "test_zip_file.zip"
        ).read_bytes()

        def download(*args, **kwargs):
            during_download()
            return Mock(status_code=200, content=archive)

        with TemporaryDirectory() as media, self.settings(
            MEDIA_ROOT=media
        ), patch("challenges.views.requests.get", side_effect=download), patch(
            "challenges.views.send_slack_notification"
        ):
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

    def leave_during_download(self):
        self.assertEqual(self.leave_team().status_code, 204)

    def test_zip_creation_rechecks_membership_after_download(self):
        response = self.upload(
            "challenges:create_challenge_using_zip_file",
            self.leave_during_download,
        )
        self.assertEqual(response.status_code, 401)

    def test_github_creation_rechecks_membership_after_download(self):
        response = self.upload(
            "challenges:create_or_update_github_challenge",
            self.leave_during_download,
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
                    lambda: self.fail("Unexpected download"),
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

    def test_github_update_does_not_reenable_a_challenge_disabled_during_download(
        self,
    ):
        challenge = self.existing_challenge()

        def disable():
            url = reverse(
                "challenges:disable_challenge",
                kwargs={"challenge_pk": challenge.pk},
            )
            self.assertEqual(self.client_for_host().post(url).status_code, 204)
            self.leave_during_download()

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
