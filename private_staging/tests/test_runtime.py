"""Synthetic-only checks. No account, Docker daemon, Django or AWS SDK needed."""

import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from private_staging import read_runtime as reader
from private_staging import runtime

ACCOUNT = "123456789012"
HOST = "test.example123.us-east-1.rds.amazonaws.com"
CANARY = "SYNTHETIC-ISOLATION-MARKER"


def fixture(job="web", env="staging", stack="runtime"):
    prefix = f"arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:evalai/{env}/{stack}/"
    spec = {
        "account": ACCOUNT,
        "environment": env,
        "process": job,
        "stack": stack,
        "database_host": HOST,
        "secrets": {
            name: prefix + name + "-AbC123" for name in runtime.PROCESSES[job]
        },
    }
    database = {
        "host": HOST,
        "username": f"evalai_{env}_{job}",
        "password": CANARY + "-db",
        "dbname": "synthetic",
        "port": 5432,
    }
    values = {"db-" + job: json.dumps(database)}
    if job == "web":
        values.update(
            {
                "django-signing": CANARY + "a" * 40,
                "jwt-signing": CANARY + "b" * 40,
            }
        )
    role = (
        "evalai-staging-web-reader"
        if job == "web"
        else "evalai-staging-runtime-migrate-reader"
    )
    identity = {
        "Account": ACCOUNT,
        "Arn": (
            f"arn:aws:sts::{ACCOUNT}:assumed-role/{role}/i-00000000000000000"
        ),
    }
    session = Mock()
    session.get_credentials.return_value = SimpleNamespace(method="iam-role")
    sts = Mock()
    sts.get_caller_identity.return_value = identity
    client = Mock()
    by_id = {arn: values[name] for name, arn in spec["secrets"].items()}

    def get_value(*, SecretId, VersionStage):
        if VersionStage != "AWSCURRENT":
            raise AssertionError("Wrong version requested")
        return {
            "ARN": SecretId,
            "VersionStages": ["AWSCURRENT"],
            "SecretString": by_id[SecretId],
        }

    client.get_secret_value.side_effect = get_value
    session.client.side_effect = lambda name, region_name: (
        {"sts": sts, "secretsmanager": client}[name]
        if region_name == "us-east-1"
        else None
    )
    return spec, session, client, identity, values


def environment(job="web"):
    return {
        "ENVIRONMENT": "staging",
        "DJANGO_SETTINGS_MODULE": "private_staging.settings",
        "EVALAI_PROCESS": job,
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_DEFAULT_REGION": "us-east-1",
        "EVALAI_DB_HOST": HOST,
    }


class ReaderTest(unittest.TestCase):
    def test_reader_refuses_ambient_credentials_or_arguments_before_host_access(
        self,
    ):
        for name in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SESSION_TOKEN",
            "AWS_PROFILE",
            "BOTO_CONFIG",
            "HTTPS_PROXY",
            "all_proxy",
            None,
        ):
            args = ["reader", CANARY] if name is None else ["reader"]
            env = {name: CANARY} if name else {}
            with self.subTest(name=name), patch.object(
                reader.sys, "argv", args
            ), patch.dict(os.environ, env, clear=True), patch.object(
                reader.os, "umask"
            ) as setup:
                with self.assertRaises(runtime.IsolationError) as error:
                    reader.run()
                setup.assert_not_called()
                self.assertNotIn(CANARY, str(error.exception))

    def test_host_gate_rejects_root_disk_swap_and_unsafe_mounts(self):
        secure = "rw,nosuid,nodev,noexec"
        for uid, filesystem, flags, swap, succeeds in (
            (1001, "tmpfs", secure, "", True),
            (0, "tmpfs", secure, "", False),
            (1001, "ext4", secure, "", False),
            (1001, "tmpfs", "rw,nosuid,nodev", "", False),
            (1001, "tmpfs", secure, "disk\n", False),
        ):
            with self.subTest(
                uid=uid, filesystem=filesystem, flags=flags, swap=swap
            ):
                line = (
                    f"12 11 0:1 / /run/evalai {flags} - {filesystem} none rw"
                )
                directory = SimpleNamespace(st_mode=0o042750, st_uid=1001)
                with patch.object(
                    Path, "resolve", return_value=reader.BASE
                ), patch.object(
                    reader.os, "geteuid", return_value=uid
                ), patch.object(
                    Path, "read_text", side_effect=[line, "header\n" + swap]
                ), patch.object(Path, "lstat", return_value=directory):
                    if succeeds:
                        self.assertEqual(
                            reader.check_host("staging"),
                            reader.BASE / "staging",
                        )
                    else:
                        with self.assertRaises(runtime.IsolationError):
                            reader.check_host("staging")

    def test_disk_mount_cannot_shadow_the_runtime_tmpfs(self):
        mounts = (
            "12 11 0:1 / /run/evalai rw,nosuid,nodev,noexec - tmpfs none rw\n"
            "13 12 8:1 / /run/evalai/staging rw - ext4 /dev/sda1 rw"
        )
        with patch.object(
            Path, "resolve", return_value=reader.BASE
        ), patch.object(reader.os, "geteuid", return_value=1001), patch.object(
            Path, "read_text", return_value=mounts
        ), self.assertRaisesRegex(runtime.IsolationError, "nested"):
            reader.check_host("staging")

    def test_only_required_current_versions_and_no_output(self):
        for job in ("web", "migrate"):
            with self.subTest(job=job):
                spec, session, client, _, values = fixture(job)
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(output):
                    actual = reader.read_current(spec, session)
                self.assertEqual(actual, values)
                self.assertFalse(output.getvalue())
                self.assertEqual(
                    client.get_secret_value.call_count,
                    3 if job == "web" else 1,
                )
                self.assertEqual(
                    {
                        c.kwargs["SecretId"]
                        for c in client.get_secret_value.call_args_list
                    },
                    set(spec["secrets"].values()),
                )

    def test_reject_other_environment_service_stack_account_region_and_master(
        self,
    ):
        for job in ("web", "migrate"):
            spec, session, client, _, _ = fixture(job)
            name = "db-" + job
            ref = spec["secrets"][name]
            for wrong in (
                ref.replace("staging", "production"),
                ref.replace(name, "db-migrate" if job == "web" else "db-web"),
                ref.replace("runtime", "other"),
                ref.replace(ACCOUNT, "111111111111"),
                ref.replace("us-east-1", "us-east-2"),
                ref.split(":secret:")[0] + ":secret:rds!db-1234-AbC123",
                ref + "*",
                name,
            ):
                attempt = copy.deepcopy(spec)
                attempt["secrets"][name] = wrong
                with self.assertRaises(runtime.IsolationError):
                    reader.read_current(attempt, session)
            session.get_credentials.assert_not_called()
            client.get_secret_value.assert_not_called()

    def test_wrong_iam_provider_or_identity_cannot_read_any_secret(self):
        for method in (
            "env",
            "shared-credentials-file",
            "assume-role",
            "container-role",
        ):
            spec, session, client, _, _ = fixture()
            session.get_credentials.return_value.method = method
            with self.assertRaises(runtime.IsolationError):
                reader.read_current(spec, session)
            session.client.assert_not_called()
            client.get_secret_value.assert_not_called()
        for old, new in (
            ("staging", "production"),
            ("web", "migrate"),
            ("-web-", "-runtime-web-"),
            (ACCOUNT, "000000000000"),
        ):
            spec, session, client, identity, _ = fixture()
            identity["Arn"] = identity["Arn"].replace(old, new)
            with self.assertRaises(runtime.IsolationError):
                reader.read_current(spec, session)
            client.get_secret_value.assert_not_called()

    def test_only_staging_runtime_records_can_be_used(self):
        for changes in ({"env": "production"}, {"stack": "test"}):
            spec, session, *_ = fixture(**changes)
            with self.assertRaises(runtime.IsolationError):
                reader.read_current(spec, session)
            session.get_credentials.assert_not_called()

    def test_wrong_response_cannot_be_published(self):
        for key, bad in (
            ("ARN", "unrelated"),
            ("VersionStages", ["AWSPREVIOUS"]),
        ):
            spec, session, client, _, _ = fixture()
            original = client.get_secret_value.side_effect
            client.get_secret_value.side_effect = lambda **kwargs: {
                **original(**kwargs),
                key: bad,
            }
            with self.assertRaises(runtime.IsolationError):
                reader.read_current(spec, session)

    def test_db_endpoint_master_and_cross_use_rejected(self):
        for job in ("web", "migrate"):
            *_, vals = fixture(job)
            key = "db-" + job
            for field, wrong in (
                ("host", "other.example123.us-east-1.rds.amazonaws.com"),
                ("username", "postgres"),
                ("unexpected", CANARY),
                ("port", 80),
                ("password", ""),
            ):
                db = {**json.loads(vals[key]), field: wrong}
                with self.assertRaises(runtime.IsolationError):
                    runtime.validate_values(
                        job, HOST, {**vals, key: json.dumps(db)}
                    )
            with self.assertRaises(runtime.IsolationError):
                runtime.validate_values(job, HOST, {**vals, "other": CANARY})

    def test_invalid_signing_keys_rejected(self):
        *_, values = fixture()
        for bad in ("", "small", CANARY + "a" * 40, "\n" + "z" * 60):
            with self.assertRaises(runtime.IsolationError):
                runtime.validate_values(
                    "web", HOST, {**values, "jwt-signing": bad}
                )

    def test_raw_environment_is_rejected_by_name_only(self):
        for key in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_PROFILE",
            "AWS_CONTAINER_CREDENTIALS_FULL_URI",
            "AWS_WEB_IDENTITY_TOKEN_FILE",
            "AWS_SHARED_CREDENTIALS_FILE",
            "AWS_SES_ACCESS_KEY_ID",
            "AWS_S3_ACCESS_KEY_ID",
            "AWS_ENDPOINT_URL",
            "CELERY_BROKER_URL",
            "CELERY_BROKER_WRITE_URL",
            "BROKER_URL",
            "RDS_PASSWORD",
            "JWT_SIGNING_KEY",
            "SECRET_KEY",
            "SENTRY_URL",
            "AUTH_TOKEN",
            "LAMBDA_AUTH_TOKEN",
            "WORKER_RECOVERY_AUTH_TOKEN",
            "EMAIL_HOST_PASSWORD",
        ):
            with self.subTest(key=key), self.assertRaises(
                runtime.IsolationError
            ) as err:
                runtime.validate_environment({**environment(), key: CANARY})
            self.assertNotIn(CANARY, str(err.exception))
        for key, wrong in (
            ("AWS_EC2_METADATA_DISABLED", "false"),
            ("EVALAI_PROCESS", "worker"),
            ("DJANGO_SETTINGS_MODULE", "settings.staging"),
            ("ENVIRONMENT", "production"),
        ):
            with self.assertRaises(runtime.IsolationError):
                runtime.validate_environment({**environment(), key: wrong})

    def test_private_mount_loads_once_and_cannot_be_overwritten(self):
        for job in ("web", "migrate"):
            spec, session, _, _, values = fixture(job)
            with tempfile.TemporaryDirectory() as folder:
                parent = Path(folder)
                reader.publish(
                    parent, spec, reader.read_current(spec, session)
                )
                with self.assertRaises(FileExistsError):
                    reader.publish(parent, spec, values)
                files = parent / job
                with patch.object(runtime, "RUNTIME", files), patch.dict(
                    os.environ, environment(job), clear=True
                ):
                    db, first, second = runtime.read_service()
                    self.assertEqual(db["username"], f"evalai_staging_{job}")
                    self.assertNotEqual(first, second)
                    if job == "web":
                        self.assertEqual(first, values["django-signing"])
                        self.assertEqual(second, values["jwt-signing"])
                    else:
                        self.assertNotEqual(first, runtime.read_service()[1])
                        self.assertFalse((files / "jwt-signing").exists())
                    with patch.dict(
                        os.environ,
                        {**environment(job), "ENVIRONMENT": "production"},
                        clear=True,
                    ):
                        with self.assertRaises(runtime.IsolationError):
                            runtime.read_service()

    def test_wrong_file_type_mode_missing_or_extra_fail_closed(self):
        for mode in ("symlink", "public", "missing", "extra", "corrupt"):
            spec, _, _, _, values = fixture()
            with tempfile.TemporaryDirectory() as folder:
                parent = Path(folder)
                reader.publish(parent, spec, values)
                files = parent / "web"
                target = files / "db-web"
                if mode == "symlink":
                    target.rename(parent / "untrusted")
                    target.symlink_to(parent / "untrusted")
                if mode == "public":
                    target.chmod(0o644)
                if mode == "missing":
                    target.rename(parent / "aside")
                if mode == "extra":
                    (files / "extra").write_text(CANARY)
                if mode == "corrupt":
                    target.chmod(0o600)
                    target.write_text(CANARY)
                    target.chmod(0o400)
                with patch.object(runtime, "RUNTIME", files), patch.dict(
                    os.environ, environment(), clear=True
                ):
                    with self.assertRaises(runtime.IsolationError) as err:
                        runtime.read_service()
                    self.assertNotIn(CANARY, str(err.exception))


if __name__ == "__main__":
    unittest.main()
