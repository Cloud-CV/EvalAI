"""The AWS templates in deploy/staging that turn staging on and off."""

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml
from django.test import SimpleTestCase

DEPLOY = Path(__file__).resolve().parents[3] / "deploy"


class _Loader(yaml.SafeLoader):
    """Reads CloudFormation's short functions, such as !Ref, as plain values."""


def _function(loader, suffix, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_Loader.add_multi_constructor("!", _function)


def load(name):
    return yaml.load((DEPLOY / name).read_text(), _Loader)


def workflows(definition):
    """The definition, and the smaller ones inside its Map and Parallel states."""
    yield definition
    for state in definition["States"].values():
        inner = state.get("Branches", [])
        if "ItemProcessor" in state:
            inner = [state["ItemProcessor"]]
        for each in inner:
            yield from workflows(each)


def next_states(state):
    for part in [state, *state.get("Choices", []), *state.get("Catch", [])]:
        if "Next" in part:
            yield part["Next"]
    if "Default" in state:
        yield state["Default"]


class TestStagingSite(SimpleTestCase):
    def test_nothing_exists_while_staging_is_off(self):
        template = load("staging/site.yaml")
        for name, resource in template["Resources"].items():
            self.assertIn(
                resource.get("Condition"),
                ("Running", "RunningWithAdmin"),
                name,
            )
        self.assertEqual(
            template["Conditions"]["Running"], ["State", "running"]
        )
        self.assertEqual(
            template["Conditions"]["RunningWithAdmin"][0], "Running"
        )
        self.assertEqual(template["Parameters"]["State"]["Default"], "stopped")

    def test_the_database_is_a_copy_that_leaves_nothing_behind(self):
        database = load("staging/site.yaml")["Resources"]["Database"]
        self.assertEqual(database["DeletionPolicy"], "Delete")
        self.assertEqual(
            database["Properties"]["DBSnapshotIdentifier"], "DatabaseSnapshot"
        )
        self.assertNotIn("DeletionProtection", database["Properties"])

    def test_django_starts_with_the_settings_of_the_database_job(self):
        job = load("staging/site.yaml")["Resources"]["DatabaseJob"]
        (container,) = job["Properties"]["ContainerDefinitions"]
        environment = {
            each["Name"]: str(each["Value"])
            for each in container["Environment"]
        }
        # These two come from AWS: a number, and a file in the image.
        environment.update(RDS_PORT="5432", RDS_SSL_ROOT_CERT=__file__)
        started = subprocess.run(
            [sys.executable, "manage.py", "check", "--tag", "database"],
            cwd=DEPLOY.parent,
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(started.returncode, 0, started.stderr[-2000:])

    def test_admin_pages_are_closed_before_the_site_opens(self):
        resources = load("staging/site.yaml")["Resources"]
        self.assertEqual(resources["Website"]["DependsOn"], "NoAdmin")
        priority = {
            name: resources[name]["Properties"]["Priority"]
            for name in ("AdminForOneAddress", "NoAdmin", "Website")
        }
        self.assertLess(priority["AdminForOneAddress"], priority["NoAdmin"])
        self.assertLess(priority["NoAdmin"], priority["Website"])
        closed = resources["NoAdmin"]["Properties"]["Actions"]
        self.assertEqual([a["Type"] for a in closed], ["fixed-response"])


class TestStagingSwitch(SimpleTestCase):
    def setUp(self):
        self.template = load("staging/switch.yaml")
        self.resources = self.template["Resources"]
        self.switch = self.definition("Switch")

    def definition(self, name):
        return self.resources[name]["Properties"]["Definition"]

    def test_costs_nothing_by_the_hour(self):
        self.assertEqual(
            {resource["Type"] for resource in self.resources.values()},
            {
                "AWS::CloudWatch::Alarm",
                "AWS::IAM::Role",
                "AWS::Logs::LogGroup",
                "AWS::Scheduler::Schedule",
                "AWS::StepFunctions::StateMachine",
            },
        )

    def test_every_step_leads_somewhere(self):
        for name in ("SetStack", "Switch"):
            for workflow in workflows(self.definition(name)):
                targets = {workflow["StartAt"]}
                for state in workflow["States"].values():
                    targets.update(next_states(state))
                self.assertEqual(targets, set(workflow["States"]), name)

    def test_every_value_it_uses_is_filled_in(self):
        for name in ("SetStack", "Switch"):
            used = re.findall(
                r"\$\{(\w+)\}", json.dumps(self.definition(name))
            )
            given = self.resources[name]["Properties"][
                "DefinitionSubstitutions"
            ]
            self.assertEqual(set(used), set(given), name)

    def test_the_off_time_is_set_before_anything_changes(self):
        states = self.switch["States"]
        self.assertEqual(states["StopOlderRuns"]["Next"], "Begin")
        self.assertEqual(states["Begin"]["Next"], "SetOffTime")
        self.assertEqual(states["Begin"]["Assign"]["then"], "begin")
        begin = states["AfterOffTime"]["Choices"][0]
        self.assertIn("'begin'", begin["Condition"])
        # Everything that creates or deletes comes after this one.
        self.assertEqual(begin["Next"], "StopServer")
        for name, state in states.items():
            if "StopServer" in next_states(state):
                self.assertEqual(name, "AfterOffTime")

    def test_it_turns_off_after_half_an_hour_even_when_it_failed(self):
        state = self.switch["States"]["TurnOn"]
        (catch,) = state["Catch"]
        self.assertEqual(catch["ErrorEquals"], ["States.ALL"])
        for outcome in (state, catch):
            self.assertEqual(outcome["Next"], "SetOffTime")
            self.assertEqual(
                outcome["Assign"]["offAt"], "{% $millis() + 30 * 60000 %}"
            )

    def test_the_timer_turns_staging_off(self):
        timer = self.resources["Timer"]["Properties"]
        moved = self.switch["States"]["SetOffTime"]["Arguments"]
        self.assertEqual(timer["Name"], moved["Name"])
        self.assertEqual(timer["Target"]["Input"], moved["Target"]["Input"])
        turn = json.loads(timer["Target"]["Input"])["turn"]
        used = self.switch["States"]["Which"]["Choices"][0]["Condition"]
        self.assertIn(f"'{turn}'", used)

    def test_someone_is_told_when_it_fails_or_hangs(self):
        metrics = {
            alarm["Properties"]["MetricName"]
            for alarm in self.resources.values()
            if alarm["Type"] == "AWS::CloudWatch::Alarm"
            and alarm["Properties"]["AlarmActions"] == ["AlertTopicArn"]
        }
        self.assertLess({"ExecutionsFailed", "ExecutionsTimedOut"}, metrics)

    def test_the_database_job_may_upload_public_files(self):
        (policy,) = self.resources["JobRole"]["Properties"]["Policies"]
        (files, _) = policy["PolicyDocument"]["Statement"]
        # settings.custom_storages.StaticStorage sends an ACL with each file.
        self.assertIn("s3:PutObjectAcl", files["Action"])
        self.assertTrue(files["Resource"].endswith("/static/*"))

    def test_it_sets_only_parameters_that_the_stacks_have(self):
        known = {
            "${SiteStack}": load("staging/site.yaml")["Parameters"],
            "${WebsiteStack}": load("website/server.yaml")["Parameters"],
        }
        seen = set()
        for workflow in workflows(self.switch):
            for state in workflow["States"].values():
                wanted = state.get("Arguments", {}).get("Input")
                if not isinstance(wanted, dict):
                    continue
                for value in wanted["values"]:
                    name = value["ParameterKey"]
                    seen.add(name)
                    self.assertIn(name, known[wanted["stack"]])
                    allowed = known[wanted["stack"]][name].get("AllowedValues")
                    if allowed:
                        self.assertIn(value["ParameterValue"], allowed)
        self.assertEqual(
            seen,
            {
                "State",
                "ServerCount",
                "BackendImage",
                "FrontendImage",
                "GatewayAddresses",
            },
        )

    def test_the_server_may_use_the_new_gateway_before_it_starts(self):
        (turn_on,) = self.switch["States"]["TurnOn"]["Branches"]
        states = turn_on["States"]
        order = [turn_on["StartAt"]]
        while "Next" in states[order[-1]]:
            order.append(states[order[-1]]["Next"])
        steps = ["CreateSite", "FindGateway", "AllowGateway", "StartServer"]
        self.assertEqual([name for name in order if name in steps], steps)

        output = re.search(
            r"OutputKey = '(\w+)'", states["FindGateway"]["Assign"]["gateway"]
        )[1]
        self.assertIn(output, load("staging/site.yaml")["Outputs"])

    def test_what_builds_staging_can_change_only_the_servers_access(self):
        (policy,) = self.resources["BuilderRole"]["Properties"]["Policies"]
        actions = set()
        for statement in policy["PolicyDocument"]["Statement"]:
            action = statement["Action"]
            action = [action] if isinstance(action, str) else action
            actions.update(action)
            if "iam:PutRolePolicy" in action:
                self.assertTrue(
                    statement["Resource"].endswith(":role/${ServerRoleName}")
                )
        self.assertEqual(
            {a for a in actions if a.startswith("iam:")},
            {"iam:PassRole", "iam:GetRolePolicy", "iam:PutRolePolicy"},
        )
        self.assertNotIn("secretsmanager:GetSecretValue", actions)
        self.assertFalse({a for a in actions if a.endswith(":*")})

    def test_only_this_repository_can_release(self):
        github = "token.actions.githubusercontent.com:"
        for name, subjects in (
            ("GitHubRole", "GitHubReleaseSubjects"),
            ("GitHubTimerRole", "GitHubTimerSubjects"),
        ):
            role = self.resources[name]["Properties"]
            (trust,) = role["AssumeRolePolicyDocument"]["Statement"]
            self.assertEqual(
                trust["Condition"],
                {
                    "StringEquals": {
                        github + "aud": "sts.amazonaws.com",
                        github + "sub": subjects,
                        github + "repository_id": "GitHubRepositoryId",
                    }
                },
            )

    def test_the_button_cannot_upload_images(self):
        role = self.resources["GitHubTimerRole"]["Properties"]
        (policy,) = role["Policies"]
        self.assertEqual(
            [s["Action"] for s in policy["PolicyDocument"]["Statement"]],
            ["states:StartExecution", "states:DescribeExecution"],
        )
