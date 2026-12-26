"""The files in deploy/website that start a web server."""

import importlib.util
import json
import re
import unittest
from pathlib import Path

import yaml

FOLDER = Path(__file__).resolve().parents[3] / "deploy" / "website"
DATABASE = {
    "host": "db.example",
    "port": 5432,
    "dbname": "evalai",
    "username": "web",
    "password": "p$ss#word",
}
APP = {"LAMBDA_AUTH_TOKEN": "lambda", "WORKER_RECOVERY_AUTH_TOKEN": "recovery"}
KEY = "k" * 64


def _load_runtime_env():
    spec = importlib.util.spec_from_file_location(
        "runtime_env", FOLDER / "runtime_env.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _secrets(database=None, key=KEY, app=None):
    return "\0".join(
        [
            json.dumps(DATABASE if database is None else database) + "\n",
            key + "\n",
            json.dumps(APP if app is None else app) + "\n",
        ]
    ).encode()


class _Loader(yaml.SafeLoader):
    """Reads !Ref, !Sub and !GetAtt as the text that follows them."""


def _follow(loader, suffix, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_Loader.add_multi_constructor("!", _follow)


def _template():
    return yaml.load((FOLDER / "server.yaml").read_text(), _Loader)


class TestRuntimeEnv(unittest.TestCase):
    def setUp(self):
        self.module = _load_runtime_env()

    def test_only_django_gets_the_recovery_token(self):
        shared, django = self.module.build(_secrets())

        self.assertIn("RDS_PASSWORD='p$ss#word'\n", shared)
        self.assertIn("RDS_PORT='5432'\n", shared)
        self.assertIn("SECRET_KEY='%s'\n" % KEY, shared)
        self.assertNotIn("RECOVERY", shared)
        self.assertEqual(django, "WORKER_RECOVERY_AUTH_TOKEN='recovery'\n")

    def test_unusable_secrets_are_refused_without_showing_them(self):
        cases = {
            "quote": _secrets(dict(DATABASE, password="hidden'")),
            "backslash": _secrets(dict(DATABASE, password="hidden\\")),
            "new line": _secrets(dict(DATABASE, password="hidden\nDEBUG=1")),
            "empty": _secrets(dict(DATABASE, password="")),
            "missing": _secrets(app={"LAMBDA_AUTH_TOKEN": "hidden"}),
            "unexpected": _secrets(app=dict(APP, DEBUG="hidden")),
            "short key": _secrets(key="hidden"),
            "spaces in the recovery token": _secrets(
                app=dict(APP, WORKER_RECOVERY_AUTH_TOKEN="hidden token")
            ),
            "null shared token": _secrets(
                app=dict(APP, LAMBDA_AUTH_TOKEN=None)
            ),
            "blank shared token": _secrets(
                app=dict(APP, LAMBDA_AUTH_TOKEN="  ")
            ),
            "one token for both": _secrets(
                app=dict.fromkeys(APP, "hidden-token")
            ),
            "failed read": _secrets().rsplit(b"\0", 1)[0],
        }
        for name, raw in cases.items():
            with self.subTest(name):
                with self.assertRaises(self.module.Unusable) as caught:
                    self.module.build(raw)
                self.assertNotIn("hidden", str(caught.exception))


class TestServerTemplate(unittest.TestCase):
    def setUp(self):
        self.template = _template()
        self.server = self.template["Resources"]["LaunchTemplate"][
            "Properties"
        ]["LaunchTemplateData"]
        self.user_data, _ = self.server["UserData"]["Fn::Base64"]

    def test_release_settings_cover_everything_compose_needs(self):
        release = self.user_data.split("<<'RELEASE'\n")[1].split("\nRELEASE")
        provided = {line.split("=")[0] for line in release[0].splitlines()}
        compose = (FOLDER / "compose.yml").read_text()

        needed = set(re.findall(r"\$\{([A-Z0-9_]+)", compose))
        self.assertTrue(needed)
        self.assertLessEqual(needed, provided)

    def test_public_files_can_come_from_cloudfront(self):
        compose = yaml.safe_load((FOLDER / "compose.yml").read_text())
        for service in ("django", "celery"):
            with self.subTest(service):
                self.assertEqual(
                    compose["services"][service]["environment"][
                        "AWS_S3_CUSTOM_DOMAIN"
                    ],
                    # A template from before MediaDomain leaves this empty.
                    "${MEDIA_DOMAIN-}",
                )
        self.assertRegex(
            self.user_data, r"(?m)^MEDIA_DOMAIN=\$\{MediaDomain\}$"
        )

        domain = self.template["Parameters"]["MediaDomain"]
        self.assertEqual(domain["Default"], "")
        for value, allowed in {
            "": True,
            "media.example.org": True,
            "https://media.example.org": False,
            "media.example.org/": False,
            "media": False,
        }.items():
            with self.subTest(value):
                self.assertEqual(
                    bool(re.search(domain["AllowedPattern"], value)), allowed
                )

    def test_staging_and_production_differ_only_in_name(self):
        self.assertEqual(
            self.template["Mappings"]["Site"],
            {
                "staging": {
                    "Host": "staging.eval.ai",
                    "Settings": "settings.staging",
                },
                "production": {
                    "Host": "eval.ai",
                    "Settings": "settings.prod",
                },
            },
        )
        # Nothing else may depend on which of the two it is.
        self.assertNotIn("Conditions", self.template)
        for name in (
            "server.yaml",
            "start-server.sh",
            "limit-containers.sh",
            "compose.yml",
        ):
            text = (FOLDER / name).read_text().split("\nResources:\n")[-1]
            code = "\n".join(
                line
                for line in text.splitlines()
                if not line.lstrip().startswith("#")
            )
            self.assertNotRegex(
                code, r"staging|production|(?<![/@])eval\.ai\b"
            )

    def test_start_scripts_choose_nothing_by_environment(self):
        # Each script falls back to smaller values on staging. compose.yml must
        # set every one of them.
        compose = yaml.safe_load((FOLDER / "compose.yml").read_text())
        for service in ("django", "celery"):
            script = FOLDER.parents[1] / (
                "docker/prod/%s/container-start.sh" % service
            )
            chosen = set(
                re.findall(r'if \[ -z "\$(\w+)" \]', script.read_text())
            )
            environment = compose["services"][service]["environment"]
            with self.subTest(service=service):
                self.assertTrue(chosen)
                self.assertLessEqual(chosen, set(environment))

    def test_containers_cannot_reach_secrets_manager(self):
        script = (FOLDER / "limit-containers.sh").read_text()
        (services,) = re.findall(r"^for service in (.+); do$", script, re.M)

        self.assertIn("sqs", services.split())
        self.assertNotIn("secretsmanager", services)

    def test_secrets_folder_exists_before_the_container_runtime(self):
        # containerd does not see folders added to /run after it starts.
        self.assertLess(
            self.user_data.index("/run/evalai"),
            self.user_data.index("containerd-rootless.sh"),
        )

    def test_start_files_are_copied_whole_and_belong_to_root(self):
        """nerdctl can cut off what a container prints, so nothing is piped."""
        start = self.user_data.index("evalai-ctl pull")
        steps = self.user_data[start:].replace("\\\n", " ")
        copy = re.search(r"^evalai-ctl run .*$", steps, re.M)

        self.assertNotIn("|", copy[0])
        self.assertIn("--volume /opt/evalai:/target ", copy[0])
        self.assertRegex(copy[0], r"-R /code/deploy/website/\. /target/$")
        self.assertLess(
            steps.index("chown -R root:root /opt/evalai"),
            steps.index("exec bash /opt/evalai/start-server.sh"),
        )
        self.assertLess(
            copy.end(), steps.index("chown -R root:root /opt/evalai")
        )

    def test_servers_can_open_only_https_connections(self):
        group = self.template["Resources"]["ServerGroup"]["Properties"]
        (rule,) = group["SecurityGroupEgress"]
        self.assertEqual(
            (rule["IpProtocol"], rule["FromPort"], rule["ToPort"]),
            ("tcp", 443, 443),
        )

    def _permissions(self):
        """Each permission's name, with the network condition it has."""
        policy = self.template["Resources"]["ServerPolicy"]["Properties"]
        return {
            statement["Sid"]: statement.get("Condition")
            for statement in policy["PolicyDocument"]["Statement"]
        }

    def test_only_signed_links_work_outside_the_network(self):
        private = {"StringEquals": {"aws:SourceVpc": "VpcId"}}
        # A request has one of the two, so both checks are needed.
        private_or_gateway = {
            "StringEqualsIfExists": {"aws:SourceVpc": "VpcId"},
            "IpAddressIfExists": {"aws:SourceIp": "GatewayAddresses"},
        }
        permissions = self._permissions()

        self.assertIsNone(permissions.pop("SignMediaLinks"))
        self.assertEqual(
            permissions["SendEmail"].pop("StringEquals"),
            {"ses:FromAddress": "team@eval.ai"},
        )
        for name, condition in permissions.items():
            with self.subTest(name):
                self.assertIn(condition, (private, private_or_gateway))

    def test_secrets_cannot_be_read_through_the_nat_gateway(self):
        # The containers share the server's role and can use the gateway.
        self.assertEqual(
            self._permissions()["ReadSecrets"],
            {"StringEquals": {"aws:SourceVpc": "VpcId"}},
        )

    def test_the_gateway_rule_accepts_single_addresses_only(self):
        parameter = self.template["Parameters"]["GatewayAddresses"]
        self.assertRegex("192.0.2.1/32", parameter["AllowedPattern"])
        self.assertNotRegex("0.0.0.0/0", parameter["AllowedPattern"])
        self.assertNotIn("Default", parameter)

    def test_a_failed_release_keeps_the_old_server(self):
        servers = self.template["Resources"]["Servers"]
        refresh = servers["UpdatePolicy"]["AutoScalingInstanceRefresh"]

        self.assertEqual(refresh["Preferences"]["MinHealthyPercentage"], 100)
        self.assertEqual(servers["Properties"]["HealthCheckType"], "ELB")
        policy = servers["Properties"]["MixedInstancesPolicy"]
        self.assertEqual(
            policy["LaunchTemplate"]["LaunchTemplateSpecification"]["Version"],
            "LaunchTemplate.LatestVersionNumber",
        )

    def test_every_size_and_price_has_its_settings(self):
        for name, parameter in (
            ("Size", "InstanceType"),
            ("Pricing", "ServerPricing"),
        ):
            with self.subTest(name):
                choices = self.template["Mappings"][name]
                self.assertEqual(
                    set(choices),
                    set(
                        self.template["Parameters"][parameter]["AllowedValues"]
                    ),
                )
                (_,) = {frozenset(values) for values in choices.values()}

    def test_the_default_server_is_what_compose_assumes(self):
        # A release may start with a template that does not set these yet.
        parameters = self.template["Parameters"]
        self.assertEqual(parameters["ServerPricing"]["Default"], "on-demand")
        size = self.template["Mappings"]["Size"][
            parameters["InstanceType"]["Default"]
        ]
        compose = (FOLDER / "compose.yml").read_text()
        assumed = dict(re.findall(r"\$\{([A-Z_]+):-(\w+)\}", compose))
        _, values = self.server["UserData"]["Fn::Base64"]
        for variable, default in assumed.items():
            with self.subTest(variable):
                (name,) = re.findall(
                    r"^%s=\$\{(\w+)\}$" % variable, self.user_data, re.M
                )
                self.assertEqual(values[name][0], "Size")
                self.assertEqual(size[values[name][2]], default)
        self.assertEqual(len(assumed), 4)

    def test_a_new_price_replaces_the_server(self):
        servers = self.template["Resources"]["Servers"]
        refresh = servers["UpdatePolicy"]["AutoScalingInstanceRefresh"]

        self.assertFalse(refresh["Preferences"]["SkipMatching"])

    def test_servers_are_private_and_need_metadata_tokens(self):
        (network,) = self.server["NetworkInterfaces"]
        self.assertFalse(network["AssociatePublicIpAddress"])
        self.assertEqual(
            self.server["MetadataOptions"]["HttpTokens"], "required"
        )
        (disk,) = self.server["BlockDeviceMappings"]
        self.assertTrue(disk["Ebs"]["Encrypted"])
        self.assertTrue(disk["Ebs"]["DeleteOnTermination"])


if __name__ == "__main__":
    unittest.main()
