"""The database step of a release, in deploy/website/prepare_database.py."""

import importlib.util
import sys
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import DEFAULT, call, patch

from challenges.models import (
    Challenge,
    PendingWorkerRollout,
    PendingWorkerStart,
    VerifiedWorker,
    WorkerDeployment,
    WorkerRecovery,
)
from django.contrib.auth.models import User
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from hosts.models import ChallengeHostTeam

SCRIPT = (
    Path(__file__).resolve().parents[3] / "deploy/website/prepare_database.py"
)
spec = importlib.util.spec_from_file_location("prepare_database", SCRIPT)
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)

WEB = "evalai_test_web"


class TestLogins(TestCase):
    """Runs the real grants. The test's transaction takes them back."""

    def setUp(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE ROLE " + WEB)

    def may(self, login, table, action, column=None):
        with connection.cursor() as cursor:
            if column:
                cursor.execute(
                    "SELECT has_column_privilege(%s, %s, %s, %s)",
                    [login, table, column, action],
                )
            else:
                cursor.execute(
                    "SELECT has_table_privilege(%s, %s, %s)",
                    [login, table, action],
                )
            return cursor.fetchone()[0]

    def test_the_website_can_use_rows_but_not_the_migration_record(self):
        with connection.cursor() as cursor:
            prepare.let_website_use_tables(cursor, WEB)
        for action in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            self.assertTrue(self.may(WEB, "challenge", action), action)
        self.assertFalse(self.may(WEB, "challenge", "TRUNCATE"))
        self.assertTrue(self.may(WEB, "django_migrations", "SELECT"))
        for action in ("INSERT", "UPDATE", "DELETE"):
            self.assertFalse(self.may(WEB, "django_migrations", action))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT has_sequence_privilege(%s, 'challenge_id_seq', 'USAGE'),"
                " has_sequence_privilege(%s, 'django_migrations_id_seq', 'USAGE')",
                [WEB, WEB],
            )
            self.assertEqual(cursor.fetchone(), (True, False))

    def test_stops_when_the_website_owns_the_tables(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_user")
            (owner,) = cursor.fetchone()
            cursor.execute('GRANT "%s" TO %s' % (owner, WEB))
            with self.assertRaises(SystemExit):
                prepare.let_website_use_tables(cursor, WEB)

    def test_workers_get_the_access_in_the_scoring_file(self):
        with connection.cursor() as cursor:
            prepare.let_workers_use_tables(cursor)
            # A release runs it on a database that has the login already.
            prepare.let_workers_use_tables(cursor)
        worker = "evalai_worker"
        self.assertTrue(self.may(worker, "submission", "SELECT"))
        self.assertTrue(self.may(worker, "submission", "UPDATE", "status"))
        self.assertFalse(self.may(worker, "submission", "UPDATE", "is_public"))
        self.assertTrue(self.may(worker, "leaderboard_data", "INSERT"))
        self.assertTrue(self.may(worker, "challenge", "SELECT", "title"))
        self.assertFalse(
            self.may(worker, "challenge", "SELECT", "aws_secret_access_key")
        )
        self.assertFalse(self.may(worker, "auth_user", "SELECT"))

    def test_forgets_workers_and_nothing_else(self):
        user = User.objects.create(username="host")
        team = ChallengeHostTeam.objects.create(
            team_name="Team", created_by=user
        )
        challenge = Challenge.objects.create(
            title="Kept",
            creator=team,
            start_date=timezone.now(),
            end_date=timezone.now(),
        )
        Challenge.objects.filter(pk=challenge.pk).update(
            workers=1, task_def_arn="arn:old", queue="kept-queue"
        )
        deployment = WorkerDeployment.objects.create(commit_id="a" * 40)
        records = {
            VerifiedWorker: {"deployment": deployment, "fingerprint": "old"},
            PendingWorkerRollout: {"commit_id": "a" * 40},
            PendingWorkerStart: {},
            WorkerRecovery: {
                "recovery_id": uuid.uuid4(),
                "source_task_def_arn": "arn:old",
                "expires_at": timezone.now() + timedelta(hours=1),
            },
        }
        for model, values in records.items():
            model.objects.create(challenge=challenge, **values)
        self.assertTrue(PendingWorkerRollout.blocks(challenge.pk))
        with connection.cursor() as cursor:
            prepare.forget_workers(cursor)
        for model in (*records, WorkerDeployment):
            self.assertFalse(model.objects.exists(), model)
        self.assertFalse(PendingWorkerRollout.blocks(challenge.pk))
        challenge.refresh_from_db()
        self.assertIsNone(challenge.workers)
        self.assertEqual(challenge.task_def_arn, "")
        self.assertEqual(challenge.queue, "kept-queue")
        self.assertEqual(challenge.title, "Kept")


class TestOrder(SimpleTestCase):
    SETTINGS = {
        "RDS_HOSTNAME": "db.example",
        "RDS_PORT": "5432",
        "RDS_DB_NAME": "evalai",
        "RDS_USERNAME": "owner",
        "RDS_PASSWORD": "password",
        "RDS_SSL_ROOT_CERT": "/certificates.pem",
    }

    def run_with(self, *arguments):
        with patch.dict("os.environ", self.SETTINGS), patch.object(
            sys, "argv", ["prepare_database.py", *arguments]
        ), patch.object(prepare, "manage") as manage, patch.object(
            prepare.psycopg2, "connect"
        ) as connect, patch.multiple(
            prepare,
            let_website_use_tables=DEFAULT,
            let_workers_use_tables=DEFAULT,
            forget_workers=DEFAULT,
        ) as steps:
            manage.side_effect = lambda *_: connect.assert_not_called()
            prepare.main()
        return manage, connect, steps

    def test_updates_the_tables_before_it_gives_access_to_them(self):
        manage, connect, steps = self.run_with("--web-login", WEB)
        self.assertEqual(
            manage.call_args_list,
            [
                call("migrate", "--noinput"),
                call("collectstatic", "--noinput", "--verbosity", "0"),
            ],
        )
        self.assertEqual(connect.call_args.kwargs["sslmode"], "verify-full")
        self.assertEqual(
            steps["let_website_use_tables"].call_args.args[1], WEB
        )
        steps["let_workers_use_tables"].assert_called_once()

    def test_forgets_workers_only_when_told(self):
        _, _, steps = self.run_with("--web-login", WEB)
        steps["forget_workers"].assert_not_called()
        _, _, steps = self.run_with("--web-login", WEB, "--forget-workers")
        steps["forget_workers"].assert_called_once()

    def test_the_backend_image_has_the_certificates_it_checks_with(self):
        docker = SCRIPT.parents[2] / "docker/prod"
        lines = set()
        for name in ("django", "worker_py3_7", "worker_py3_8", "worker_py3_9"):
            text = (docker / name / "Dockerfile").read_text()
            (line,) = [x for x in text.splitlines() if x.startswith("ADD --c")]
            self.assertIn("    /etc/evalai-rds-ca.pem\n", text)
            lines.add(line)
        self.assertEqual(len(lines), 1)
