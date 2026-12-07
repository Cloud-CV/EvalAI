import importlib
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import boto3
from botocore.exceptions import ClientError
from challenges.aws_utils import (
    _client_accepts_parameter,
    create_nodegroup_for_challenge,
    eks_nodegroup_config_change_callback,
    get_initial_nodegroup_scaling_config,
    get_worker_instance_types,
    validate_eks_nodegroup_config,
)
from challenges.utils import (
    ensure_ecr_lifecycle_policy,
    get_or_create_ecr_repository,
    get_untagged_image_lifecycle_policy,
)
from django.conf import settings
from django.test import override_settings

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
        self.ec2_client.describe_instance_types.assert_called_once_with(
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


class TestCapacityChangesRecreateTheNodegroup(unittest.TestCase):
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
                challenge = make_challenge(
                    is_docker_based=True, remote_evaluation=False
                )
                for name in (
                    settings.EKS_NODEGROUP_IMMUTABLE_FIELDS
                    + settings.EKS_NODEGROUP_SCALING_FIELDS
                ):
                    setattr(
                        challenge,
                        "_original_{}".format(name),
                        getattr(challenge, name),
                    )
                setattr(challenge, field, value)

                with override_settings(DEBUG=False, TEST=False):
                    action = eks_nodegroup_config_change_callback(challenge)

                self.assertEqual(action, "recreate")
                mock_recreate.delay.assert_called_once_with(1)
                mock_scale.delay.assert_not_called()


class TestEcrLifecyclePolicy(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.get_lifecycle_policy.side_effect = client_error(
            "LifecyclePolicyNotFoundException", "GetLifecyclePolicy"
        )

    def test_policy_expires_only_untagged_images(self):
        policy = json.loads(get_untagged_image_lifecycle_policy(7))

        (rule,) = policy["rules"]
        self.assertEqual(rule["selection"]["tagStatus"], "untagged")
        self.assertEqual(rule["selection"]["countNumber"], 7)
        self.assertEqual(rule["action"], {"type": "expire"})

    @override_settings(ECR_UNTAGGED_IMAGE_EXPIRY_DAYS=7)
    def test_adds_the_policy_to_a_repository_without_one(self):
        self.assertTrue(
            ensure_ecr_lifecycle_policy(
                self.client, "repo", registry_id="123456789012"
            )
        )

        self.client.put_lifecycle_policy.assert_called_once_with(
            repositoryName="repo",
            lifecyclePolicyText=get_untagged_image_lifecycle_policy(7),
            registryId="123456789012",
        )

    @override_settings(ECR_UNTAGGED_IMAGE_EXPIRY_DAYS=7)
    def test_keeps_an_existing_policy(self):
        self.client.get_lifecycle_policy.side_effect = None

        self.assertFalse(ensure_ecr_lifecycle_policy(self.client, "repo"))
        self.client.put_lifecycle_policy.assert_not_called()

    def load_common_settings(self, **environment):
        """Rebuild settings.common under ``environment``, isolated from the
        variable's value in the environment the tests run in."""
        common = importlib.import_module("settings.common")
        self.addCleanup(importlib.reload, common)
        with patch.dict(os.environ, environment):
            if "ECR_UNTAGGED_IMAGE_EXPIRY_DAYS" not in environment:
                os.environ.pop("ECR_UNTAGGED_IMAGE_EXPIRY_DAYS", None)
            return importlib.reload(common)

    def test_off_by_default(self):
        self.assertEqual(
            self.load_common_settings().ECR_UNTAGGED_IMAGE_EXPIRY_DAYS, 0
        )

    def test_a_configured_value_is_used(self):
        common = self.load_common_settings(ECR_UNTAGGED_IMAGE_EXPIRY_DAYS="7")

        self.assertEqual(common.ECR_UNTAGGED_IMAGE_EXPIRY_DAYS, 7)

    @override_settings(ECR_UNTAGGED_IMAGE_EXPIRY_DAYS=0)
    def test_zero_days_turns_it_off(self):
        self.assertFalse(ensure_ecr_lifecycle_policy(self.client, "repo"))
        self.client.get_lifecycle_policy.assert_not_called()

    @override_settings(ECR_UNTAGGED_IMAGE_EXPIRY_DAYS=7)
    def test_errors_never_stop_a_push(self):
        for setup in (
            lambda: setattr(
                self.client.get_lifecycle_policy,
                "side_effect",
                client_error("AccessDeniedException", "GetLifecyclePolicy"),
            ),
            lambda: setattr(
                self.client.get_lifecycle_policy,
                "side_effect",
                NotImplementedError("moto"),
            ),
            lambda: setattr(
                self.client.put_lifecycle_policy,
                "side_effect",
                client_error("AccessDeniedException", "PutLifecyclePolicy"),
            ),
        ):
            with self.subTest():
                self.setUp()
                setup()
                self.assertFalse(
                    ensure_ecr_lifecycle_policy(self.client, "repo")
                )

    @override_settings(ECR_UNTAGGED_IMAGE_EXPIRY_DAYS=7)
    @patch("challenges.utils.get_boto3_client")
    def test_new_and_existing_repositories_get_the_policy(
        self, mock_get_boto3_client
    ):
        mock_get_boto3_client.return_value = self.client
        repository = {"registryId": "123456789012", "repositoryUri": "uri"}
        aws_keys = {"AWS_ACCOUNT_ID": "123456789012"}

        self.client.describe_repositories.return_value = {
            "repositories": [repository]
        }
        self.assertEqual(
            get_or_create_ecr_repository("existing", aws_keys),
            (repository, False),
        )

        self.client.describe_repositories.side_effect = client_error(
            "RepositoryNotFoundException", "DescribeRepositories"
        )
        self.client.create_repository.return_value = {"repository": repository}
        self.assertEqual(
            get_or_create_ecr_repository("new", aws_keys), (repository, True)
        )

        self.assertEqual(
            [
                call.kwargs["repositoryName"]
                for call in self.client.put_lifecycle_policy.call_args_list
            ],
            ["existing", "new"],
        )
