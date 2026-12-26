"""The AWS template in deploy/production that releases after a push."""

import json
import re
import subprocess
import sys

import yaml
from django.test import SimpleTestCase

from tests.unit.settings.test_staging_switch import (
    DEPLOY,
    load,
    next_states,
    workflows,
)

GITHUB = "token.actions.githubusercontent.com:"


class TestProductionRelease(SimpleTestCase):
    def setUp(self):
        self.template = load("production/release.yaml")
        self.resources = self.template["Resources"]
        self.release = self.definition("Release")["States"]
        self.move = self.definition("MoveWorkers")["States"]

    def definition(self, name):
        return self.resources[name]["Properties"]["Definition"]

    def statements(self, role):
        (policy,) = self.resources[role]["Properties"]["Policies"]
        return policy["PolicyDocument"]["Statement"]

    def actions(self, role):
        actions = set()
        for statement in self.statements(role):
            action = statement["Action"]
            actions.update([action] if isinstance(action, str) else action)
        return actions

    def test_costs_nothing_by_the_hour(self):
        self.assertEqual(
            {resource["Type"] for resource in self.resources.values()},
            {
                "AWS::CloudWatch::Alarm",
                "AWS::IAM::Role",
                "AWS::Logs::LogGroup",
                "AWS::StepFunctions::StateMachine",
            },
        )

    def test_every_step_leads_somewhere(self):
        for name in ("Release", "MoveWorkers"):
            for workflow in workflows(self.definition(name)):
                targets = {workflow["StartAt"]}
                for state in workflow["States"].values():
                    targets.update(next_states(state))
                self.assertEqual(targets, set(workflow["States"]), name)

    def test_every_value_it_uses_is_filled_in(self):
        for name in ("Release", "MoveWorkers"):
            used = re.findall(
                r"\$\{(\w+)\}", json.dumps(self.definition(name))
            )
            given = self.resources[name]["Properties"][
                "DefinitionSubstitutions"
            ]
            self.assertEqual(set(used), set(given), name)

    def test_cloudformation_accepts_every_value(self):
        # It refuses a template with an empty value, and cfn-lint does not say so.
        self.assertNotIn("null,", json.dumps(self.resources) + ",")
        self.assertNotIn("null}", json.dumps(self.resources))

    def test_the_images_are_the_ones_github_builds(self):
        path = DEPLOY.parent / ".github/workflows/ci-cd.yml"
        jobs = yaml.safe_load(path.read_text())["jobs"]
        built = jobs["images"]["strategy"]["matrix"]["include"]
        needed = self.release["FindImages"]["Items"]
        self.assertEqual({each["image"] for each in built}, set(needed))
        # The two that the website's stack gets, by position.
        self.assertEqual(needed[:2], ["backend", "frontend"])
        self.assertEqual(
            set(self.move["NameImages"]["Items"]),
            {name for name in needed if "worker" in name},
        )

    def test_nothing_changes_before_the_checks(self):
        states = self.release
        self.assertEqual(states["MyTurn"]["Default"], "FindImages")
        self.assertEqual(states["FindImages"]["Next"], "LookAtWebsite")
        self.assertEqual(states["LookAtWebsite"]["Next"], "Decide")
        order = [choice["Next"] for choice in states["Decide"]["Choices"]] + [
            states["Decide"]["Default"]
        ]
        # A stack that cannot be updated stops the release before the database
        # changes, and the database is ready before the server is replaced.
        self.assertEqual(
            order,
            [
                "GiveUp",
                "WaitForWebsite",
                "Stuck",
                "DescribeDatabaseJob",
                "MoveWorkers",
                "NotServing",
                "ReplaceServer",
            ],
        )
        ready = [
            name
            for name, state in states.items()
            if state.get("Assign", {}).get("databaseReady") is True
        ]
        self.assertEqual(ready, ["UpdateDatabase"])

    def test_it_gives_up_on_a_broken_server_once(self):
        states = self.release
        started = states["ReplaceServer"]["Assign"]
        self.assertIs(started["mayGiveUp"], True)
        self.assertIn("20 * 60000", started["serverDueAt"])
        give_up = states["Decide"]["Choices"][0]
        self.assertEqual(give_up["Next"], "GiveUp")
        # Only an update can be cancelled. Going back to the old images cannot.
        self.assertIn("$status = 'UPDATE_IN_PROGRESS'", give_up["Condition"])
        (catch,) = states["GiveUp"]["Catch"]
        for outcome in (states["GiveUp"], catch):
            self.assertIs(outcome["Assign"]["mayGiveUp"], False)
            self.assertEqual(outcome["Next"], "WaitForWebsite")

    def test_workers_move_only_after_the_site_did(self):
        before = [
            name
            for name, state in self.release.items()
            if "MoveWorkers" in next_states(state)
        ]
        self.assertEqual(before, ["Decide"])

    def test_it_changes_only_the_images_of_the_website(self):
        change = self.release["ReplaceServer"]["Arguments"]
        self.assertIs(change["UsePreviousTemplate"], True)
        named = set(re.findall(r"= '(\w+)' \?", change["Parameters"]))
        self.assertEqual(named, {"BackendImage", "FrontendImage"})
        self.assertLess(named, set(load("website/server.yaml")["Parameters"]))

    def test_a_busy_worker_is_left_alone(self):
        look = self.move["LookAtWorkers"]
        (ten,) = look["ItemProcessor"]["States"].values()
        for count in ("DesiredCount", "RunningCount", "PendingCount"):
            self.assertIn(count, ten["Output"])
        self.assertIn("[$not(on)]", look["Assign"]["idle"])
        self.assertIn("[on]", look["Assign"]["workers"])
        update = self.move["UpdateIdleWorkers"]
        self.assertEqual(update["Items"], "{% $idle %}")
        change = update["ItemProcessor"]["States"]["UpdateWorker"]
        self.assertEqual(
            set(change["Arguments"]),
            {"Cluster", "Service", "ForceNewDeployment"},
        )
        # The busy ones are looked at again, and named when that takes too long.
        self.assertEqual(self.move["AllMoved"]["Default"], "WaitForWorkers")
        self.assertEqual(self.move["WaitForWorkers"]["Next"], "LookAtWorkers")
        self.assertIn("$workers", self.move["NotAllMoved"]["Cause"])

    def test_a_worker_that_is_always_on_moves_when_its_queue_is_empty(self):
        ask = self.move["AskQueues"]
        # The application makes this alarm for every worker.
        code = (DEPLOY.parent / "apps/challenges/aws_utils.py").read_text()
        self.assertIn('AlarmName=f"{service_name}_scale_down"', code)
        self.assertIn("'_scale_down'", ask["Arguments"]["AlarmNames"])
        self.assertEqual(ask["Arguments"]["StateValue"], "ALARM")
        # One look is not enough: the alarm is late for a worker that just started.
        for name in ("idle", "workers"):
            self.assertIn("$ in $quiet", ask["Assign"][name])
        # Without a name, AWS would answer with every alarm there is.
        (none,) = self.move["AnyWorkerOn"]["Choices"]
        self.assertEqual(none["Condition"], "{% $count($workers) = 0 %}")
        self.assertEqual(none["Next"], "UpdateIdleWorkers")
        self.assertEqual(self.move["AnyWorkerOn"]["Default"], "AskQueues")

    def test_github_can_watch_a_release_until_it_ends(self):
        path = DEPLOY.parent / ".github/workflows/ci-cd.yml"
        job = yaml.safe_load(path.read_text())["jobs"]["start_production"]
        allowed = self.definition("Release")["TimeoutSeconds"]
        # Then it opens the site, and each page may need all its retries.
        visit = job["steps"][-1]["run"]
        pages = len(re.findall(r"for path in (.+); do", visit)[0].split())
        longest, retries, pause = (
            int(re.findall(r"--%s (\d+)" % option, visit)[0])
            for option in ("max-time", "retry", "retry-delay")
        )
        visiting = pages * ((retries + 1) * longest + retries * pause)
        self.assertGreater(job["timeout-minutes"] * 60, allowed + visiting)
        session = job["steps"][0]["with"]["role-duration-seconds"]
        self.assertGreater(session, allowed)
        role = self.resources["GitHubRole"]["Properties"]
        self.assertEqual(role["MaxSessionDuration"], session)

    def test_django_starts_with_the_settings_of_the_database_job(self):
        arguments = self.release["DescribeDatabaseJob"]["Arguments"]
        (container,) = arguments["ContainerDefinitions"]
        site = self.template["Mappings"]["Site"]["production"]
        given = {
            "Environment": "production",
            "Settings": site["Settings"],
            "Host": site["Host"],
            "Region": "us-east-1",
            "Account": "111122223333",
        }
        environment = {
            each["Name"]: re.sub(
                r"\$\{(\w+)\}",
                lambda match: given.get(match[1], "x"),
                each["Value"],
            )
            for each in container["Environment"]
        }
        environment["RDS_SSL_ROOT_CERT"] = __file__
        started = subprocess.run(
            [sys.executable, "manage.py", "check", "--tag", "database"],
            cwd=DEPLOY.parent,
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(started.returncode, 0, started.stderr[-2000:])
        self.assertEqual(environment["PGOPTIONS"], "-c lock_timeout=15s")

    def test_the_database_job_keeps_what_the_website_knows_of_workers(self):
        # Staging deletes its workers and forgets them. Production's stay.
        arguments = self.release["DescribeDatabaseJob"]["Arguments"]
        (container,) = arguments["ContainerDefinitions"]
        self.assertNotIn("--forget-workers", container["Command"])

    def test_the_servers_role_cannot_change_access(self):
        actions = self.actions("BuilderRole")
        self.assertEqual(
            {a for a in actions if a.startswith("iam:")}, {"iam:PassRole"}
        )
        self.assertFalse(
            {a for a in actions if a.endswith(":*") or "secret" in a}
        )

    def test_github_can_only_upload_images_and_start_a_release(self):
        actions = self.actions("GitHubRole")
        self.assertEqual(
            {a for a in actions if not a.startswith("ecr:")},
            {"states:StartExecution", "states:DescribeExecution"},
        )
        (start,) = [
            s
            for s in self.statements("GitHubRole")
            if s["Action"] == "states:StartExecution"
        ]
        self.assertEqual(start["Resource"], "Release.Arn")

    def test_only_this_repository_can_release(self):
        role = self.resources["GitHubRole"]["Properties"]
        (trust,) = role["AssumeRolePolicyDocument"]["Statement"]
        self.assertEqual(
            trust["Condition"],
            {
                "StringEquals": {
                    GITHUB + "aud": "sts.amazonaws.com",
                    GITHUB + "sub": "GitHubReleaseSubjects",
                    GITHUB + "repository_id": "GitHubRepositoryId",
                }
            },
        )

    def test_someone_is_told_when_it_fails(self):
        told = {
            (
                alarm["Properties"]["Dimensions"][0]["Value"],
                alarm["Properties"]["MetricName"],
            )
            for alarm in self.resources.values()
            if alarm["Type"] == "AWS::CloudWatch::Alarm"
            and alarm["Properties"]["AlarmActions"] == ["AlertTopicArn"]
        }
        self.assertEqual(
            told,
            {
                ("Release.Arn", "ExecutionsFailed"),
                ("Release.Arn", "ExecutionsTimedOut"),
                ("MoveWorkers.Arn", "ExecutionsFailed"),
            },
        )
