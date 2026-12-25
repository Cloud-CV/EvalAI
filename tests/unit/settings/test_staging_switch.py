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

    def test_the_off_time_is_set_before_anything_is_created(self):
        states = self.switch["States"]
        (on,) = states["OnOrOff"]["Choices"]
        self.assertIn("turn = 'on'", on["Condition"])
        self.assertEqual(on["Next"], "SetOffTime")
        self.assertEqual(on["Assign"]["then"], "begin")
        begin = states["AfterOffTime"]["Choices"][0]
        self.assertIn("'begin'", begin["Condition"])
        # Everything that creates or deletes comes after this one.
        self.assertEqual(begin["Next"], "StopServer")
        before = {"Which", "StopOlderRuns", "OnOrOff"}
        for name, state in states.items():
            if "StopServer" in next_states(state):
                self.assertIn(name, {"OnOrOff", "AfterOffTime"})
            if name in before:
                self.assertNotIn("TurnOn", next_states(state))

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
        self.assertEqual(json.loads(timer["Target"]["Input"]), {"turn": "off"})
        self.assertEqual(timer["Target"]["Input"], moved["Target"]["Input"])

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
            seen, {"State", "ServerCount", "BackendImage", "FrontendImage"}
        )

    def test_what_builds_staging_cannot_change_access(self):
        (policy,) = self.resources["BuilderRole"]["Properties"]["Policies"]
        actions = set()
        for statement in policy["PolicyDocument"]["Statement"]:
            action = statement["Action"]
            actions.update([action] if isinstance(action, str) else action)
        self.assertEqual(
            {a for a in actions if a.startswith("iam:")}, {"iam:PassRole"}
        )
        self.assertNotIn("secretsmanager:GetSecretValue", actions)
        self.assertFalse({a for a in actions if a.endswith(":*")})

    def test_only_this_repository_can_release(self):
        role = self.resources["GitHubRole"]["Properties"]
        (trust,) = role["AssumeRolePolicyDocument"]["Statement"]
        github = "token.actions.githubusercontent.com:"
        self.assertEqual(
            trust["Condition"],
            {
                "StringEquals": {
                    github + "aud": "sts.amazonaws.com",
                    github + "sub": "GitHubSubjects",
                    github + "repository_id": "GitHubRepositoryId",
                }
            },
        )
