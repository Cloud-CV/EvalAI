"""A Spot challenge's failed node launches are read from Auto Scaling.

A Spot nodegroup whose nodes cannot start fails quietly: when an AWS
account's Spot GPU quota was 0, every launch failed for hours, and the only
sign was submissions moving to On-Demand one by one.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from unittest.mock import call as mock_call

from botocore.exceptions import ClientError
from challenges.aws_utils import (
    SPOT_QUOTA_EXCEEDED_TTL_SECONDS,
    get_failed_spot_launches,
    get_spot_quota_exceeded,
    read_spot_launch_failures,
    record_spot_launch_failures,
)
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

NOW = datetime(2026, 12, 14, 15, 40, tzinfo=timezone.utc)
SINCE = NOW - timedelta(minutes=30)
LATER = NOW + timedelta(minutes=5)

QUOTA = (
    "Could not launch Spot Instances. MaxSpotInstanceCountExceeded - Max "
    "spot instance count exceeded. Launching EC2 instance failed."
)
SHORTAGE = (
    "Could not launch Spot Instances. InsufficientInstanceCapacity - There "
    "is no Spot capacity available that matches your request."
)
CAPACITY = (
    "Could not launch Spot Instances. UnfulfillableCapacity - Unable to "
    "fulfill capacity due to your request configuration. Please adjust your "
    "request and try again. Launching EC2 instance failed."
)


def activity(minutes_ago, status, message="", kind="Launching"):
    return {
        "StartTime": NOW - timedelta(minutes=minutes_ago),
        "StatusCode": status,
        "StatusMessage": message,
        "Description": "{} a new EC2 instance: i-0123".format(kind),
    }


@override_settings(DEBUG=False)
class TestGetFailedSpotLaunches(SimpleTestCase):
    def setUp(self):
        self.challenge = MagicMock(pk=2319)
        self.cluster = MagicMock()
        self.cluster.name = "cluster"
        self.eks = MagicMock()
        self.eks.describe_nodegroup.return_value = {
            "nodegroup": {
                "capacityType": "SPOT",
                "resources": {"autoScalingGroups": [{"name": "spot-asg"}]},
            }
        }
        self.autoscaling = MagicMock()
        for target, value in (
            ("_get_challenge_cluster", (self.challenge, self.cluster)),
            ("_resolve_nodegroup_name", "main-nodegroup"),
        ):
            patcher = patch(
                "challenges.aws_utils." + target, return_value=value
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("challenges.utils.get_aws_credentials_for_challenge")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch(
            "challenges.aws_utils.get_boto3_client",
            side_effect=lambda service, keys: (
                self.autoscaling if service == "autoscaling" else self.eks
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def failures(self, *activities):
        self.autoscaling.describe_scaling_activities.return_value = {
            # Auto Scaling lists the newest first.
            "Activities": sorted(
                activities, key=lambda item: item["StartTime"], reverse=True
            )
        }
        return get_failed_spot_launches(self.challenge, SINCE)

    def test_failed_launches_are_reported_with_their_reasons(self):
        failures = self.failures(
            activity(25, "Failed", QUOTA),
            activity(17, "Failed", CAPACITY),
            activity(9, "Failed", QUOTA),
        )

        self.assertEqual(failures["count"], 3)
        self.assertEqual(
            failures["first_failed_at"], NOW - timedelta(minutes=25)
        )
        self.assertEqual(failures["reason"], QUOTA)
        self.assertEqual(
            failures["error_codes"],
            ["MaxSpotInstanceCountExceeded", "UnfulfillableCapacity"],
        )
        self.assertTrue(failures["quota_refused"])
        self.autoscaling.describe_scaling_activities.assert_called_once_with(
            AutoScalingGroupName="spot-asg", MaxRecords=100
        )
        self.eks.describe_nodegroup.assert_called_once_with(
            clusterName="cluster", nodegroupName="main-nodegroup"
        )

    def test_an_ambiguous_latest_failure_keeps_the_quota_refusal(self):
        # As on challenge 2319: with a Spot quota of 0, AWS answered with
        # either error by turns.
        failures = self.failures(
            activity(20, "Failed", QUOTA),
            activity(12, "Failed", CAPACITY),
        )

        self.assertTrue(failures["quota_refused"])

    def test_a_later_failure_without_a_message_keeps_the_quota_reason(self):
        # AWS's StatusMessage is optional.
        failures = self.failures(
            activity(20, "Failed", QUOTA),
            activity(12, "Failed", ""),
        )

        self.assertTrue(failures["quota_refused"])
        self.assertEqual(failures["reason"], "")
        self.assertEqual(failures["quota_reason"], QUOTA)

    def test_a_shortage_after_a_quota_refusal_is_not_a_refusal(self):
        # The quota may have been raised since: only capacity is short now.
        failures = self.failures(
            activity(20, "Failed", QUOTA),
            activity(12, "Failed", SHORTAGE),
        )

        # False clears a recorded refusal; None would keep it.
        self.assertIs(failures["quota_refused"], False)
        self.assertIn("MaxSpotInstanceCountExceeded", failures["error_codes"])

    def test_ambiguous_failures_alone_tell_nothing_about_the_quota(self):
        failures = self.failures(activity(12, "Failed", CAPACITY))

        self.assertIsNone(failures["quota_refused"])

    def test_a_success_ends_a_refusal_an_ambiguous_failure_cannot_renew(self):
        # The quota allowed a node at the success, whatever came before it.
        failures = self.failures(
            activity(28, "Failed", QUOTA),
            activity(20, "Successful"),
            activity(12, "Failed", CAPACITY),
        )

        self.assertIs(failures["quota_refused"], False)
        self.assertEqual(failures["count"], 1)

    def test_a_cancelled_launch_that_names_its_error_failed(self):
        # AWS marks a failed launch Failed or Cancelled.
        failures = self.failures(
            activity(20, "Failed", CAPACITY),
            activity(12, "Cancelled", QUOTA),
        )

        self.assertEqual(failures["count"], 2)
        self.assertEqual(failures["reason"], QUOTA)
        self.assertTrue(failures["quota_refused"])

    def test_a_cancellation_alone_is_not_a_failure(self):
        self.autoscaling.describe_scaling_activities.return_value = {
            "Activities": [
                activity(2, "Cancelled", "Launch cancelled."),
                activity(9, "Failed", QUOTA),
            ]
        }
        self.assertEqual(
            read_spot_launch_failures(self.challenge, SINCE), (False, None)
        )

        failures = self.failures(
            activity(20, "Failed", QUOTA),
            activity(12, "Cancelled", ""),
            activity(4, "Failed", QUOTA),
        )
        self.assertEqual(failures["count"], 2)

    def test_launches_on_later_pages_are_read(self):
        # AWS may return fewer activities than asked for while more remain.
        self.autoscaling.describe_scaling_activities.side_effect = [
            {
                "Activities": [activity(5, "Failed", "", kind="Terminating")],
                "NextToken": "page-2",
            },
            {"Activities": [], "NextToken": "page-3"},
            {"Activities": [activity(12, "Failed", QUOTA)]},
        ]

        failures = get_failed_spot_launches(self.challenge, SINCE)

        self.assertEqual(failures["count"], 1)
        self.assertTrue(failures["quota_refused"])
        self.assertEqual(
            self.autoscaling.describe_scaling_activities.call_args_list[-1],
            mock_call(
                AutoScalingGroupName="spot-asg",
                MaxRecords=100,
                NextToken="page-3",
            ),
        )

    def test_pages_before_the_window_are_not_read(self):
        self.autoscaling.describe_scaling_activities.return_value = {
            "Activities": [
                activity(12, "Failed", QUOTA),
                activity(45, "Successful"),
            ],
            "NextToken": "page-2",
        }

        failures = get_failed_spot_launches(self.challenge, SINCE)

        self.assertEqual(failures["count"], 1)
        self.autoscaling.describe_scaling_activities.assert_called_once()

    @patch("challenges.aws_utils.logger")
    def test_more_activities_than_are_read_settle_nothing(self, mock_logger):
        self.autoscaling.describe_scaling_activities.return_value = {
            "Activities": [activity(5, "Failed", QUOTA)],
            "NextToken": "more",
        }

        self.assertEqual(
            read_spot_launch_failures(self.challenge, SINCE), (False, None)
        )
        self.assertEqual(
            self.autoscaling.describe_scaling_activities.call_count, 5
        )
        mock_logger.warning.assert_called_once()

    def test_launches_that_cannot_be_read_are_told_apart(self):
        self.autoscaling.describe_scaling_activities.side_effect = ClientError(
            {"Error": {"Code": "Throttling", "Message": "slow down"}},
            "DescribeScalingActivities",
        )

        self.assertEqual(
            read_spot_launch_failures(self.challenge, SINCE), (False, None)
        )

    def test_a_failed_cluster_lookup_is_not_readable(self):
        # _get_challenge_cluster answers a database error as it answers a
        # missing cluster: neither says the launches stopped failing.
        with patch(
            "challenges.aws_utils._get_challenge_cluster",
            return_value=(None, None),
        ):
            self.assertEqual(
                read_spot_launch_failures(self.challenge, SINCE),
                (False, None),
            )

    def test_no_launch_in_the_window_settles_nothing(self):
        # Nothing was attempted lately: that is no sign the quota was raised.
        self.autoscaling.describe_scaling_activities.return_value = {
            "Activities": [activity(45, "Failed", QUOTA)]
        }

        self.assertEqual(
            read_spot_launch_failures(self.challenge, SINCE), (False, None)
        )

    def test_a_launch_in_progress_settles_nothing(self):
        self.autoscaling.describe_scaling_activities.return_value = {
            "Activities": [
                activity(2, "InProgress"),
                activity(9, "Failed", QUOTA),
            ]
        }

        self.assertEqual(
            read_spot_launch_failures(self.challenge, SINCE), (False, None)
        )

    def test_a_successful_launch_settles_it(self):
        self.autoscaling.describe_scaling_activities.return_value = {
            "Activities": [activity(5, "Successful")]
        }

        self.assertEqual(
            read_spot_launch_failures(self.challenge, SINCE), (True, None)
        )

    def test_nothing_is_reported_once_a_launch_succeeds(self):
        failures = self.failures(
            activity(25, "Failed", QUOTA),
            activity(9, "Successful"),
        )

        self.assertIsNone(failures)

    def test_only_failures_since_the_last_success_count(self):
        failures = self.failures(
            activity(28, "Failed", CAPACITY),
            activity(20, "Successful"),
            activity(12, "Failed", QUOTA),
            activity(4, "Failed", QUOTA),
        )

        self.assertEqual(failures["count"], 2)
        self.assertEqual(
            failures["first_failed_at"], NOW - timedelta(minutes=12)
        )
        self.assertEqual(
            failures["error_codes"], ["MaxSpotInstanceCountExceeded"]
        )

    def test_a_launch_still_in_progress_is_not_a_failure(self):
        failures = self.failures(
            activity(20, "Failed", QUOTA),
            activity(2, "InProgress"),
        )

        self.assertIsNone(failures)

    def test_launches_before_the_window_are_ignored(self):
        failures = self.failures(activity(45, "Failed", QUOTA))

        self.assertIsNone(failures)

    def test_terminations_are_not_launches(self):
        failures = self.failures(
            activity(20, "Failed", QUOTA),
            activity(5, "Failed", "", kind="Terminating"),
        )

        self.assertEqual(failures["count"], 1)

    def test_a_main_nodegroup_not_on_spot_is_not_read(self):
        # The setting can say Spot while the nodegroup is still On-Demand,
        # as when a recreate has not happened or has failed.
        self.eks.describe_nodegroup.return_value["nodegroup"][
            "capacityType"
        ] = "ON_DEMAND"

        self.assertIsNone(self.failures(activity(5, "Failed", QUOTA)))
        self.autoscaling.describe_scaling_activities.assert_not_called()

    @patch("challenges.aws_utils.logger")
    def test_launches_that_cannot_be_read_are_logged(self, mock_logger):
        self.autoscaling.describe_scaling_activities.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "no"}},
            "DescribeScalingActivities",
        )

        self.assertIsNone(get_failed_spot_launches(self.challenge, SINCE))
        mock_logger.warning.assert_called_once()

    def test_a_challenge_without_a_cluster_is_not_read(self):
        with patch(
            "challenges.aws_utils._get_challenge_cluster",
            return_value=(None, None),
        ):
            self.assertIsNone(get_failed_spot_launches(self.challenge, SINCE))
        self.eks.describe_nodegroup.assert_not_called()

    @override_settings(DEBUG=True)
    def test_local_development_reads_nothing(self):
        self.assertIsNone(get_failed_spot_launches(self.challenge, SINCE))
        self.eks.describe_nodegroup.assert_not_called()


@override_settings(
    CACHES={
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
)
class TestSpotQuotaExceededRecord(SimpleTestCase):
    """What the worker learns: whether the quota refuses Spot launches."""

    def setUp(self):
        cache.clear()
        # Just after the readings these tests record.
        patcher = patch(
            "django.utils.timezone.now",
            return_value=LATER + timedelta(minutes=1),
        )
        self.clock = patcher.start()
        self.addCleanup(patcher.stop)

    def failures(self, quota_refused):
        return {
            "count": 2,
            "first_failed_at": NOW,
            "reason": QUOTA,
            "error_codes": ["MaxSpotInstanceCountExceeded"],
            "quota_refused": quota_refused,
            "quota_reason": QUOTA if quota_refused else "",
        }

    def test_a_quota_refusal_is_kept_with_awss_message(self):
        record_spot_launch_failures(2319, self.failures(True), NOW)

        self.assertEqual(get_spot_quota_exceeded(2319), QUOTA)
        self.assertIsNone(get_spot_quota_exceeded(2320))

    def test_a_refusal_is_kept_even_with_no_message_to_keep(self):
        # The worker reads an empty message as no refusal.
        record_spot_launch_failures(
            2319,
            dict(self.failures(True), reason="", quota_reason=""),
            NOW,
        )

        self.assertEqual(
            get_spot_quota_exceeded(2319), "MaxSpotInstanceCountExceeded"
        )

    def test_failures_none_of_which_tells_keep_the_record(self):
        record_spot_launch_failures(2319, self.failures(True), NOW)

        record_spot_launch_failures(2319, self.failures(None), LATER)

        self.assertEqual(get_spot_quota_exceeded(2319), QUOTA)

    def test_an_older_reading_does_not_overwrite_a_newer_one(self):
        # A run that read the launches, then stalled past its lock, must not
        # undo what a later run found.
        record_spot_launch_failures(2319, None, LATER)
        record_spot_launch_failures(2319, self.failures(True), NOW)
        self.assertIsNone(get_spot_quota_exceeded(2319))

        record_spot_launch_failures(2320, self.failures(True), LATER)
        record_spot_launch_failures(2320, None, NOW)
        self.assertEqual(get_spot_quota_exceeded(2320), QUOTA)

    def test_a_refusal_lapses_as_long_after_it_was_read_as_it_lasts(self):
        # Not after it was written, which a slow run can delay.
        record_spot_launch_failures(2319, self.failures(True), NOW)

        self.clock.return_value = NOW + timedelta(
            seconds=SPOT_QUOTA_EXCEEDED_TTL_SECONDS - 1
        )
        self.assertEqual(get_spot_quota_exceeded(2319), QUOTA)
        self.clock.return_value = NOW + timedelta(
            seconds=SPOT_QUOTA_EXCEEDED_TTL_SECONDS
        )
        self.assertIsNone(get_spot_quota_exceeded(2319))

    def test_a_check_that_stalls_before_writing_cannot_restore_it(self):
        # It read the refusal, then stalled until a later check's clear had
        # come and expired, and writes the refusal into the empty record.
        self.clock.return_value = NOW + timedelta(minutes=1)

        def stall(*args):
            self.clock.return_value = LATER + timedelta(
                seconds=SPOT_QUOTA_EXCEEDED_TTL_SECONDS + 60
            )
            return None

        with patch("challenges.aws_utils.cache", wraps=cache) as stalling:
            stalling.get.side_effect = stall
            record_spot_launch_failures(2319, self.failures(True), NOW)

        self.assertIsNotNone(cache.get("spot-quota-exceeded-2319"))
        self.assertIsNone(get_spot_quota_exceeded(2319))

    @patch("challenges.aws_utils.logger")
    def test_a_record_that_cannot_be_read_is_no_refusal(self, mock_logger):
        # The worker then keeps the usual Spot wait.
        record_spot_launch_failures(2319, self.failures(True), NOW)

        with patch("challenges.aws_utils.cache") as quota_cache:
            quota_cache.get.side_effect = ValueError("unpickling failed")
            self.assertIsNone(get_spot_quota_exceeded(2319))
        mock_logger.exception.assert_called_once()

    def test_a_newer_reading_replaces_an_older_one(self):
        record_spot_launch_failures(2319, self.failures(True), NOW)

        record_spot_launch_failures(2319, None, LATER)

        self.assertIsNone(get_spot_quota_exceeded(2319))

    def test_failures_that_are_not_a_quota_refusal_are_not_kept(self):
        # Spare capacity can come back within minutes, so these keep the
        # usual wait.
        record_spot_launch_failures(2319, self.failures(False), NOW)

        self.assertIsNone(get_spot_quota_exceeded(2319))

    def test_launches_that_stopped_failing_clear_it(self):
        record_spot_launch_failures(2319, self.failures(True), NOW)

        record_spot_launch_failures(2319, None, LATER)

        self.assertIsNone(get_spot_quota_exceeded(2319))
