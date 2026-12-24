import os
from datetime import timedelta
from unittest import TestCase
from unittest.mock import MagicMock, Mock
from unittest.mock import patch as mockpatch

import pytest
from allauth.account.models import EmailAddress
from challenges.models import (
    Challenge,
    ChallengeConfiguration,
    ChallengePhase,
    UserInvitation,
)
from challenges.serializers import (
    HOST_ONLY_CHALLENGE_FIELDS,
    ChallengeConfigSerializer,
    ChallengeInvitationAcceptSerializer,
    ChallengeInvitationRegisterSerializer,
    ChallengePhaseCreateSerializer,
    ChallengePhaseSerializer,
    ChallengeSerializer,
    LeaderboardDataSerializer,
    PWCChallengeLeaderboardSerializer,
    UserInvitationSerializer,
)
from challenges.utils import add_sponsors_to_challenge
from django.contrib.auth.models import AnonymousUser, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory
from django.utils import timezone
from hosts.models import ChallengeHost, ChallengeHostTeam
from participants.models import ParticipantTeam
from rest_framework import serializers
from rest_framework.test import APIClient, APITestCase


class BaseTestCase(APITestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)

        self.user = User.objects.create(
            username="someuser",
            email="user@test.com",
            password="secret_password",
        )

        EmailAddress.objects.create(
            user=self.user, email="user@test.com", primary=True, verified=True
        )

        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Test Challenge Host Team", created_by=self.user
        )

        self.challenge = Challenge.objects.create(
            title="Test Challenge",
            short_description="Short description for test challenge",
            description="Description for test challenge",
            terms_and_conditions="Terms and conditions for test challenge",
            submission_guidelines="Submission guidelines for test challenge",
            creator=self.challenge_host_team,
            published=False,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.participant_team = ParticipantTeam.objects.create(
            team_name="Participant Team for Challenge", created_by=self.user
        )

        self.client.force_authenticate(user=self.user)


class ChallengeSerializerTest(BaseTestCase):
    """Tests for ChallengeSerializer, including is_approval_requested field."""

    def test_is_approval_requested_in_serialized_data_default_false(self):
        """ChallengeSerializer output includes is_approval_requested and defaults to False."""
        request = RequestFactory().get("/")
        request.user = self.user
        serializer = ChallengeSerializer(
            self.challenge, context={"request": request}
        )
        self.assertIn("is_approval_requested", serializer.data)
        self.assertFalse(serializer.data["is_approval_requested"])

    def test_is_approval_requested_in_serialized_data_true_when_set(self):
        """ChallengeSerializer output reflects is_approval_requested=True when set."""
        self.challenge.is_approval_requested = True
        self.challenge.save()
        request = RequestFactory().get("/")
        request.user = self.user
        serializer = ChallengeSerializer(
            self.challenge, context={"request": request}
        )
        self.assertIn("is_approval_requested", serializer.data)
        self.assertTrue(serializer.data["is_approval_requested"])

    def test_challenge_usage_type_in_serialized_data(self):
        request = RequestFactory().get("/")
        request.user = self.user
        serializer = ChallengeSerializer(
            self.challenge, context={"request": request}
        )
        self.assertIn("challenge_usage_type", serializer.data)
        self.assertEqual(
            Challenge.PAID, serializer.data["challenge_usage_type"]
        )

    def test_worker_python_version_defaults_to_39_when_omitted(self):
        serializer = ChallengeSerializer()
        self.assertEqual(
            serializer.validate_worker_python_version(None), "3.9"
        )
        self.assertEqual(serializer.validate_worker_python_version(""), "3.9")
        self.assertEqual(
            serializer.validate_worker_python_version("3.8"), "3.8"
        )
        with self.assertRaises(serializers.ValidationError):
            serializer.validate_worker_python_version("3.10")

    def test_worker_image_url_allows_ec2_ami(self):
        serializer = ChallengeSerializer()
        self.assertEqual(
            serializer.validate_worker_image_url("ami-0747bdcabd34c712a"),
            "ami-0747bdcabd34c712a",
        )

    @mockpatch.dict(
        os.environ,
        {"AWS_ACCOUNT_ID": "123456789012", "AWS_DEFAULT_REGION": "us-east-1"},
    )
    def test_worker_image_url_allows_evalai_ecr_image(self):
        serializer = ChallengeSerializer()
        image = (
            "123456789012.dkr.ecr.us-east-1.amazonaws.com/"
            "evalai-production-worker-py3.9:latest"
        )
        self.assertEqual(serializer.validate_worker_image_url(image), image)

    def test_worker_image_url_allows_empty_values(self):
        serializer = ChallengeSerializer()
        self.assertEqual(serializer.validate_worker_image_url(""), "")
        self.assertIsNone(serializer.validate_worker_image_url(None))

    @mockpatch.dict(
        os.environ,
        {"AWS_ACCOUNT_ID": "123456789012", "AWS_DEFAULT_REGION": "us-east-1"},
    )
    def test_worker_image_url_rejects_untrusted_registry(self):
        serializer = ChallengeSerializer()
        with self.assertRaises(serializers.ValidationError):
            serializer.validate_worker_image_url(
                "docker.io/library/nginx:latest"
            )

    @mockpatch(
        "rest_framework.serializers.ModelSerializer.create",
        return_value=MagicMock(),
    )
    def test_create_sets_default_worker_python_version(
        self, mock_super_create
    ):
        serializer = ChallengeSerializer()
        validated_data = {"title": "Test Challenge"}
        serializer.create(validated_data)
        self.assertEqual(validated_data["worker_python_version"], "3.9")
        mock_super_create.assert_called_once_with(validated_data)


class ChallengeSerializerHostOnlyFieldsTest(BaseTestCase):
    """Only a challenge's hosts and staff see its host-only fields."""

    def setUp(self):
        super().setUp()
        self.challenge.banned_email_ids = ["banned@example.com"]
        self.challenge.evaluation_module_error = "Traceback: /code/eval.py"
        self.challenge.save()
        self.other_user = User.objects.create(
            username="otheruser", email="other@test.com"
        )
        self.staff_user = User.objects.create(
            username="staffuser", email="staff@test.com", is_staff=True
        )

    def serialize(self, instance, user, **kwargs):
        request = RequestFactory().get("/")
        request.user = user
        return ChallengeSerializer(
            instance, context={"request": request}, **kwargs
        ).data

    def assert_host_only_fields_hidden(self, data):
        for field in HOST_ONLY_CHALLENGE_FIELDS:
            self.assertNotIn(field, data)
        self.assertEqual(data["title"], self.challenge.title)

    def test_host_sees_host_only_fields(self):
        data = self.serialize(self.challenge, self.user)
        for field in HOST_ONLY_CHALLENGE_FIELDS:
            self.assertIn(field, data)
        self.assertEqual(data["banned_email_ids"], ["banned@example.com"])

    def test_staff_sees_host_only_fields(self):
        data = self.serialize(self.challenge, self.staff_user)
        for field in HOST_ONLY_CHALLENGE_FIELDS:
            self.assertIn(field, data)

    def test_historical_worker_errors_are_redacted_for_hosts_and_staff(self):
        self.challenge.aws_secret_access_key = "fake-host-value"
        self.challenge.evaluation_module_error = (
            "ModuleNotFoundError: vision\nAWS_SECRET_ACCESS_KEY=old-value\n"
            "failed using fake-host-value"
        )
        for user in (self.user, self.staff_user):
            error = self.serialize(self.challenge, user)[
                "evaluation_module_error"
            ]
            self.assertIn("ModuleNotFoundError: vision", error)
            self.assertNotIn("old-value", error)
            self.assertNotIn("fake-host-value", error)

    def test_other_user_does_not_see_host_only_fields(self):
        self.assert_host_only_fields_hidden(
            self.serialize(self.challenge, self.other_user)
        )

    def test_anonymous_user_does_not_see_host_only_fields(self):
        self.assert_host_only_fields_hidden(
            self.serialize(self.challenge, AnonymousUser())
        )

    def test_no_request_hides_host_only_fields(self):
        self.assert_host_only_fields_hidden(
            ChallengeSerializer(self.challenge).data
        )

    def test_list_checks_each_challenge_and_reads_host_teams_once(self):
        other_team = ChallengeHostTeam.objects.create(
            team_name="Other Host Team", created_by=self.other_user
        )
        other_challenge = Challenge.objects.create(
            title="Other Challenge",
            creator=other_team,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )
        challenges = list(
            Challenge.objects.select_related(
                "creator", "creator__created_by"
            ).filter(pk__in=[self.challenge.pk, other_challenge.pk])
        )
        with self.assertNumQueries(1):
            data = self.serialize(challenges, self.user, many=True)
        by_pk = {row["id"]: row for row in data}
        self.assertEqual(
            by_pk[self.challenge.pk]["banned_email_ids"],
            ["banned@example.com"],
        )
        self.assertNotIn("banned_email_ids", by_pk[other_challenge.pk])


class ChallengePhaseCreateSerializerTest(BaseTestCase):
    def setUp(self):
        super(ChallengePhaseCreateSerializerTest, self).setUp()

        try:
            os.makedirs("/tmp/evalai")
        except OSError:
            pass

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge_phase = ChallengePhase.objects.create(
                name="Challenge Phase",
                description="Description for Challenge Phase",
                leaderboard_public=False,
                is_public=False,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                max_submissions_per_day=100000,
                max_submissions=100000,
                max_submissions_per_month=100000,
                codename="Phase Code Name",
                is_restricted_to_select_one_submission=True,
                is_partial_submission_evaluation_enabled=False,
            )
            self.challenge_phase.slug = "{}-{}-{}".format(
                self.challenge.title.split(" ")[0].lower(),
                self.challenge_phase.codename.replace(" ", "-").lower(),
                self.challenge.pk,
            )[:198]
            self.challenge_phase.save()

            self.serializer_data = {
                "id": self.challenge_phase.pk,
                "name": "Challenge Phase",
                "description": "Description for Challenge Phase",
                "leaderboard_public": False,
                "is_public": False,
                "start_date": "{0}{1}".format(
                    self.challenge_phase.start_date.isoformat(), "Z"
                ).replace("+00:00", ""),
                "end_date": "{0}{1}".format(
                    self.challenge_phase.end_date.isoformat(), "Z"
                ).replace("+00:00", ""),
                "challenge": self.challenge.pk,
                "test_annotation": self.challenge_phase.test_annotation.url,
                "max_submissions_per_day": 100000,
                "max_submissions": 100000,
                "max_submissions_per_month": 100000,
                "codename": self.challenge_phase.codename,
                "is_active": self.challenge_phase.is_active,
                "slug": self.challenge_phase.slug,
                "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,
                "environment_image": self.challenge_phase.environment_image,
                "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,
                "is_partial_submission_evaluation_enabled": (
                    self.challenge_phase.is_partial_submission_evaluation_enabled
                ),
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,
                "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,
                "allowed_email_ids": self.challenge_phase.allowed_email_ids,
            }
            self.challenge_phase_create_serializer = (
                ChallengePhaseCreateSerializer(
                    instance=self.challenge_phase, context={"is_host": True}
                )
            )

            self.serializer_data_wihout_max_submissions_per_month = {
                "id": self.challenge_phase.pk,
                "name": "Challenge Phase",
                "description": "Description for Challenge Phase",
                "leaderboard_public": False,
                "is_public": False,
                "start_date": "{0}{1}".format(
                    self.challenge_phase.start_date.isoformat(), "Z"
                ).replace("+00:00", ""),
                "end_date": "{0}{1}".format(
                    self.challenge_phase.end_date.isoformat(), "Z"
                ).replace("+00:00", ""),
                "challenge": self.challenge.pk,
                "test_annotation": self.challenge_phase.test_annotation.url,
                "max_submissions_per_day": 100,
                "max_submissions": 500,
                "codename": self.challenge_phase.codename,
                "is_active": self.challenge_phase.is_active,
                "slug": self.challenge_phase.slug,
                "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,
                "environment_image": self.challenge_phase.environment_image,
                "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,
                "is_partial_submission_evaluation_enabled": (
                    self.challenge_phase.is_partial_submission_evaluation_enabled
                ),
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,
                "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,
                "allowed_email_ids": self.challenge_phase.allowed_email_ids,
            }
            self.challenge_phase_create_serializer_without_max_submissions_per_month = ChallengePhaseCreateSerializer(
                instance=self.challenge_phase, context={"is_host": True}
            )

            self.serializer_data_without_max_concurrent_submissions_allowed = {
                "id": self.challenge_phase.pk,
                "name": "Challenge Phase",
                "description": "Description for Challenge Phase",
                "leaderboard_public": False,
                "is_public": False,
                "start_date": "{0}{1}".format(
                    self.challenge_phase.start_date.isoformat(), "Z"
                ).replace("+00:00", ""),
                "end_date": "{0}{1}".format(
                    self.challenge_phase.end_date.isoformat(), "Z"
                ).replace("+00:00", ""),
                "challenge": self.challenge.pk,
                "test_annotation": self.challenge_phase.test_annotation.url,
                "max_submissions_per_day": 100000,
                "max_submissions": 100000,
                "max_submissions_per_month": 100000,
                "codename": self.challenge_phase.codename,
                "is_active": self.challenge_phase.is_active,
                "slug": self.challenge_phase.slug,
                "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,
                "is_partial_submission_evaluation_enabled": (
                    self.challenge_phase.is_partial_submission_evaluation_enabled
                ),
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,
                "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,
                "allowed_email_ids": self.challenge_phase.allowed_email_ids,
            }
            self.challenge_phase_create_serializer_without_max_concurrent_submissions_allowed = ChallengePhaseCreateSerializer(
                instance=self.challenge_phase, context={"is_host": True}
            )

    def test_phase_retention_policy_in_serialized_data(self):
        serializer = ChallengePhaseSerializer(self.challenge_phase)
        self.assertIn("submission_artifact_retention_policy", serializer.data)
        self.assertEqual(
            ChallengePhase.KEEP_FOREVER,
            serializer.data["submission_artifact_retention_policy"],
        )

    def test_allowed_email_ids_hidden_without_is_host_context(self):
        self.challenge_phase.allowed_email_ids = ["allowed@test.com"]
        self.challenge_phase.save()

        for serializer_cls in (
            ChallengePhaseSerializer,
            ChallengePhaseCreateSerializer,
        ):
            default_data = serializer_cls(instance=self.challenge_phase).data
            non_host_data = serializer_cls(
                instance=self.challenge_phase, context={"is_host": False}
            ).data
            host_data = serializer_cls(
                instance=self.challenge_phase, context={"is_host": True}
            ).data
            self.assertNotIn("allowed_email_ids", default_data)
            self.assertNotIn("allowed_email_ids", non_host_data)
            self.assertEqual(
                host_data["allowed_email_ids"], ["allowed@test.com"]
            )

    def test_internal_challenge_defaults_created_phase_to_days_14(self):
        self.challenge.challenge_usage_type = Challenge.INTERNAL
        self.challenge.save()
        request = RequestFactory().post("/")
        request.user = self.user
        serializer = ChallengePhaseCreateSerializer(
            data={
                "name": "Internal Phase",
                "description": "Internal phase",
                "leaderboard_public": False,
                "is_public": False,
                "start_date": timezone.now() - timedelta(days=1),
                "end_date": timezone.now() + timedelta(days=1),
                "max_submissions_per_day": 100000,
                "max_submissions": 100000,
                "max_submissions_per_month": 100000,
                "codename": "internal-phase",
            },
            context={"challenge": self.challenge, "request": request},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        challenge_phase = serializer.save()

        self.assertEqual(
            ChallengePhase.DAYS_14,
            challenge_phase.submission_artifact_retention_policy,
        )

    def test_challenge_phase_create_serializer(self):
        data = self.challenge_phase_create_serializer.data

        self.assertEqual(
            sorted(list(data.keys())),
            sorted(
                [
                    "id",
                    "name",
                    "description",
                    "leaderboard_public",
                    "start_date",
                    "end_date",
                    "challenge",
                    "max_submissions_per_day",
                    "max_submissions_per_month",
                    "max_submissions",
                    "submission_artifact_retention_policy",
                    "is_public",
                    "is_active",
                    "codename",
                    "test_annotation",
                    "is_submission_public",
                    "annotations_uploaded_using_cli",
                    "slug",
                    "max_concurrent_submissions_allowed",
                    "environment_image",
                    "is_restricted_to_select_one_submission",
                    "submission_meta_attributes",
                    "is_partial_submission_evaluation_enabled",
                    "config_id",
                    "allowed_submission_file_types",
                    "default_submission_meta_attributes",
                    "allowed_email_ids",
                    "disable_logs",
                    "is_submission_paused",
                ]
            ),
        )

        self.assertEqual(data["id"], self.serializer_data["id"])
        self.assertEqual(data["name"], self.serializer_data["name"])
        self.assertEqual(
            data["description"], self.serializer_data["description"]
        )
        self.assertEqual(
            data["leaderboard_public"],
            self.serializer_data["leaderboard_public"],
        )
        self.assertEqual(
            data["start_date"], self.serializer_data["start_date"]
        )
        self.assertEqual(data["end_date"], self.serializer_data["end_date"])
        self.assertEqual(data["challenge"], self.serializer_data["challenge"])
        self.assertEqual(
            data["max_submissions_per_day"],
            self.serializer_data["max_submissions_per_day"],
        )
        self.assertEqual(
            data["max_submissions_per_month"],
            self.serializer_data["max_submissions_per_month"],
        )
        self.assertEqual(
            data["max_submissions"], self.serializer_data["max_submissions"]
        )
        self.assertEqual(data["is_public"], self.serializer_data["is_public"])
        self.assertEqual(data["codename"], self.serializer_data["codename"])
        self.assertEqual(
            data["test_annotation"], self.serializer_data["test_annotation"]
        )
        self.assertEqual(data["is_active"], self.serializer_data["is_active"])
        self.assertEqual(data["slug"], self.serializer_data["slug"])
        self.assertEqual(
            data["environment_image"],
            self.serializer_data["environment_image"],
        )

        self.assertEqual(
            data["max_concurrent_submissions_allowed"],
            self.serializer_data["max_concurrent_submissions_allowed"],
        )

    def test_challenge_phase_create_serializer_wihout_max_submissions_per_month(
        self,
    ):
        data = self.challenge_phase_create_serializer_without_max_submissions_per_month.data

        self.assertEqual(
            sorted(list(data.keys())),
            sorted(
                [
                    "id",
                    "name",
                    "description",
                    "leaderboard_public",
                    "start_date",
                    "end_date",
                    "challenge",
                    "max_submissions_per_day",
                    "max_submissions",
                    "max_submissions_per_month",
                    "submission_artifact_retention_policy",
                    "is_public",
                    "is_active",
                    "codename",
                    "test_annotation",
                    "is_submission_public",
                    "annotations_uploaded_using_cli",
                    "slug",
                    "max_concurrent_submissions_allowed",
                    "environment_image",
                    "is_restricted_to_select_one_submission",
                    "submission_meta_attributes",
                    "is_partial_submission_evaluation_enabled",
                    "config_id",
                    "allowed_submission_file_types",
                    "default_submission_meta_attributes",
                    "allowed_email_ids",
                    "disable_logs",
                    "is_submission_paused",
                ]
            ),
        )

        self.assertEqual(data["id"], self.serializer_data["id"])
        self.assertEqual(data["name"], self.serializer_data["name"])
        self.assertEqual(
            data["description"], self.serializer_data["description"]
        )
        self.assertEqual(
            data["leaderboard_public"],
            self.serializer_data["leaderboard_public"],
        )
        self.assertEqual(
            data["start_date"], self.serializer_data["start_date"]
        )
        self.assertEqual(data["end_date"], self.serializer_data["end_date"])
        self.assertEqual(data["challenge"], self.serializer_data["challenge"])
        self.assertEqual(
            data["max_submissions_per_day"],
            self.serializer_data["max_submissions_per_day"],
        )
        self.assertEqual(
            data["max_submissions_per_month"],
            self.serializer_data["max_submissions_per_month"],
        )
        self.assertEqual(
            data["max_submissions"], self.serializer_data["max_submissions"]
        )
        self.assertEqual(data["is_public"], self.serializer_data["is_public"])
        self.assertEqual(data["codename"], self.serializer_data["codename"])
        self.assertEqual(
            data["test_annotation"], self.serializer_data["test_annotation"]
        )
        self.assertEqual(data["is_active"], self.serializer_data["is_active"])
        self.assertEqual(data["slug"], self.serializer_data["slug"])

        self.assertEqual(
            data["max_concurrent_submissions_allowed"],
            self.serializer_data["max_concurrent_submissions_allowed"],
        )

    def test_challenge_phase_create_serializer_without_max_concurrent_submissions_allowed(
        self,
    ):
        data = self.challenge_phase_create_serializer_without_max_concurrent_submissions_allowed.data

        self.assertEqual(
            sorted(list(data.keys())),
            sorted(
                [
                    "id",
                    "name",
                    "description",
                    "leaderboard_public",
                    "start_date",
                    "end_date",
                    "challenge",
                    "max_submissions_per_day",
                    "max_submissions_per_month",
                    "max_submissions",
                    "submission_artifact_retention_policy",
                    "is_public",
                    "is_active",
                    "codename",
                    "test_annotation",
                    "is_submission_public",
                    "annotations_uploaded_using_cli",
                    "slug",
                    "max_concurrent_submissions_allowed",
                    "environment_image",
                    "is_restricted_to_select_one_submission",
                    "submission_meta_attributes",
                    "is_partial_submission_evaluation_enabled",
                    "config_id",
                    "allowed_submission_file_types",
                    "default_submission_meta_attributes",
                    "allowed_email_ids",
                    "disable_logs",
                    "is_submission_paused",
                ]
            ),
        )

        self.assertEqual(data["id"], self.serializer_data["id"])
        self.assertEqual(data["name"], self.serializer_data["name"])
        self.assertEqual(
            data["description"], self.serializer_data["description"]
        )
        self.assertEqual(
            data["leaderboard_public"],
            self.serializer_data["leaderboard_public"],
        )
        self.assertEqual(
            data["start_date"], self.serializer_data["start_date"]
        )
        self.assertEqual(data["end_date"], self.serializer_data["end_date"])
        self.assertEqual(data["challenge"], self.serializer_data["challenge"])
        self.assertEqual(
            data["max_submissions_per_day"],
            self.serializer_data["max_submissions_per_day"],
        )
        self.assertEqual(
            data["max_submissions_per_month"],
            self.serializer_data["max_submissions_per_month"],
        )
        self.assertEqual(
            data["max_submissions"], self.serializer_data["max_submissions"]
        )
        self.assertEqual(data["is_public"], self.serializer_data["is_public"])
        self.assertEqual(data["codename"], self.serializer_data["codename"])
        self.assertEqual(
            data["test_annotation"], self.serializer_data["test_annotation"]
        )
        self.assertEqual(data["is_active"], self.serializer_data["is_active"])
        self.assertEqual(data["slug"], self.serializer_data["slug"])
        self.assertEqual(
            data["environment_image"],
            self.serializer_data["environment_image"],
        )

    def test_challenge_phase_create_serializer_with_invalid_data(self):
        serializer = ChallengePhaseCreateSerializer(data=self.serializer_data)
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            set(serializer.errors), set(["test_annotation", "slug"])
        )


class ChallengeLeaderboardSerializerTests(TestCase):
    def setUp(self):
        self.obj = MagicMock()
        self.serializer = PWCChallengeLeaderboardSerializer()

    def test_get_challenge_id(self):
        """Test case for get_challenge_id function."""
        self.obj.phase_split.challenge_phase.challenge.id = 1
        result = self.serializer.get_challenge_id(self.obj)
        self.assertEqual(result, 1)

    def test_get_leaderboard_decimal_precision(self):
        """Test case for get_leaderboard_decimal_precision function."""
        self.obj.phase_split.leaderboard_decimal_precision = 2
        result = self.serializer.get_leaderboard_decimal_precision(self.obj)
        self.assertEqual(result, 2)

    def test_get_is_leaderboard_order_descending(self):
        """Test case for get_is_leaderboard_order_descending function."""
        self.obj.phase_split.is_leaderboard_order_descending = True
        result = self.serializer.get_is_leaderboard_order_descending(self.obj)
        self.assertTrue(result)

    def test_get_leaderboard(self):
        """Test case for get_leaderboard function."""
        leaderboard_schema = {
            "default_order_by": "accuracy",
            "labels": ["accuracy", "loss", "f1_score"],
        }
        self.obj.phase_split.leaderboard.schema = leaderboard_schema

        result = self.serializer.get_leaderboard(self.obj)
        self.assertEqual(result, ["accuracy", "loss", "f1_score"])


class LeaderboardDataSerializerTests(TestCase):
    """Cover the context-injection branch of ``__init__``.

    Note there are two ``LeaderboardDataSerializer`` classes in the codebase.
    The one in ``jobs.serializers`` is covered by
    ``tests/unit/jobs/test_serializer.py``; this is the ``challenges`` one,
    whose ``__init__`` copies primary keys out of ``context`` into ``data``.

    Deliberately no ``django_db`` marker, unlike its neighbours: this path
    only reads ``.pk`` off the objects handed to it, so leaving the marker
    off makes pytest-django fail the test if it ever starts touching the
    database.
    """

    def test_init_copies_context_primary_keys_into_data(self):
        data = {"result": [1, 2]}

        LeaderboardDataSerializer(
            data=data,
            context={
                "challenge_phase_split": Mock(pk=7),
                "submission": Mock(pk=11),
            },
        )

        # __init__ mutates the caller's dict in place.
        self.assertEqual(data["challenge_phase_split"], 7)
        self.assertEqual(data["submission"], 11)
        self.assertEqual(data["result"], [1, 2])

    def test_init_without_context_leaves_data_untouched(self):
        data = {"result": [3]}

        LeaderboardDataSerializer(data=data)

        self.assertEqual(data, {"result": [3]})

    def test_init_with_empty_context_leaves_data_untouched(self):
        # An empty context is falsy, so neither inner branch may fire.
        data = {"result": [4]}

        LeaderboardDataSerializer(data=data, context={})

        self.assertEqual(data, {"result": [4]})


@pytest.mark.django_db
class UserInvitationSerializerTests(TestCase):
    def setUp(self):
        # Set up any common objects you need
        self.user = User.objects.create(username="testuser")
        self.challengeHostTeam = ChallengeHostTeam.objects.create(
            team_name="Test Team", created_by=self.user
        )
        self.challenge = Challenge.objects.create(
            title="Test Challenge",
            creator=self.challengeHostTeam,
        )
        self.obj = Mock(challenge=self.challenge, user=self.user)
        self.serializer = UserInvitationSerializer()

    def test_get_challenge_title(self):
        result = self.serializer.get_challenge_title(self.obj)
        self.assertEqual(result, "Test Challenge")

    def test_get_challenge_host_team_name(self):
        # Assuming creator has a team_name attribute
        self.user.team_name = "Test Team"
        result = self.serializer.get_challenge_host_team_name(self.obj)
        self.assertEqual(result, "Test Team")

    def test_get_user_details(self):
        # Mock the serializer output
        with mockpatch(
            "challenges.serializers.UserDetailsSerializer"
        ) as mock_serializer:
            mock_serializer.return_value.data = {"username": "testuser"}
            result = self.serializer.get_user_details(self.obj)
            self.assertEqual(result, {"username": "testuser"})


@pytest.mark.django_db
class ChallengeInvitationAcceptSerializerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(
            username="inviteuser", email="invite@test.com"
        )
        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Host Team", created_by=self.user
        )
        self.challenge = Challenge.objects.create(
            title="Invite Challenge",
            creator=self.challenge_host_team,
        )
        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )
        self.invitation = UserInvitation.objects.create(
            email="invite@test.com",
            invitation_key="test-invitation-key",
            status=UserInvitation.PENDING,
            challenge=self.challenge,
            user=self.user,
            invited_by=self.challenge_host,
        )
        self.serializer = ChallengeInvitationAcceptSerializer()

    def test_get_challenge_title(self):
        result = self.serializer.get_challenge_title(self.invitation)
        self.assertEqual(result, "Invite Challenge")

    def test_get_challenge_host_team_name(self):
        result = self.serializer.get_challenge_host_team_name(self.invitation)
        self.assertEqual(result, "Host Team")

    def test_get_user_details(self):
        result = self.serializer.get_user_details(self.invitation)
        self.assertEqual(result, {"username": "inviteuser"})


@pytest.mark.django_db
class ChallengeInvitationRegisterSerializerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(
            username="registeruser",
            email="register@test.com",
            first_name="",
            last_name="",
        )

    def test_validate_accepts_strong_password(self):
        serializer = ChallengeInvitationRegisterSerializer(
            data={
                "first_name": "Jane",
                "last_name": "Doe",
                "password": "CompletelyUnrelatedPass9!",
            },
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_validate_rejects_password_similar_to_submitted_first_name(self):
        serializer = ChallengeInvitationRegisterSerializer(
            data={
                "first_name": "Similarname",
                "password": "Similarname123!",
            },
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("password", serializer.errors)


@pytest.mark.django_db
class AddSponsorsToChallengeTests(TestCase):
    def setUp(self):
        self.User = User.objects.create(username="testuser")
        self.challengeHostTeam = ChallengeHostTeam.objects.create(
            team_name="Test Team", created_by=self.User
        )
        self.challenge = Challenge.objects.create(
            title="Test Challenge", creator=self.challengeHostTeam
        )
        self.yaml_file_data = {
            "sponsors": [
                {"name": "Test Sponsor", "website": "https://testsponsor.com"}
            ]
        }

    @mockpatch(
        "challenges.utils.ChallengeSponsorSerializer"
    )  # Mock the serializer
    def test_serializer_valid(self, MockChallengeSponsorSerializer):
        # Mocking the serializer instance and its methods
        mock_serializer = MockChallengeSponsorSerializer.return_value
        mock_serializer.is_valid.return_value = (
            True  # Simulate a valid serializer
        )

        # Call the function with the real challenge object
        result = add_sponsors_to_challenge(self.yaml_file_data, self.challenge)

        # Assertions
        # Ensure save is called on the serializer
        mock_serializer.save.assert_called_once()
        self.assertTrue(
            self.challenge.has_sponsors
        )  # Ensure has_sponsors is set to True
        # Refresh the challenge instance from the database
        self.challenge.refresh_from_db()
        self.assertTrue(
            self.challenge.has_sponsors
        )  # Check again after refreshing

        # Ensure the function does not return any error response (meaning it
        # worked correctly)
        self.assertIsNone(result)


class TestChallengePhaseSerializer(TestCase):
    def test_challenge_phase_serializer_sets_challenge_in_data(self):
        mock_challenge = MagicMock()
        mock_challenge.pk = 123

        context = {"challenge": mock_challenge}
        data = {}

        serializer = ChallengePhaseSerializer(data=data, context=context)
        assert serializer.initial_data["challenge"] == 123


@pytest.mark.django_db
class TestChallengeConfigSerializerGetConfig(APITestCase):
    """Tests for ChallengeConfigSerializer.get_config class method."""

    def setUp(self):
        self.user = User.objects.create(
            username="testuser",
            email="testuser@test.com",
            password="secret_password",
        )

        EmailAddress.objects.create(
            user=self.user,
            email="testuser@test.com",
            primary=True,
            verified=True,
        )

        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Test Challenge Host Team", created_by=self.user
        )

        self.challenge = Challenge.objects.create(
            title="Test Challenge",
            short_description="Short description",
            description="Description",
            terms_and_conditions="Terms",
            submission_guidelines="Guidelines",
            creator=self.challenge_host_team,
            published=False,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            github_repository="testuser/test-repo",
        )

        self.mock_request = MagicMock()
        self.mock_request.user = self.user

        self.mock_data = {
            "zip_configuration": SimpleUploadedFile(
                "test.zip",
                b"test content",
                content_type="application/zip",
            ),
            "user": self.user.pk,
        }

    def test_get_config_returns_create_serializer_when_no_challenge(self):
        """Test that get_config returns a create serializer when challenge_queryset is empty."""
        empty_queryset = Challenge.objects.none()

        serializer = ChallengeConfigSerializer.get_config(
            empty_queryset, self.mock_data, self.mock_request
        )

        # Serializer should have no instance (create mode)
        self.assertIsNone(serializer.instance)

    def test_get_config_returns_create_serializer_when_no_existing_config(
        self,
    ):
        """Test that get_config returns a create serializer when challenge exists but no config."""
        challenge_queryset = Challenge.objects.filter(pk=self.challenge.pk)

        # Ensure no ChallengeConfiguration exists for this challenge
        ChallengeConfiguration.objects.filter(
            challenge=self.challenge
        ).delete()

        serializer = ChallengeConfigSerializer.get_config(
            challenge_queryset, self.mock_data, self.mock_request
        )

        # Serializer should have no instance (create mode)
        self.assertIsNone(serializer.instance)

    def test_get_config_returns_update_serializer_when_config_exists(self):
        """Test that get_config returns an update serializer when config exists."""
        # Create an existing ChallengeConfiguration
        existing_config = ChallengeConfiguration.objects.create(
            user=self.user,
            challenge=self.challenge,
            zip_configuration=SimpleUploadedFile(
                "existing.zip",
                b"existing content",
                content_type="application/zip",
            ),
        )

        challenge_queryset = Challenge.objects.filter(pk=self.challenge.pk)

        serializer = ChallengeConfigSerializer.get_config(
            challenge_queryset, self.mock_data, self.mock_request
        )

        # Serializer should have the existing instance (update mode)
        self.assertIsNotNone(serializer.instance)
        self.assertEqual(serializer.instance.pk, existing_config.pk)

    def test_get_config_updates_existing_config_on_save(self):
        """Test that saving the serializer updates existing config instead of creating new."""
        # Create an existing ChallengeConfiguration
        existing_config = ChallengeConfiguration.objects.create(
            user=self.user,
            challenge=self.challenge,
            zip_configuration=SimpleUploadedFile(
                "existing.zip",
                b"existing content",
                content_type="application/zip",
            ),
        )
        initial_config_count = ChallengeConfiguration.objects.filter(
            challenge=self.challenge
        ).count()

        challenge_queryset = Challenge.objects.filter(pk=self.challenge.pk)

        new_zip_data = {
            "zip_configuration": SimpleUploadedFile(
                "updated.zip",
                b"updated content",
                content_type="application/zip",
            ),
            "user": self.user.pk,
        }

        serializer = ChallengeConfigSerializer.get_config(
            challenge_queryset, new_zip_data, self.mock_request
        )

        self.assertTrue(serializer.is_valid())
        saved_config = serializer.save()

        # Should be the same config object (updated, not new)
        self.assertEqual(saved_config.pk, existing_config.pk)

        # Count should remain the same
        final_config_count = ChallengeConfiguration.objects.filter(
            challenge=self.challenge
        ).count()
        self.assertEqual(initial_config_count, final_config_count)
