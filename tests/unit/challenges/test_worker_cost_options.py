import unittest
from unittest.mock import MagicMock, patch

import boto3
from botocore.exceptions import ClientError
from challenges.aws_utils import (
    _client_accepts_parameter,
    create_eks_nodegroup,
    create_nodegroup_for_challenge,
    eks_nodegroup_config_change_callback,
    get_initial_nodegroup_scaling_config,
    get_usable_worker_instance_types,
    get_worker_instance_types,
    validate_eks_nodegroup_config,
)
from django.conf import settings
from django.db import transaction
from django.test import TransactionTestCase, override_settings

CLUSTER_META = {
    "SUBNET_1": "subnet-123",
    "SUBNET_2": "subnet-456",
    "EKS_NODEGROUP_ROLE_ARN": "arn:aws:iam::123456789012:role/ng",
}


def make_challenge(**fields):
    challenge = MagicMock()
    challenge.pk = 1
    challenge.worker_instance_type = "g4dn.xlarge"
    challenge.worker_extra_instance_types = ""
    challenge.worker_capacity_type = "ON_DEMAND"
    challenge.worker_ami_type = "AL2023_x86_64_NVIDIA"
    challenge.worker_disk_size = 100
    challenge.cpu_only_jobs = False
    challenge.min_worker_instance = 1
    challenge.max_worker_instance = 4
    challenge.desired_worker_instance = 1
    for name, value in fields.items():
        setattr(challenge, name, value)
    return challenge


def eks_client_knowing(*parameters):
    """An EKS client mock whose service model knows these parameters."""
    client = MagicMock()
    client.meta.service_model.operation_model.return_value.input_shape.members = {
        parameter: MagicMock() for parameter in parameters
    }
    client.create_nodegroup.return_value = {"nodegroup": "created"}
    return client


def client_error(code, operation):
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class TestGetWorkerInstanceTypes(unittest.TestCase):
    def test_primary_type_first_then_extras_without_blanks_or_repeats(self):
        challenge = make_challenge(
            worker_extra_instance_types=" g5.xlarge, ,g4dn.xlarge,g6.xlarge,"
        )

        self.assertEqual(
            get_worker_instance_types(challenge),
            ["g4dn.xlarge", "g5.xlarge", "g6.xlarge"],
        )

    def test_no_extras(self):
        for extra in ("", None):
            with self.subTest(extra=extra):
                challenge = make_challenge(worker_extra_instance_types=extra)
                self.assertEqual(
                    get_worker_instance_types(challenge), ["g4dn.xlarge"]
                )


class TestInitialNodegroupScalingConfig(unittest.TestCase):
    @patch(
        "challenges.aws_utils._resolve_eks_node_autoscale_lambda_function_name",
        return_value="auto_scale_eks_nodes_lambda",
    )
    def test_starts_with_no_nodes_when_the_autoscaler_is_configured(
        self, _mock_lambda_name
    ):
        self.assertEqual(
            get_initial_nodegroup_scaling_config(make_challenge()),
            {"minSize": 0, "maxSize": 4, "desiredSize": 0},
        )

    @patch(
        "challenges.aws_utils._resolve_eks_node_autoscale_lambda_function_name",
        return_value="",
    )
    def test_uses_the_challenge_sizes_without_the_autoscaler(
        self, _mock_lambda_name
    ):
        # Nothing would ever add a node, so keep the configured ones.
        self.assertEqual(
            get_initial_nodegroup_scaling_config(make_challenge()),
            {"minSize": 1, "maxSize": 4, "desiredSize": 1},
        )


class TestClientAcceptsParameter(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client(
            "eks",
            region_name="us-east-1",
            aws_access_key_id="x",
            aws_secret_access_key="x",
        )

    def test_the_pinned_botocore_knows_node_repair(self):
        """requirements/common.txt pins a botocore new enough for it."""
        self.assertTrue(
            _client_accepts_parameter(
                self.client, "CreateNodegroup", "nodeRepairConfig"
            )
        )

    def test_reads_the_installed_service_model(self):
        self.assertTrue(
            _client_accepts_parameter(
                self.client, "CreateNodegroup", "capacityType"
            )
        )
        self.assertFalse(
            _client_accepts_parameter(
                self.client, "CreateNodegroup", "notAParameter"
            )
        )

    def test_unknown_operation(self):
        self.assertFalse(
            _client_accepts_parameter(
                self.client, "NotAnOperation", "capacityType"
            )
        )


@patch("challenges.models.ChallengeEvaluationCluster")
@patch(
    "challenges.aws_utils.get_code_upload_setup_meta_for_challenge",
    return_value=CLUSTER_META,
)
@patch(
    "challenges.aws_utils._resolve_eks_node_autoscale_lambda_function_name",
    return_value="auto_scale_eks_nodes_lambda",
)
class TestCreateNodegroupCostOptions(unittest.TestCase):
    def create(self, client, challenge):
        create_nodegroup_for_challenge(
            client, challenge, "test-cluster", "test-nodegroup"
        )
        return client.create_nodegroup.call_args.kwargs

    def test_spot_capacity_with_several_instance_types(self, *_mocks):
        challenge = make_challenge(
            worker_capacity_type="SPOT",
            worker_extra_instance_types="g5.xlarge,g6.xlarge",
        )

        kwargs = self.create(eks_client_knowing(), challenge)

        self.assertEqual(kwargs["capacityType"], "SPOT")
        self.assertEqual(
            kwargs["instanceTypes"], ["g4dn.xlarge", "g5.xlarge", "g6.xlarge"]
        )
        self.assertEqual(
            kwargs["scalingConfig"],
            {"minSize": 0, "maxSize": 4, "desiredSize": 0},
        )

    def test_missing_capacity_type_falls_back_to_on_demand(self, *_mocks):
        kwargs = self.create(
            eks_client_knowing(), make_challenge(worker_capacity_type=None)
        )

        self.assertEqual(kwargs["capacityType"], "ON_DEMAND")

    @override_settings(EKS_NODEGROUP_NODE_REPAIR=True)
    def test_turns_on_node_repair_when_botocore_supports_it(self, *_mocks):
        kwargs = self.create(
            eks_client_knowing("nodeRepairConfig"), make_challenge()
        )

        self.assertEqual(kwargs["nodeRepairConfig"], {"enabled": True})

    @override_settings(EKS_NODEGROUP_NODE_REPAIR=True)
    @patch("challenges.aws_utils.logger")
    def test_creates_without_node_repair_on_an_older_botocore(
        self, mock_logger, *_mocks
    ):
        client = eks_client_knowing()

        kwargs = self.create(client, make_challenge())

        self.assertNotIn("nodeRepairConfig", kwargs)
        client.create_nodegroup.assert_called_once()
        self.assertIn(
            "does not support nodeRepairConfig",
            mock_logger.warning.call_args.args[0],
        )

    @override_settings(EKS_NODEGROUP_CILIUM_NOT_READY_TAINT=True)
    def test_new_nodes_wait_for_cilium(self, *_mocks):
        kwargs = self.create(eks_client_knowing(), make_challenge())

        self.assertEqual(
            kwargs["taints"],
            [
                {
                    "key": "node.cilium.io/agent-not-ready",
                    "value": "true",
                    "effect": "NO_EXECUTE",
                }
            ],
        )

    @override_settings(EKS_NODEGROUP_CILIUM_NOT_READY_TAINT=False)
    def test_the_cilium_taint_can_be_turned_off(self, *_mocks):
        kwargs = self.create(eks_client_knowing(), make_challenge())

        self.assertNotIn("taints", kwargs)

    @override_settings(EKS_NODEGROUP_NODE_REPAIR=False)
    def test_node_repair_can_be_turned_off(self, *_mocks):
        kwargs = self.create(
            eks_client_knowing("nodeRepairConfig"), make_challenge()
        )

        self.assertNotIn("nodeRepairConfig", kwargs)


@patch("challenges.utils.get_aws_credentials_for_challenge")
@patch("challenges.aws_utils.get_boto3_client")
class TestValidateWorkerCostOptions(unittest.TestCase):
    def setUp(self):
        self.eks_client = MagicMock()
        self.eks_client.describe_cluster.return_value = {
            "cluster": {"version": "1.36"}
        }
        self.ec2_client = MagicMock()
        self.ec2_client.describe_instance_type_offerings.return_value = {
            "InstanceTypeOfferings": [{"InstanceType": "offered"}]
        }
        self.ec2_client.describe_instance_types.return_value = {
            "InstanceTypes": [
                self.instance("g5.xlarge", "x86_64", gpu=True),
                self.instance("g6.xlarge", "x86_64", gpu=True),
                self.instance("m5.xlarge", "x86_64", gpu=False),
                self.instance("g5g.xlarge", "arm64", gpu=True),
                self.instance(
                    "g4ad.xlarge", "x86_64", gpu=True, manufacturer="AMD"
                ),
            ]
        }

    @staticmethod
    def instance(name, architecture, gpu, manufacturer="NVIDIA"):
        details = {
            "InstanceType": name,
            "ProcessorInfo": {"SupportedArchitectures": [architecture]},
        }
        if gpu:
            details["GpuInfo"] = {
                "Gpus": [{"Count": 1, "Manufacturer": manufacturer}]
            }
        return details

    def validate(self, mock_get_boto3_client, challenge):
        mock_get_boto3_client.return_value = self.ec2_client
        return validate_eks_nodegroup_config(
            challenge, self.eks_client, "test-cluster"
        )

    def test_valid_spot_config_with_extra_gpu_types(
        self, mock_get_boto3_client, _mock_credentials
    ):
        challenge = make_challenge(
            worker_capacity_type="SPOT",
            worker_extra_instance_types="g5.xlarge,g6.xlarge",
        )

        self.assertEqual(self.validate(mock_get_boto3_client, challenge), [])
        self.assertEqual(
            self.ec2_client.describe_instance_type_offerings.call_count, 3
        )
        # The extra types are checked for architecture and GPU. All types
        # are described once more for their vCPUs, for the quota check.
        self.ec2_client.describe_instance_types.assert_any_call(
            InstanceTypes=["g5.xlarge", "g6.xlarge"]
        )

    def test_unknown_capacity_type(
        self, mock_get_boto3_client, _mock_credentials
    ):
        errors = self.validate(
            mock_get_boto3_client, make_challenge(worker_capacity_type="CHEAP")
        )

        self.assertEqual(
            errors,
            ["worker_capacity_type must be ON_DEMAND or SPOT, not CHEAP."],
        )

    def test_extra_type_with_the_wrong_architecture(
        self, mock_get_boto3_client, _mock_credentials
    ):
        errors = self.validate(
            mock_get_boto3_client,
            make_challenge(worker_extra_instance_types="g5g.xlarge"),
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("does not support x86_64", errors[0])

    def test_extra_type_without_a_gpu(
        self, mock_get_boto3_client, _mock_credentials
    ):
        errors = self.validate(
            mock_get_boto3_client,
            make_challenge(worker_extra_instance_types="m5.xlarge"),
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("has no NVIDIA GPU", errors[0])

    def test_extra_type_with_a_non_nvidia_gpu(
        self, mock_get_boto3_client, _mock_credentials
    ):
        """GPU submissions request nvidia.com/gpu, which an AMD GPU never
        provides."""
        errors = self.validate(
            mock_get_boto3_client,
            make_challenge(worker_extra_instance_types="g4ad.xlarge"),
        )

        self.assertEqual(
            errors,
            [
                "Instance type g4ad.xlarge has no NVIDIA GPU, but "
                "cpu_only_jobs is disabled."
            ],
        )

    def test_extra_type_without_a_gpu_is_fine_for_cpu_only_jobs(
        self, mock_get_boto3_client, _mock_credentials
    ):
        challenge = make_challenge(
            worker_extra_instance_types="m5.xlarge",
            worker_ami_type="AL2023_x86_64_STANDARD",
            cpu_only_jobs=True,
        )

        self.assertEqual(self.validate(mock_get_boto3_client, challenge), [])

    def test_extra_type_that_does_not_exist(
        self, mock_get_boto3_client, _mock_credentials
    ):
        errors = self.validate(
            mock_get_boto3_client,
            make_challenge(worker_extra_instance_types="g99.xlarge"),
        )

        self.assertIn("Instance type g99.xlarge was not found.", errors)

    def test_describe_failure_is_an_error(
        self, mock_get_boto3_client, _mock_credentials
    ):
        self.ec2_client.describe_instance_types.side_effect = client_error(
            "UnauthorizedOperation", "DescribeInstanceTypes"
        )

        errors = self.validate(
            mock_get_boto3_client,
            make_challenge(worker_extra_instance_types="g5.xlarge"),
        )

        self.assertEqual(len(errors), 1)
        self.assertIn(
            "Could not verify worker_extra_instance_types", errors[0]
        )


def make_changed_challenge(**changes):
    """A code-upload challenge with these worker settings changed since load."""
    challenge = make_challenge(is_docker_based=True, remote_evaluation=False)
    for name in (
        settings.EKS_NODEGROUP_IMMUTABLE_FIELDS
        + settings.EKS_NODEGROUP_SCALING_FIELDS
    ):
        setattr(
            challenge, "_original_{}".format(name), getattr(challenge, name)
        )
    for name, value in changes.items():
        setattr(challenge, name, value)
    return challenge


class TestCapacityChangesRecreateTheNodegroup(unittest.TestCase):
    def setUp(self):
        # No database here, so commit callbacks run at once. Waiting for the
        # commit is tested in TestNodegroupTasksWaitForTheCommit.
        patcher = patch("challenges.aws_utils.transaction")
        patcher.start().on_commit.side_effect = lambda func: func()
        self.addCleanup(patcher.stop)

    @patch("challenges.aws_utils.update_eks_nodegroup_scaling")
    @patch("challenges.aws_utils.recreate_eks_nodegroup")
    def test_capacity_or_instance_type_change_triggers_recreate(
        self, mock_recreate, mock_scale
    ):
        # capacityType and instanceTypes cannot be changed on a live
        # nodegroup, so either edit needs a new one.
        for field, value in (
            ("worker_capacity_type", "SPOT"),
            ("worker_extra_instance_types", "g5.xlarge"),
        ):
            with self.subTest(field=field):
                mock_recreate.reset_mock()
                challenge = make_changed_challenge(**{field: value})

                with override_settings(DEBUG=False, TEST=False):
                    action = eks_nodegroup_config_change_callback(challenge)

                self.assertEqual(action, "recreate")
                mock_recreate.delay.assert_called_once_with(1)
                mock_scale.delay.assert_not_called()


class TestNodegroupTasksWaitForTheCommit(TransactionTestCase):
    """
    The nodegroup tasks read the challenge back from the database, so they
    must not be queued before the save that called for them commits.

    The admin saves a challenge inside a transaction. Queued from there, a
    recreate started within the save and read the row as it was before it:
    a challenge saved as Spot had its nodegroup recreated On-Demand. These
    tests use real transactions, as the admin does.
    """

    @patch("challenges.aws_utils.recreate_eks_nodegroup")
    def test_a_recreate_is_queued_only_once_the_save_commits(
        self, mock_recreate
    ):
        challenge = make_changed_challenge(worker_capacity_type="SPOT")

        with override_settings(DEBUG=False, TEST=False):
            with transaction.atomic():
                action = eks_nodegroup_config_change_callback(challenge)

                self.assertEqual(action, "recreate")
                mock_recreate.delay.assert_not_called()

        mock_recreate.delay.assert_called_once_with(1)

    @patch("challenges.aws_utils.update_eks_nodegroup_scaling")
    def test_a_scaling_update_is_queued_only_once_the_save_commits(
        self, mock_scale
    ):
        challenge = make_changed_challenge(max_worker_instance=8)

        with override_settings(DEBUG=False, TEST=False):
            with transaction.atomic():
                action = eks_nodegroup_config_change_callback(challenge)

                self.assertEqual(action, "scale")
                mock_scale.delay.assert_not_called()

        mock_scale.delay.assert_called_once_with(1)

    @patch("challenges.aws_utils.recreate_eks_nodegroup")
    def test_a_save_that_rolls_back_queues_nothing(self, mock_recreate):
        # Before, a failed save still recreated the nodegroup, ending any
        # submission running on it, though nothing had been stored.
        challenge = make_changed_challenge(worker_capacity_type="SPOT")

        with override_settings(DEBUG=False, TEST=False):
            with transaction.atomic():
                eks_nodegroup_config_change_callback(challenge)
                # The save fails: the transaction rolls back on exit.
                transaction.set_rollback(True)

        mock_recreate.delay.assert_not_called()


class TestFirstNodegroupInstanceTypes(unittest.TestCase):
    """A challenge's first nodegroup leaves out unusable extra types."""

    def setUp(self):
        instance = TestValidateWorkerCostOptions.instance
        self.ec2_client = MagicMock()
        self.not_offered = set()
        self.ec2_client.describe_instance_type_offerings.side_effect = (
            lambda **kwargs: {
                "InstanceTypeOfferings": []
                if kwargs["Filters"][0]["Values"][0] in self.not_offered
                else [{"InstanceType": "offered"}]
            }
        )
        self.ec2_client.describe_instance_types.return_value = {
            "InstanceTypes": [
                instance("g5.xlarge", "x86_64", gpu=True),
                instance("g6.xlarge", "x86_64", gpu=True),
                instance("m5.xlarge", "x86_64", gpu=False),
                instance("g5g.xlarge", "arm64", gpu=True),
                instance(
                    "g4ad.xlarge", "x86_64", gpu=True, manufacturer="AMD"
                ),
            ]
        }

    def usable(self, **fields):
        return get_usable_worker_instance_types(
            make_challenge(**fields), self.ec2_client
        )

    def test_keeps_every_usable_extra_type(self):
        self.assertEqual(
            self.usable(worker_extra_instance_types="g5.xlarge,g6.xlarge"),
            ["g4dn.xlarge", "g5.xlarge", "g6.xlarge"],
        )

    @patch("challenges.aws_utils.logger")
    def test_leaves_out_unusable_extra_types(self, mock_logger):
        """AMD GPU, wrong architecture, no GPU, not offered."""
        self.not_offered.add("g6.xlarge")

        usable = self.usable(
            worker_extra_instance_types=(
                "g5.xlarge,g4ad.xlarge,g5g.xlarge,m5.xlarge,g6.xlarge"
            )
        )

        self.assertEqual(usable, ["g4dn.xlarge", "g5.xlarge"])
        left_out = [call.args[1] for call in mock_logger.error.call_args_list]
        self.assertEqual(
            left_out, ["g4ad.xlarge", "g5g.xlarge", "m5.xlarge", "g6.xlarge"]
        )

    def test_cpu_only_challenges_keep_types_without_a_gpu(self):
        self.assertEqual(
            self.usable(
                cpu_only_jobs=True,
                worker_instance_type="m5.large",
                worker_ami_type="AL2023_x86_64_STANDARD",
                worker_extra_instance_types="m5.xlarge",
            ),
            ["m5.large", "m5.xlarge"],
        )

    @patch("challenges.aws_utils.logger")
    def test_leaves_out_types_it_cannot_check(self, _mock_logger):
        self.ec2_client.describe_instance_types.side_effect = client_error(
            "UnauthorizedOperation", "DescribeInstanceTypes"
        )

        self.assertEqual(
            self.usable(worker_extra_instance_types="g5.xlarge"),
            ["g4dn.xlarge"],
        )

    @patch("challenges.aws_utils.logger")
    def test_keeps_only_the_primary_type_without_an_ec2_client(
        self, mock_logger
    ):
        """get_boto3_client returns None when it can't create a client."""
        self.assertEqual(
            get_usable_worker_instance_types(
                make_challenge(worker_extra_instance_types="g5.xlarge"), None
            ),
            ["g4dn.xlarge"],
        )
        mock_logger.error.assert_called_once()

    def create_first_nodegroup(self, ec2_client, **fields):
        """Run create_eks_nodegroup; return the instance types it sends."""
        challenge = make_challenge(**fields)
        eks_client = MagicMock()
        with patch("challenges.models.Challenge") as mock_model, patch(
            "challenges.aws_utils.serializers.deserialize",
            return_value=[MagicMock(object=challenge)],
        ), patch("challenges.utils.get_aws_credentials_for_challenge"), patch(
            "challenges.aws_utils.get_boto3_client",
            side_effect=lambda service, keys: {
                "eks": eks_client,
                "ec2": ec2_client,
            }[service],
        ), patch(
            "challenges.aws_utils.get_nodegroup_name_for_challenge"
        ), patch(
            # Stop after creating the nodegroup: no mail, no worker.
            "challenges.aws_utils.create_nodegroup_for_challenge",
            return_value=None,
        ) as mock_create_nodegroup, patch("challenges.aws_utils.logger"):
            mock_model.objects.get.return_value = challenge
            create_eks_nodegroup("serialized challenge", "test-cluster")
        return mock_create_nodegroup.call_args.kwargs["instance_types"]

    def test_create_eks_nodegroup_sends_only_usable_types(self):
        self.assertEqual(
            self.create_first_nodegroup(
                self.ec2_client,
                worker_extra_instance_types="g5.xlarge,g4ad.xlarge",
            ),
            ["g4dn.xlarge", "g5.xlarge"],
        )

    def test_create_eks_nodegroup_survives_a_missing_ec2_client(self):
        self.assertEqual(
            self.create_first_nodegroup(
                None, worker_extra_instance_types="g5.xlarge"
            ),
            ["g4dn.xlarge"],
        )
