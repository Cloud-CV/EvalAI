"""Validate the private launcher without contacting a registry or daemon."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUTS = {
    "AWS_ACCOUNT_ID": "111111111111",
    "STAGING_DB_HOST": "sample.abc123.us-east-1.rds.amazonaws.com",
    "STAGING_BACKEND_DIGEST": "sha256:" + "a" * 64,
    "STAGING_FRONTEND_DIGEST": "sha256:" + "b" * 64,
    "STAGING_CACHE_DIGEST": "sha256:" + "c" * 64,
}


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        client = self.directory / "nerdctl"
        client.write_text(
            "#!/bin/sh\n"
            'test -z "$SECRET_KEY$AWS_ACCESS_KEY_ID$COMPOSE_PROFILES" || exit 21\n'
            'echo "$@"\n'
        )
        client.chmod(0o700)

    def launch(self, *args, **overrides):
        return subprocess.run(
            ["bash", str(ROOT / "deploy.sh"), *args],
            cwd=self.directory,
            capture_output=True,
            text=True,
            timeout=10,
            env={
                "HOME": str(self.directory),
                "PATH": str(self.directory) + ":/usr/bin:/bin",
                "COMPOSE_PROFILES": "web,migration",
                "AWS_ACCESS_KEY_ID": "test",
                "SECRET_KEY": "test",
                **INPUTS,
                **overrides,
            },
        )

    def test_only_named_profiles_with_pinned_images(self):
        for args in ([], ["production"], ["plan", "--noinput"]):
            result = self.launch(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
        for invalid in (
            {"STAGING_BACKEND_DIGEST": "latest"},
            {"STAGING_FRONTEND_DIGEST": ""},
            {"STAGING_CACHE_DIGEST": "sha256:a"},
            {"AWS_ACCOUNT_ID": "not-an-account"},
            {"STAGING_DB_HOST": "localhost"},
        ):
            result = self.launch("web", **invalid)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)

    def test_browser_can_send_django_csrf_headers(self):
        proxy = (ROOT / "docker/proxy.conf").read_text()
        self.assertIn("add_header Referrer-Policy same-origin always;", proxy)
        for header, value in [
            ("Origin", "$http_origin"),
            ("Referer", "$http_referer"),
            ("X-CSRFToken", "$http_x_csrftoken"),
        ]:
            self.assertIn(f"proxy_set_header {header} {value};", proxy)

    @unittest.skipIf(os.geteuid() == 0, "requires a rootless operator")
    def test_plan_never_starts_web_or_downloads_other_images(self):
        plan = self.launch("plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn("--profile migration", plan.stdout)
        self.assertIn("run --rm --no-deps migrate", plan.stdout)
        self.assertNotIn("frontend", plan.stdout)
        self.assertNotIn("cache", plan.stdout)
        web = self.launch("web")
        self.assertEqual(web.returncode, 0, web.stderr)
        self.assertIn("--profile web", web.stdout)
        self.assertIn("up -d", web.stdout)
        self.assertNotIn("migrate", web.stdout)

    def test_profiles_keep_database_access_separate(self):
        # Prefer the real Compose renderer. The Django CI image only has
        # Compose v1, so check the merged YAML there without a Docker daemon.
        compose = shutil.which("docker-compose")
        if compose:
            version = subprocess.run(
                [compose, "version", "--short"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if version.returncode or version.stdout.lstrip("v").startswith(
                "1."
            ):
                compose = None
        for profile, expected in (
            ("web", {"django", "nodejs", "memcached"}),
            ("migration", {"migrate"}),
        ):
            with self.subTest(profile=profile):
                if compose:
                    result = subprocess.run(
                        [
                            compose,
                            "--env-file",
                            "/dev/null",
                            "-f",
                            str(ROOT / "compose.yml"),
                            "--profile",
                            profile,
                            "config",
                            "--format",
                            "json",
                        ],
                        env={
                            "HOME": str(self.directory),
                            "DOCKER_HOST": f"unix://{self.directory}/offline.sock",
                            **INPUTS,
                        },
                        cwd=self.directory,
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=10,
                    )
                    services = json.loads(result.stdout)["services"]
                else:
                    import yaml

                    config = yaml.safe_load((ROOT / "compose.yml").read_text())
                    services = {
                        name: spec
                        for name, spec in config["services"].items()
                        if profile in spec["profiles"]
                    }
                self.assertEqual(set(services), expected)
                for name, spec in services.items():
                    self.assertTrue(spec["read_only"])
                    self.assertEqual(spec["cap_drop"], ["ALL"])
                    self.assertEqual(spec["pull_policy"], "never")
                    self.assertNotIn("env_file", spec)
                    if name != "nodejs":
                        self.assertFalse(spec.get("ports"))
                    if name not in {"django", "migrate"}:
                        self.assertFalse(spec.get("volumes"))
                job = "web" if profile == "web" else "migrate"
                app = services["django" if job == "web" else "migrate"]
                self.assertEqual(app["environment"]["EVALAI_PROCESS"], job)
                self.assertEqual(
                    app["environment"]["DJANGO_SETTINGS_MODULE"],
                    "private_staging.settings",
                )
                self.assertEqual(
                    {vol["source"] for vol in app["volumes"]},
                    {"/etc/evalai/rds-ca.pem", "/run/evalai/staging/" + job},
                )
                self.assertTrue(
                    all(vol["read_only"] for vol in app["volumes"])
                )
                if job == "migrate":
                    self.assertEqual(
                        app["command"],
                        [
                            "python",
                            "manage.py",
                            "migrate",
                            "--plan",
                            "--noinput",
                        ],
                    )
                else:
                    (port,) = services["nodejs"]["ports"]
                    self.assertEqual(
                        port["host_ip"] if compose else port.split(":")[0],
                        "127.0.0.1",
                    )
