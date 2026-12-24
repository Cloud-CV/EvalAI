"""Validate the private launcher without contacting a registry or daemon."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from private_staging.check_network import isolated_backend

ROOT = Path(__file__).resolve().parents[1]
BACKEND = "evalai-staging_backend"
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
        self.network_file = self.directory / "network.json"
        self.bridge = {"type": "bridge", "ipam": {"type": "host-local"}}
        self.network = {
            "name": BACKEND,
            "plugins": [
                self.bridge,
                {"type": "firewall", "ingressPolicy": "same-bridge"},
                {"type": "tuning"},
            ],
        }
        self.write_network()
        client = self.directory / "nerdctl"
        client.write_text(
            "#!/bin/sh\n"
            'test -z "$SECRET_KEY$AWS_ACCESS_KEY_ID$COMPOSE_PROFILES" || exit 21\n'
            'if [ "$3 $4" = "network inspect" ]; then\n'
            '  test "$5" = "--mode=native" && test "$6" = "evalai-staging_backend" || exit 22\n'
            '  cat "$HOME/network.json" || exit 23\n'
            "  exit 0\n"
            "fi\n"
            'echo "$@"\n'
        )
        client.chmod(0o700)

    def write_network(self):
        self.network_file.write_text(json.dumps([{"CNI": self.network}]))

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

    def test_only_the_expected_internal_bridge_is_accepted(self):
        record = {"CNI": self.network}
        self.assertTrue(isolated_backend([record]))
        for bad in ([], [{}], [record, record], [{"Internal": True}]):
            self.assertFalse(isolated_backend(bad))
        self.network["name"] = "different-bridge"
        self.assertFalse(isolated_backend([record]))
        self.network["name"] = BACKEND
        self.network["plugins"].insert(1, {"type": "portmap"})
        self.assertFalse(isolated_backend([record]))

    @unittest.skipIf(os.geteuid() == 0, "requires a rootless operator")
    def test_web_refuses_missing_or_routable_backend(self):
        self.network_file.unlink()
        self.assertEqual(self.launch("plan").returncode, 0)
        missing = self.launch("web")
        self.assertNotEqual(missing.returncode, 0)
        self.assertNotIn("up -d", missing.stdout)
        for field, value in [
            ("isGateway", True),
            ("ipMasq", True),
            ("ipam", {"type": "host-local", "routes": [{"dst": "0.0.0.0/0"}]}),
        ]:
            with self.subTest(field=field):
                self.network["plugins"][0] = {**self.bridge, field: value}
                self.write_network()
                result = self.launch("web")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("up -d", result.stdout)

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
                    config = json.loads(result.stdout)
                    services = config["services"]
                else:
                    import yaml

                    config = yaml.safe_load((ROOT / "compose.yml").read_text())
                    services = {
                        name: spec
                        for name, spec in config["services"].items()
                        if profile in spec["profiles"]
                    }
                self.assertEqual(set(services), expected)
                if profile == "web":
                    backend = config["networks"]["backend"]
                    self.assertEqual(backend["name"], BACKEND)
                    self.assertIs(backend["external"], True)
                    self.assertEqual(
                        set(services["django"]["networks"]),
                        {"backend", "web-db"},
                    )
                    for peer in ("memcached", "nodejs"):
                        self.assertEqual(
                            set(services[peer]["networks"]), {"backend"}
                        )
                else:
                    self.assertEqual(
                        set(services["migrate"]["networks"]), {"migration-db"}
                    )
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
