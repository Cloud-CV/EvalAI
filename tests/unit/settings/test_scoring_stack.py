"""The AWS template in deploy/scoring that scoring workers run with."""

from pathlib import Path

import yaml
from django.test import SimpleTestCase

TEMPLATE = Path(__file__).resolve().parents[3] / "deploy/scoring/workers.yaml"


class _Loader(yaml.SafeLoader):
    """Reads CloudFormation's short functions, such as !Ref, as plain values."""


def _function(loader, suffix, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_Loader.add_multi_constructor("!", _function)


class TestWorkerFirewall(SimpleTestCase):
    """Workers have public addresses, so only their firewall protects them."""

    def setUp(self):
        self.resources = yaml.load(TEMPLATE.read_text(), _Loader)["Resources"]

    def test_nothing_can_connect_to_a_worker(self):
        group = self.resources["WorkerGroup"]["Properties"]
        self.assertNotIn("SecurityGroupIngress", group)
        for name, resource in self.resources.items():
            if resource["Type"] == "AWS::EC2::SecurityGroupIngress":
                self.assertNotIn(
                    "WorkerGroup", resource["Properties"]["GroupId"], name
                )

    def test_someone_is_told_when_that_changes(self):
        alert = self.resources["WorkerGroupOpened"]["Properties"]
        detail = alert["EventPattern"]["detail"]
        self.assertEqual(
            detail["eventName"], ["AuthorizeSecurityGroupIngress"]
        )
        self.assertEqual(
            detail["requestParameters"]["groupId"], ["WorkerGroup.GroupId"]
        )
        self.assertEqual([t["Arn"] for t in alert["Targets"]], ["Alerts"])
        self.assertEqual(
            [
                s["Endpoint"]
                for s in self.resources["Alerts"]["Properties"]["Subscription"]
            ],
            ["AlertEmail"],
        )
