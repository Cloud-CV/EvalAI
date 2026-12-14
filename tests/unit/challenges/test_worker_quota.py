"""Worker settings are checked against the AWS account's EC2 vCPU quotas.

A nodegroup whose instance type the account's quota does not cover is
created without error, but none of its nodes ever start. On a challenge set
to Spot in an account whose Spot GPU quota was 0, every submission waited 30
minutes for a node and then moved to On-Demand.
"""

import unittest
from unittest.mock import MagicMock, call, patch

from botocore.exceptions import ClientError
from challenges.admin import ChallengeAdmin, ChallengeAdminForm
from challenges.aws_utils import (
    _instance_quota_class,
    _worker_quota_errors,
    get_worker_quota_errors,
    validate_eks_nodegroup_config,
)
from challenges.models import Challenge
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.forms.models import model_to_dict
from django.test import RequestFactory, TestCase, override_settings
from hosts.models import ChallengeHostTeam

VCPUS = {
    "g4dn.xlarge": 4,
    "g5.xlarge": 4,
    "m5.xlarge": 4,
    "mac2.metal": 12,
}


def make_challenge(
    capacity_type="SPOT", instance_type="g4dn.xlarge", extra=""
):
    challenge = MagicMock()
    challenge.pk = 1
    challenge.worker_capacity_type = capacity_type
    challenge.worker_instance_type = instance_type
    challenge.worker_extra_instance_types = extra
    return challenge


def make_ec2_client(vcpus=None):
    vcpus = VCPUS if vcpus is None else vcpus
    client = MagicMock()
    client.describe_instance_types.side_effect = lambda InstanceTypes: {
        "InstanceTypes": [
            {"InstanceType": name, "VCpuInfo": {"DefaultVCpus": vcpus[name]}}
            for name in InstanceTypes
            if name in vcpus
        ]
    }
    return client


def make_quotas_client(values, names=None):
    """A Service Quotas client mock holding these applied quota values."""
    names = names or {}
    client = MagicMock()
    client.meta.region_name = "us-east-1"

    def get_service_quota(ServiceCode, QuotaCode):
        if QuotaCode not in values:
            raise ClientError(
                {"Error": {"Code": "NoSuchResourceException", "Message": ""}},
                "GetServiceQuota",
            )
        return {
            "Quota": {
                "QuotaCode": QuotaCode,
                "QuotaName": names.get(QuotaCode, QuotaCode),
                "Value": values[QuotaCode],
            }
        }

    client.get_service_quota.side_effect = get_service_quota
    return client


class TestInstanceQuotaClass(unittest.TestCase):
    def test_instance_types_map_to_their_quota_class(self):
        cases = {
            "g4dn.xlarge": "G",
            "g5.xlarge": "G",
            "gr6.4xlarge": "G",
            "vt1.3xlarge": "G",
            "p3.2xlarge": "P",
            "p5.48xlarge": "P",
            "m5.large": "Standard",
            "t3.micro": "Standard",
            "c7gn.large": "Standard",
            "d3.xlarge": "Standard",
            "i4i.large": "Standard",
            "h1.2xlarge": "Standard",
            "z1d.large": "Standard",
            "dl1.24xlarge": "DL",
            "inf2.xlarge": "Inf",
            "trn1.2xlarge": "Trn",
            "hpc7g.4xlarge": "HPC",
            "x2iedn.xlarge": "X",
            "f1.2xlarge": "F",
            "u-6tb1.metal": "HighMem",
            "mac2.metal": None,
            "": None,
        }
        for instance_type, expected in cases.items():
            with self.subTest(instance_type=instance_type):
                self.assertEqual(
                    _instance_quota_class(instance_type), expected
                )


class TestWorkerQuotaErrors(unittest.TestCase):
    def test_a_spot_quota_too_small_for_one_node_is_reported(self):
        quotas = make_quotas_client(
            {"L-3819A6DF": 0.0},
            names={"L-3819A6DF": "All G and VT Spot Instance Requests"},
        )

        errors = _worker_quota_errors(
            make_challenge(), make_ec2_client(), quotas
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("No Spot g4dn.xlarge node can start", errors[0])
        self.assertIn("needs 4 vCPUs", errors[0])
        self.assertIn('"All G and VT Spot Instance Requests"', errors[0])
        self.assertIn("(L-3819A6DF) in us-east-1 allows 0.", errors[0])

    def test_a_quota_that_fits_one_node_passes(self):
        quotas = make_quotas_client({"L-3819A6DF": 4.0})

        errors = _worker_quota_errors(
            make_challenge(), make_ec2_client(), quotas
        )

        self.assertEqual(errors, [])

    def test_on_demand_reads_the_on_demand_quota(self):
        quotas = make_quotas_client({"L-DB2E81BA": 2.0})

        errors = _worker_quota_errors(
            make_challenge(capacity_type="ON_DEMAND"),
            make_ec2_client(),
            quotas,
        )

        quotas.get_service_quota.assert_called_once_with(
            ServiceCode="ec2", QuotaCode="L-DB2E81BA"
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("No On-Demand g4dn.xlarge node can start", errors[0])

    def test_each_instance_type_is_checked_against_its_own_class(self):
        quotas = make_quotas_client({"L-3819A6DF": 0.0, "L-34B43A08": 512.0})

        errors = _worker_quota_errors(
            make_challenge(extra="m5.xlarge"), make_ec2_client(), quotas
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("g4dn.xlarge", errors[0])

    def test_types_of_one_class_read_its_quota_once(self):
        quotas = make_quotas_client({"L-3819A6DF": 0.0})

        errors = _worker_quota_errors(
            make_challenge(extra="g5.xlarge"), make_ec2_client(), quotas
        )

        quotas.get_service_quota.assert_called_once()
        self.assertEqual(len(errors), 2)

    def test_a_quota_without_an_applied_value_is_read_from_its_default(self):
        quotas = make_quotas_client({})
        quotas.get_aws_default_service_quota.return_value = {
            "Quota": {"QuotaName": "All G and VT Spot", "Value": 0.0}
        }

        errors = _worker_quota_errors(
            make_challenge(), make_ec2_client(), quotas
        )

        quotas.get_aws_default_service_quota.assert_called_once_with(
            ServiceCode="ec2", QuotaCode="L-3819A6DF"
        )
        self.assertEqual(len(errors), 1)

    @patch("challenges.aws_utils.logger")
    def test_a_quota_the_credentials_cannot_read_is_passed(self, mock_logger):
        # Host credentials often may not read quotas. Refusing then would
        # block every capacity change for that challenge.
        quotas = make_quotas_client({})
        quotas.get_service_quota.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "no"}},
            "GetServiceQuota",
        )

        errors = _worker_quota_errors(
            make_challenge(), make_ec2_client(), quotas
        )

        self.assertEqual(errors, [])
        mock_logger.warning.assert_called_once()

    def test_an_instance_family_without_a_known_quota_is_passed(self):
        quotas = make_quotas_client({})

        errors = _worker_quota_errors(
            make_challenge(instance_type="mac2.metal"),
            make_ec2_client(),
            quotas,
        )

        self.assertEqual(errors, [])
        quotas.get_service_quota.assert_not_called()

    @patch("challenges.aws_utils.logger")
    def test_unreadable_vcpus_pass(self, mock_logger):
        ec2 = MagicMock()
        ec2.describe_instance_types.side_effect = ClientError(
            {"Error": {"Code": "UnauthorizedOperation", "Message": "no"}},
            "DescribeInstanceTypes",
        )
        quotas = make_quotas_client({"L-3819A6DF": 0.0})

        errors = _worker_quota_errors(make_challenge(), ec2, quotas)

        self.assertEqual(errors, [])
        quotas.get_service_quota.assert_not_called()


class TestWorkerQuotaErrorsUseTheChallengesOwnAccount(unittest.TestCase):
    @patch("challenges.aws_utils.get_boto3_client")
    def test_the_account_and_region_on_the_challenge_are_used(
        self, mock_get_boto3_client
    ):
        # A form checks settings before they are saved, so the account and
        # region it checks must be the submitted ones, not the saved ones.
        challenge = make_challenge()
        challenge.use_host_credentials = True
        challenge.aws_account_id = "123456789012"
        challenge.aws_access_key_id = "new-key"
        challenge.aws_secret_access_key = "new-secret"
        challenge.aws_region = "eu-west-1"
        mock_get_boto3_client.side_effect = lambda service, keys: (
            make_quotas_client({"L-3819A6DF": 8.0})
            if service == "service-quotas"
            else make_ec2_client()
        )

        self.assertEqual(get_worker_quota_errors(challenge), [])

        expected_keys = {
            "AWS_ACCOUNT_ID": "123456789012",
            "AWS_ACCESS_KEY_ID": "new-key",
            "AWS_SECRET_ACCESS_KEY": "new-secret",
            "AWS_REGION": "eu-west-1",
            "AWS_STORAGE_BUCKET_NAME": "",
        }
        self.assertEqual(
            mock_get_boto3_client.call_args_list,
            [
                call("ec2", expected_keys),
                call("service-quotas", expected_keys),
            ],
        )


class TestNodegroupValidationChecksQuotas(unittest.TestCase):
    """The recreate task refuses a configuration the quota cannot run.

    It runs before the old nodegroup is deleted, so a change that reached the
    database some other way, such as a challenge configuration upload, still
    leaves the existing nodegroup in place.
    """

    @patch("challenges.aws_utils.get_boto3_client")
    @patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_a_quota_shortfall_fails_validation(
        self, mock_credentials, mock_get_boto3_client
    ):
        challenge = make_challenge()
        challenge.worker_ami_type = "AL2023_x86_64_NVIDIA"
        challenge.worker_disk_size = 100
        challenge.cpu_only_jobs = False
        challenge.min_worker_instance = 0
        challenge.max_worker_instance = 1
        challenge.desired_worker_instance = 0
        ec2 = make_ec2_client()
        ec2.describe_instance_type_offerings.return_value = {
            "InstanceTypeOfferings": [{"InstanceType": "g4dn.xlarge"}]
        }
        quotas = make_quotas_client({"L-3819A6DF": 0.0})
        mock_get_boto3_client.side_effect = lambda service, keys: (
            quotas if service == "service-quotas" else ec2
        )
        eks = MagicMock()
        eks.describe_cluster.return_value = {"cluster": {"version": "1.36"}}

        errors = validate_eks_nodegroup_config(challenge, eks, "cluster")

        self.assertEqual(len(errors), 1)
        self.assertIn("No Spot g4dn.xlarge node can start", errors[0])


class TestChallengeAdminFormChecksQuotas(TestCase):
    def setUp(self):
        user = User.objects.create(username="host", email="host@evalai.com")
        host_team = ChallengeHostTeam.objects.create(
            team_name="Hosts", created_by=user
        )
        self.challenge = Challenge.objects.create(
            title="Code upload",
            creator=host_team,
            is_docker_based=True,
            queue="code-upload-queue",
            evaluation_script=SimpleUploadedFile(
                "evaluation_script.zip", b"Dummy file content"
            ),
            worker_instance_type="g4dn.xlarge",
            worker_capacity_type="ON_DEMAND",
        )

    def form(self, **changes):
        data = {
            key: value
            for key, value in model_to_dict(self.challenge).items()
            if value is not None
        }
        data.update(changes)
        return ChallengeAdminForm(data=data, instance=self.challenge)

    def test_the_challenge_admin_uses_the_checking_form(self):
        admin = ChallengeAdmin(Challenge, AdminSite())
        request = RequestFactory().get("/")

        form_class = admin.get_form(request, obj=self.challenge)

        self.assertTrue(issubclass(form_class, ChallengeAdminForm))

    @override_settings(DEBUG=False, TEST=False)
    @patch("challenges.admin.get_worker_quota_errors")
    def test_a_switch_the_quota_cannot_run_is_refused(self, mock_errors):
        mock_errors.return_value = ["No Spot g4dn.xlarge node can start."]

        form = self.form(worker_capacity_type="SPOT")

        self.assertFalse(form.is_valid())
        self.assertIn(
            "No Spot g4dn.xlarge node can start.", form.non_field_errors()
        )
        checked = mock_errors.call_args[0][0]
        self.assertEqual(checked.worker_capacity_type, "SPOT")
        self.assertEqual(checked.pk, self.challenge.pk)

    @override_settings(DEBUG=False, TEST=False)
    @patch("challenges.admin.get_worker_quota_errors")
    def test_the_check_uses_an_account_changed_in_the_same_save(
        self, mock_errors
    ):
        mock_errors.return_value = []

        form = self.form(worker_capacity_type="SPOT", aws_region="eu-west-1")

        self.assertTrue(form.is_valid(), form.errors)
        checked = mock_errors.call_args[0][0]
        self.assertEqual(checked.aws_region, "eu-west-1")
        self.assertEqual(checked.worker_capacity_type, "SPOT")

    @override_settings(DEBUG=False, TEST=False)
    @patch("challenges.admin.get_worker_quota_errors")
    def test_a_switch_the_quota_can_run_is_saved(self, mock_errors):
        mock_errors.return_value = []

        form = self.form(worker_capacity_type="SPOT")

        self.assertTrue(form.is_valid(), form.errors)
        mock_errors.assert_called_once()

    @override_settings(DEBUG=False, TEST=False)
    @patch("challenges.admin.get_worker_quota_errors")
    def test_other_changes_do_not_read_quotas(self, mock_errors):
        form = self.form(title="Renamed")

        self.assertTrue(form.is_valid(), form.errors)
        mock_errors.assert_not_called()

    @override_settings(DEBUG=False, TEST=False)
    @patch("challenges.admin.get_worker_quota_errors")
    def test_a_challenge_without_a_cluster_is_not_checked(self, mock_errors):
        self.challenge.is_docker_based = False
        self.challenge.save()

        form = self.form(worker_capacity_type="SPOT")

        self.assertTrue(form.is_valid(), form.errors)
        mock_errors.assert_not_called()

    @override_settings(DEBUG=False, TEST=False)
    @patch("challenges.admin.logger")
    @patch("challenges.admin.get_worker_quota_errors")
    def test_a_check_that_fails_to_run_does_not_block_the_save(
        self, mock_errors, mock_logger
    ):
        mock_errors.side_effect = RuntimeError("no credentials")

        form = self.form(worker_capacity_type="SPOT")

        self.assertTrue(form.is_valid(), form.errors)
        mock_logger.exception.assert_called_once()

    @patch("challenges.admin.get_worker_quota_errors")
    def test_tests_and_local_development_read_no_quotas(self, mock_errors):
        form = self.form(worker_capacity_type="SPOT")

        self.assertTrue(form.is_valid(), form.errors)
        mock_errors.assert_not_called()
