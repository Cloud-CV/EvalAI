from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import Mock, patch

from allauth.account.models import EmailAddress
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

    def upload_after_leaving(self, view, **data):
        url = reverse(view, kwargs={"challenge_host_team_pk": self.team_pk})
        archive = (
            Path(settings.BASE_DIR)
            / "examples"
            / "example1"
            / "test_zip_file.zip"
        ).read_bytes()

        def download(*args, **kwargs):
            self.assertEqual(self.leave_team().status_code, 204)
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

    def test_zip_creation_rechecks_membership_after_download(self):
        response = self.upload_after_leaving(
            "challenges:create_challenge_using_zip_file"
        )
        self.assertEqual(response.status_code, 401)

    def test_github_creation_rechecks_membership_after_download(self):
        response = self.upload_after_leaving(
            "challenges:create_or_update_github_challenge",
            GITHUB_REPOSITORY="https://github.com/example/benchmark",
        )
        self.assertEqual(response.status_code, 401)
