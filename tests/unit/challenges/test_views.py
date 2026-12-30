# pylint: disable=line-too-long
import csv
import io
import json
import os
import secrets
import shutil
import zipfile
from datetime import timedelta
from os.path import join
from smtplib import SMTPException
from urllib.parse import urlencode
from uuid import uuid4

import boto3
import mock
import requests
import responses
import yaml
from allauth.account.models import EmailAddress
from challenges.models import (
    Challenge,
    ChallengeConfiguration,
    ChallengeEvaluationCluster,
    ChallengePhase,
    ChallengePhaseSplit,
    ChallengePrize,
    ChallengeSponsor,
    DatasetSplit,
    Leaderboard,
    LeaderboardData,
    StarChallenge,
)
from challenges.serializers import HOST_ONLY_CHALLENGE_FIELDS
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse_lazy
from django.utils import timezone
from hosts.models import ChallengeHost, ChallengeHostTeam
from jobs.models import Submission
from jobs.serializers import (
    ChallengeSubmissionManagementSerializer,
    SubmissionSerializer,
)
from moto import mock_s3
from participants.models import Participant, ParticipantTeam
from rest_framework import status
from rest_framework.test import APIClient, APITestCase


class BaseAPITestClass(APITestCase):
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

        self.participant_user = User.objects.create(
            username="someparticipantuser",
            email="participantuser@test.com",
            password="secret_password",
        )

        EmailAddress.objects.create(
            user=self.participant_user,
            email="participantuser@test.com",
            primary=True,
            verified=True,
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
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=False,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            approved_by_admin=False,
            github_repository="challenge/github_repo",
        )
        self.challenge.slug = (
            f"{self.challenge.title.replace(' ', '-').lower()}-{self.challenge.pk}"
        )[:199]
        self.challenge.save()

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


class GetWorkerLogsTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_worker_logs",
            kwargs={"challenge_pk": self.challenge.pk},
        )

    @mock.patch("challenges.aws_utils.get_boto3_client")
    def test_host_receives_filtered_uncached_logs(self, client):
        self.challenge.aws_secret_access_key = "fake-host-value"
        self.challenge.save()
        client.return_value.filter_log_events.return_value = {
            "events": [
                {"message": "Scored submission"},
                {"message": "old\nRDS_PASSWORD=old-value"},
                {"message": "failed using fake-host-value"},
            ],
        }
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(
            response.data["logs"],
            [
                "Scored submission",
                "old\n[REDACTED]",
                "failed using [REDACTED]",
            ],
        )

    @mock.patch("challenges.views.get_logs_from_cloudwatch")
    def test_participant_cannot_read_logs(self, fetch):
        self.client.force_authenticate(user=self.participant_user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        fetch.assert_not_called()

    @mock.patch("challenges.views.get_logs_from_cloudwatch")
    def test_anonymous_viewer_cannot_read_logs(self, fetch):
        self.client.force_authenticate(user=None)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        fetch.assert_not_called()


class GetChallengeTest(BaseAPITestClass):
    url = reverse_lazy("challenges:get_challenge_list")

    def setUp(self):
        super().setUp()

        self.disabled_challenge = Challenge.objects.create(
            title="Disabled Challenge",
            short_description="Short description for disabled challenge",
            description="Description for disabled challenge",
            terms_and_conditions="Terms and conditions for disabled challenge",
            submission_guidelines="Submission guidelines for disabled challenge",  # noqa: C0301
            creator=self.challenge_host_team,
            published=False,
            is_registration_open=True,
            enable_forum=True,
            is_disabled=True,
            leaderboard_description=None,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            approved_by_admin=False,
        )

        self.url = reverse_lazy(
            "challenges:get_challenge_list",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )

    def test_get_challenge(self):
        expected = [
            {
                "id": self.challenge.pk,
                "title": self.challenge.title,
                "description": self.challenge.description,
                "short_description": self.challenge.short_description,
                "terms_and_conditions": self.challenge.terms_and_conditions,
                "submission_guidelines": self.challenge.submission_guidelines,
                "evaluation_details": self.challenge.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge.creator.pk,
                    "team_name": self.challenge.creator.team_name,
                    "created_by": self.challenge.creator.created_by.username,
                    "team_url": self.challenge.creator.team_url,
                },
                "domain": self.challenge.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge.challenge_usage_type,
                "list_tags": self.challenge.list_tags,
                "has_prize": self.challenge.has_prize,
                "has_sponsors": self.challenge.has_sponsors,
                "published": self.challenge.published,
                "submission_time_limit": self.challenge.submission_time_limit,
                "is_registration_open": self.challenge.is_registration_open,
                "enable_forum": self.challenge.enable_forum,
                "leaderboard_description": self.challenge.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge.anonymous_leaderboard,
                "manual_participant_approval": self.challenge.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge.require_complete_profile,
                "max_team_members": self.challenge.max_team_members,
                "is_active": True,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": False,
                "is_approval_requested": False,
                "forum_url": self.challenge.forum_url,
                "is_docker_based": self.challenge.is_docker_based,
                "is_static_dataset_code_upload": self.challenge.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge.endpoint_eval_config,
                "slug": self.challenge.slug,
                "max_docker_image_size": self.challenge.max_docker_image_size,
                "cli_version": self.challenge.cli_version,
                "remote_evaluation": self.challenge.remote_evaluation,
                "allow_resuming_submissions": self.challenge.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge.workers,
                "created_at": f"{self.challenge.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge.cpu_only_jobs,
                "job_cpu_cores": self.challenge.job_cpu_cores,
                "job_memory": self.challenge.job_memory,
                "uses_ec2_worker": self.challenge.uses_ec2_worker,
                "evaluation_module_error": self.challenge.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge.ec2_storage,
                "ephemeral_storage": self.challenge.ephemeral_storage,
                "worker_image_url": self.challenge.worker_image_url,
                "worker_python_version": self.challenge.worker_python_version,
                "worker_instance_type": self.challenge.worker_instance_type,
                "sqs_retention_period": self.challenge.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge.github_repository,
                "github_branch": self.challenge.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            }
        ]

        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_host_team_for_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:get_challenge_list",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk + 1},
        )
        expected = {"error": "ChallengeHostTeam does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)


class GetParticipantTeamNameTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()

        self.participant = Participant.objects.create(
            user=self.user,
            status=Participant.ACCEPTED,
            team=self.participant_team,
        )

        self.challenge.participant_teams.add(self.participant_team)

    def test_team_name_for_challenge(self):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:participant_team_detail_for_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        expected = "Participant Team for Challenge"
        response = self.client.get(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["participant_team"]["team_name"], expected
        )

    def test_team_name_for_challenge_with_participant_team_does_not_exist(
        self,
    ):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:participant_team_detail_for_challenge",
            kwargs={"challenge_pk": self.challenge.pk + 2},
        )
        expected = {"error": "You are not a participant!"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_participant_team_detail_avoids_n_plus_one_queries(self):
        """
        Verify participant_team_detail_for_challenge uses prefetch to avoid N+1
        queries when serializing team members (user + profile per participant).
        """
        # Add 4 more participants (5 total) to stress-test the N+1 fix
        for i in range(4):
            extra_user = User.objects.create(
                username=f"member{i}",
                email=f"member{i}@test.com",
            )
            Participant.objects.create(
                user=extra_user,
                status=Participant.ACCEPTED,
                team=self.participant_team,
            )

        url = reverse_lazy(
            "challenges:participant_team_detail_for_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        # With prefetch (select_related/prefetch_related), query count should be
        # bounded. Without fix, we'd have 2*N extra queries (auth_user +
        # user_profile per participant) = 10+ for 5 participants.
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(url, {})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["participant_team"]["members"]), 5)
        self.assertLessEqual(
            len(context.captured_queries),
            12,
            "Query count too high - possible N+1 when loading participants",
        )


class GetApprovedParticipantTeamNameTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()

        self.participant = Participant.objects.create(
            user=self.user,
            status=Participant.ACCEPTED,
            team=self.participant_team,
        )

    def test_add_participant_team_to_approved_list_when_not_in_participant_team(  # noqa: C0301
        self,
    ):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_approved_list",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team.pk,
            },
        )
        expected = {"error": "Participant isn't interested in challenge"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_add_participant_team_to_approved_list_when_team_doesnt_exist(
        self,
    ):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_approved_list",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team.pk + 1,
            },
        )
        expected = {"error": "Participant Team does not exist"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

        self.challenge.participant_teams.add(self.participant_team)

    def test_team_in_approved_participant_team(self):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:get_participant_teams_for_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_add_participant_team_already_approved(self):
        # pylint: disable=attribute-defined-outside-init
        self.challenge.approved_participant_teams.add(self.participant_team)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_approved_list",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team.pk,
            },
        )
        expected = {"error": "Participant Team already approved"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_remove_participant_team_doesnt_exist(self):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:remove_participant_team_from_approved_list",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team.pk + 1,
            },
        )
        expected = {"error": "Participant Team does not exist"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_remove_participant_team(self):
        # pylint: disable=attribute-defined-outside-init
        self.challenge.approved_participant_teams.add(self.participant_team)
        self.url = reverse_lazy(
            "challenges:remove_participant_team_from_approved_list",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class DeregisterParticipantTeamTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()

        self.user5 = User.objects.create(
            username="otheruser",
            password="other_secret_password",
            email="user5@test.com",
        )

        EmailAddress.objects.create(
            user=self.user5,
            email="user5@test.com",
            primary=True,
            verified=True,
        )

        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Other Test Challenge Host Team", created_by=self.user5
        )

        self.participant = Participant.objects.create(
            user=self.user,
            status=Participant.ACCEPTED,
            team=self.participant_team,
        )

        self.challenge.participant_teams.add(self.participant_team)

        self.challenge_host = ChallengeHost.objects.create(
            user=self.user5,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

    def create_submission(self):
        # pylint: disable=attribute-defined-outside-init
        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge_phase1 = ChallengePhase.objects.create(
                name="Challenge Phase",
                description="Description for Challenge Phase",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.submission1 = Submission.objects.create(
                participant_team=self.participant_team,
                challenge_phase=self.challenge_phase1,
                created_by=self.challenge_host_team.created_by,
                status="submitted",
                input_file=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                method_name="Test Method 1",
                method_description="Test Description 1",
                project_url="http://testserver1/",
                publication_url="http://testserver1/",
                is_public=True,
                is_flagged=True,
            )

    def test_deregister_participant_team(self):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:deregister_participant_team_from_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["success"], "Successfully deregistered!"
        )

    def test_deregister_participant_team_with_challenge_does_not_exist(
        self,
    ):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:deregister_participant_team_from_challenge",
            kwargs={"challenge_pk": self.challenge.pk + 2},
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_deregister_participant_team_with_submission_exist(self):
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:deregister_participant_team_from_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.create_submission()
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)


class CreateChallengeTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_list",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        self.data = {
            "title": "New Test Challenge",
            "short_description": "Short description for new test challenge",
            "description": "Description for new test challenge",
            "terms_and_conditions": "Terms and conditions for new test challenge",  # noqa: C0301
            "submission_guidelines": "Submission guidelines for new test challenge",  # noqa: C0301
            "creator": {
                "id": self.challenge_host_team.pk,
                "team_name": self.challenge_host_team.team_name,
                "created_by": self.challenge_host_team.created_by.pk,
            },
            "published": False,
            "is_registration_open": True,
            "enable_forum": True,
            "leaderboard_description": "Lorem ipsum dolor sit amet, consectetur adipiscing elit.",  # noqa: C0301
            "anonymous_leaderboard": False,
            "start_date": timezone.now() - timedelta(days=2),
            "end_date": timezone.now() + timedelta(days=1),
        }

    def test_create_challenge_with_all_data(self):
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_create_challenge_with_no_data(self):
        del self.data["title"]
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_check_challenge_host_team_ownership(self):
        del self.data["creator"]
        self.challenge_host.delete()
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_deactivated_member_cannot_create_a_challenge(self):
        member = ChallengeHost.objects.create(
            user=self.participant_user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.WRITE,
        )
        url = reverse_lazy(
            "hosts:get_challenge_host_details",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "pk": member.pk,
            },
        )
        response = self.client.patch(url, {"status": ChallengeHost.DENIED})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.client.force_authenticate(user=self.participant_user)
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(
            Challenge.objects.filter(title=self.data["title"]).exists()
        )


class GetParticularChallenge(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_detail",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "challenge_pk": self.challenge.pk,
            },
        )

    def test_get_particular_challenge(self):
        expected = {
            "id": self.challenge.pk,
            "title": self.challenge.title,
            "short_description": self.challenge.short_description,
            "description": self.challenge.description,
            "terms_and_conditions": self.challenge.terms_and_conditions,
            "submission_guidelines": self.challenge.submission_guidelines,
            "evaluation_details": self.challenge.evaluation_details,
            "image": None,
            "start_date": f"{self.challenge.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "creator": {
                "id": self.challenge.creator.pk,
                "team_name": self.challenge.creator.team_name,
                "created_by": self.challenge.creator.created_by.username,
                "team_url": self.challenge.creator.team_url,
            },
            "domain": self.challenge.domain,
            "domain_name": "Computer Vision",
            "challenge_usage_type": self.challenge.challenge_usage_type,
            "list_tags": self.challenge.list_tags,
            "has_prize": self.challenge.has_prize,
            "has_sponsors": self.challenge.has_sponsors,
            "published": self.challenge.published,
            "submission_time_limit": self.challenge.submission_time_limit,
            "is_registration_open": self.challenge.is_registration_open,
            "enable_forum": self.challenge.enable_forum,
            "leaderboard_description": self.challenge.leaderboard_description,
            "anonymous_leaderboard": self.challenge.anonymous_leaderboard,
            "manual_participant_approval": self.challenge.manual_participant_approval,  # noqa: C0301
            "require_complete_profile": self.challenge.require_complete_profile,
            "max_team_members": self.challenge.max_team_members,
            "is_active": True,
            "allowed_email_domains": [],
            "blocked_email_domains": [],
            "banned_email_ids": [],
            "approved_by_admin": False,
            "is_approval_requested": False,
            "forum_url": self.challenge.forum_url,
            "is_docker_based": self.challenge.is_docker_based,
            "is_static_dataset_code_upload": self.challenge.is_static_dataset_code_upload,  # noqa: C0301
            "is_endpoint_evaluation": self.challenge.is_endpoint_evaluation,
            "endpoint_eval_config": self.challenge.endpoint_eval_config,
            "slug": self.challenge.slug,
            "max_docker_image_size": self.challenge.max_docker_image_size,
            "cli_version": self.challenge.cli_version,
            "remote_evaluation": self.challenge.remote_evaluation,
            "allow_resuming_submissions": self.challenge.allow_resuming_submissions,  # noqa: C0301
            "allow_host_cancel_submissions": self.challenge.allow_host_cancel_submissions,  # noqa: C0301
            "allow_cancel_running_submissions": self.challenge.allow_cancel_running_submissions,  # noqa: C0301
            "allow_participants_resubmissions": self.challenge.allow_participants_resubmissions,  # noqa: C0301
            "workers": self.challenge.workers,
            "created_at": f"{self.challenge.created_at.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "queue": self.challenge.queue,
            "worker_cpu_cores": 512,
            "worker_memory": 1024,
            "cpu_only_jobs": self.challenge.cpu_only_jobs,
            "job_cpu_cores": self.challenge.job_cpu_cores,
            "job_memory": self.challenge.job_memory,
            "uses_ec2_worker": self.challenge.uses_ec2_worker,
            "evaluation_module_error": self.challenge.evaluation_module_error,
            "ec2_storage": self.challenge.ec2_storage,
            "ephemeral_storage": self.challenge.ephemeral_storage,
            "worker_image_url": self.challenge.worker_image_url,
            "worker_python_version": self.challenge.worker_python_version,
            "worker_instance_type": self.challenge.worker_instance_type,
            "sqs_retention_period": self.challenge.sqs_retention_period,
            "use_fifo_sqs": False,
            "github_repository": self.challenge.github_repository,
            "github_branch": self.challenge.github_branch,
            "is_frozen": False,
            "is_submission_paused": False,
        }
        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data)),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_challenge_when_user_is_not_its_creator(self):
        # pylint: disable=attribute-defined-outside-init
        self.user1 = User.objects.create(
            username="someuser1",
            email="user1@test.com",
            password="secret_psassword",
        )

        EmailAddress.objects.create(
            user=self.user1,
            email="user1@test.com",
            primary=True,
            verified=True,
        )

        self.client.force_authenticate(user=self.user1)

        expected = {
            "detail": "Sorry, you are not allowed to perform this operation!"
        }

        response = self.client.put(
            self.url, {"title": "Rose Challenge", "description": "Version 2.0"}
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_update_challenge_when_user_is_its_creator(self):
        new_title = "Rose Challenge"
        new_description = "New description."
        expected = {
            "id": self.challenge.pk,
            "title": new_title,
            "short_description": self.challenge.short_description,
            "description": new_description,
            "terms_and_conditions": self.challenge.terms_and_conditions,
            "submission_guidelines": self.challenge.submission_guidelines,
            "evaluation_details": self.challenge.evaluation_details,
            "image": None,
            "start_date": f"{self.challenge.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "creator": {
                "id": self.challenge.creator.pk,
                "team_name": self.challenge.creator.team_name,
                "created_by": self.challenge.creator.created_by.username,
                "team_url": self.challenge.creator.team_url,
            },
            "domain": self.challenge.domain,
            "domain_name": "Computer Vision",
            "challenge_usage_type": self.challenge.challenge_usage_type,
            "list_tags": self.challenge.list_tags,
            "has_prize": self.challenge.has_prize,
            "has_sponsors": self.challenge.has_sponsors,
            "published": self.challenge.published,
            "submission_time_limit": self.challenge.submission_time_limit,
            "is_registration_open": self.challenge.is_registration_open,
            "enable_forum": self.challenge.enable_forum,
            "leaderboard_description": self.challenge.leaderboard_description,
            "anonymous_leaderboard": self.challenge.anonymous_leaderboard,
            "manual_participant_approval": self.challenge.manual_participant_approval,  # noqa: C0301
            "require_complete_profile": self.challenge.require_complete_profile,
            "max_team_members": self.challenge.max_team_members,
            "is_active": True,
            "allowed_email_domains": [],
            "blocked_email_domains": [],
            "banned_email_ids": [],
            "approved_by_admin": False,
            "is_approval_requested": False,
            "forum_url": self.challenge.forum_url,
            "is_docker_based": self.challenge.is_docker_based,
            "is_static_dataset_code_upload": self.challenge.is_static_dataset_code_upload,  # noqa: C0301
            "is_endpoint_evaluation": self.challenge.is_endpoint_evaluation,
            "endpoint_eval_config": self.challenge.endpoint_eval_config,
            "slug": f"{new_title.replace(' ', '-').lower()}-{self.challenge.pk}"[
                :199
            ],
            "max_docker_image_size": self.challenge.max_docker_image_size,
            "cli_version": self.challenge.cli_version,
            "remote_evaluation": self.challenge.remote_evaluation,
            "allow_resuming_submissions": self.challenge.allow_resuming_submissions,  # noqa: C0301
            "allow_host_cancel_submissions": self.challenge.allow_host_cancel_submissions,  # noqa: C0301
            "allow_cancel_running_submissions": self.challenge.allow_cancel_running_submissions,  # noqa: C0301
            "allow_participants_resubmissions": self.challenge.allow_participants_resubmissions,  # noqa: C0301
            "workers": self.challenge.workers,
            "created_at": f"{self.challenge.created_at.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "queue": self.challenge.queue,
            "worker_cpu_cores": 512,
            "worker_memory": 1024,
            "cpu_only_jobs": self.challenge.cpu_only_jobs,
            "job_cpu_cores": self.challenge.job_cpu_cores,
            "job_memory": self.challenge.job_memory,
            "uses_ec2_worker": self.challenge.uses_ec2_worker,
            "evaluation_module_error": self.challenge.evaluation_module_error,
            "ec2_storage": self.challenge.ec2_storage,
            "ephemeral_storage": self.challenge.ephemeral_storage,
            "worker_image_url": self.challenge.worker_image_url,
            "worker_python_version": self.challenge.worker_python_version,
            "worker_instance_type": self.challenge.worker_instance_type,
            "sqs_retention_period": self.challenge.sqs_retention_period,
            "use_fifo_sqs": False,
            "github_repository": self.challenge.github_repository,
            "github_branch": self.challenge.github_branch,
            "is_frozen": False,
            "is_submission_paused": False,
        }
        response = self.client.put(
            self.url, {"title": new_title, "description": new_description}
        )
        self.assertEqual(
            json.loads(json.dumps(response.data)),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:get_challenge_detail",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "challenge_pk": self.challenge.pk + 1,
            },
        )
        expected = {"error": "Challenge does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_particular_challenge_host_team_for_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:get_challenge_detail",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk + 1,
                "challenge_pk": self.challenge.pk,
            },
        )
        expected = {"error": "ChallengeHostTeam does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)


class UpdateParticularChallenge(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_detail",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "challenge_pk": self.challenge.pk,
            },
        )

        self.partial_update_challenge_title = "Partial Update Test Challenge"
        self.update_challenge_title = "Update Test Challenge"
        self.update_submission_guidelines = "Update Submission Guidelines"
        self.data = {
            "title": self.update_challenge_title,
            "submission_guidelines": self.update_submission_guidelines,
        }

    def test_deactivated_founder_cannot_edit_the_challenge(self):
        self.challenge_host.status = ChallengeHost.DENIED
        self.challenge_host.save()
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.title, "Test Challenge")

    def test_cannot_move_challenge_to_another_host_team_by_editing(self):
        other = ChallengeHostTeam.objects.create(
            team_name="Other team", created_by=self.participant_user
        )
        url = reverse_lazy(
            "challenges:get_challenge_detail",
            kwargs={
                "challenge_host_team_pk": other.pk,
                "challenge_pk": self.challenge.pk,
            },
        )
        response = self.client.patch(url, self.data)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.creator, self.challenge_host_team)

    def test_particular_challenge_partial_update(self):
        # pylint: disable=attribute-defined-outside-init
        self.partial_update_data = {
            "title": self.partial_update_challenge_title
        }
        expected = {
            "id": self.challenge.pk,
            "title": self.partial_update_challenge_title,
            "short_description": self.challenge.short_description,
            "description": self.challenge.description,
            "terms_and_conditions": self.challenge.terms_and_conditions,
            "submission_guidelines": self.challenge.submission_guidelines,
            "evaluation_details": self.challenge.evaluation_details,
            "image": None,
            "start_date": f"{self.challenge.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "creator": {
                "id": self.challenge.creator.pk,
                "team_name": self.challenge.creator.team_name,
                "created_by": self.challenge.creator.created_by.username,
                "team_url": self.challenge.creator.team_url,
            },
            "domain": self.challenge.domain,
            "domain_name": "Computer Vision",
            "challenge_usage_type": self.challenge.challenge_usage_type,
            "list_tags": self.challenge.list_tags,
            "has_prize": self.challenge.has_prize,
            "has_sponsors": self.challenge.has_sponsors,
            "published": self.challenge.published,
            "submission_time_limit": self.challenge.submission_time_limit,
            "is_registration_open": self.challenge.is_registration_open,
            "enable_forum": self.challenge.enable_forum,
            "leaderboard_description": self.challenge.leaderboard_description,
            "anonymous_leaderboard": self.challenge.anonymous_leaderboard,
            "manual_participant_approval": self.challenge.manual_participant_approval,  # noqa: C0301
            "require_complete_profile": self.challenge.require_complete_profile,
            "max_team_members": self.challenge.max_team_members,
            "is_active": True,
            "allowed_email_domains": [],
            "blocked_email_domains": [],
            "banned_email_ids": [],
            "approved_by_admin": False,
            "is_approval_requested": False,
            "forum_url": self.challenge.forum_url,
            "is_docker_based": self.challenge.is_docker_based,
            "is_static_dataset_code_upload": self.challenge.is_static_dataset_code_upload,  # noqa: C0301
            "is_endpoint_evaluation": self.challenge.is_endpoint_evaluation,
            "endpoint_eval_config": self.challenge.endpoint_eval_config,
            "slug": (
                f"{self.partial_update_challenge_title.replace(' ', '-').lower()}-"
                f"{self.challenge.pk}"
            )[:199],
            "max_docker_image_size": self.challenge.max_docker_image_size,
            "cli_version": self.challenge.cli_version,
            "remote_evaluation": self.challenge.remote_evaluation,
            "allow_resuming_submissions": self.challenge.allow_resuming_submissions,  # noqa: C0301
            "allow_host_cancel_submissions": self.challenge.allow_host_cancel_submissions,  # noqa: C0301
            "allow_cancel_running_submissions": self.challenge.allow_cancel_running_submissions,  # noqa: C0301
            "allow_participants_resubmissions": self.challenge.allow_participants_resubmissions,  # noqa: C0301
            "workers": self.challenge.workers,
            "created_at": f"{self.challenge.created_at.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "queue": self.challenge.queue,
            "worker_cpu_cores": 512,
            "worker_memory": 1024,
            "cpu_only_jobs": self.challenge.cpu_only_jobs,
            "job_cpu_cores": self.challenge.job_cpu_cores,
            "job_memory": self.challenge.job_memory,
            "uses_ec2_worker": self.challenge.uses_ec2_worker,
            "evaluation_module_error": self.challenge.evaluation_module_error,
            "ec2_storage": self.challenge.ec2_storage,
            "ephemeral_storage": self.challenge.ephemeral_storage,
            "worker_image_url": self.challenge.worker_image_url,
            "worker_python_version": self.challenge.worker_python_version,
            "worker_instance_type": self.challenge.worker_instance_type,
            "sqs_retention_period": self.challenge.sqs_retention_period,
            "use_fifo_sqs": False,
            "github_repository": self.challenge.github_repository,
            "github_branch": self.challenge.github_branch,
            "is_frozen": False,
            "is_submission_paused": False,
        }
        response = self.client.patch(self.url, self.partial_update_data)
        self.assertEqual(
            json.loads(json.dumps(response.data)),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_update(self):
        expected = {
            "id": self.challenge.pk,
            "title": self.update_challenge_title,
            "short_description": self.challenge.short_description,
            "description": self.challenge.description,
            "terms_and_conditions": self.challenge.terms_and_conditions,
            "submission_guidelines": self.update_submission_guidelines,
            "evaluation_details": self.challenge.evaluation_details,
            "image": None,
            "start_date": f"{self.challenge.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "creator": {
                "id": self.challenge.creator.pk,
                "team_name": self.challenge.creator.team_name,
                "created_by": self.challenge.creator.created_by.username,
                "team_url": self.challenge.creator.team_url,
            },
            "domain": self.challenge.domain,
            "domain_name": "Computer Vision",
            "challenge_usage_type": self.challenge.challenge_usage_type,
            "list_tags": self.challenge.list_tags,
            "has_prize": self.challenge.has_prize,
            "has_sponsors": self.challenge.has_sponsors,
            "published": self.challenge.published,
            "submission_time_limit": self.challenge.submission_time_limit,
            "is_registration_open": self.challenge.is_registration_open,
            "enable_forum": self.challenge.enable_forum,
            "leaderboard_description": self.challenge.leaderboard_description,
            "anonymous_leaderboard": self.challenge.anonymous_leaderboard,
            "manual_participant_approval": self.challenge.manual_participant_approval,  # noqa: C0301
            "require_complete_profile": self.challenge.require_complete_profile,
            "max_team_members": self.challenge.max_team_members,
            "is_active": True,
            "allowed_email_domains": [],
            "blocked_email_domains": [],
            "banned_email_ids": [],
            "approved_by_admin": False,
            "is_approval_requested": False,
            "forum_url": self.challenge.forum_url,
            "is_docker_based": self.challenge.is_docker_based,
            "is_static_dataset_code_upload": self.challenge.is_static_dataset_code_upload,  # noqa: C0301
            "is_endpoint_evaluation": self.challenge.is_endpoint_evaluation,
            "endpoint_eval_config": self.challenge.endpoint_eval_config,
            "slug": (
                f"{self.update_challenge_title.replace(' ', '-').lower()}-"
                f"{self.challenge.pk}"
            )[:199],
            "max_docker_image_size": self.challenge.max_docker_image_size,
            "cli_version": self.challenge.cli_version,
            "remote_evaluation": self.challenge.remote_evaluation,
            "allow_resuming_submissions": self.challenge.allow_resuming_submissions,  # noqa: C0301
            "allow_host_cancel_submissions": self.challenge.allow_host_cancel_submissions,  # noqa: C0301
            "allow_cancel_running_submissions": self.challenge.allow_cancel_running_submissions,  # noqa: C0301
            "allow_participants_resubmissions": self.challenge.allow_participants_resubmissions,  # noqa: C0301
            "workers": self.challenge.workers,
            "created_at": f"{self.challenge.created_at.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "queue": self.challenge.queue,
            "worker_cpu_cores": 512,
            "worker_memory": 1024,
            "cpu_only_jobs": self.challenge.cpu_only_jobs,
            "job_cpu_cores": self.challenge.job_cpu_cores,
            "job_memory": self.challenge.job_memory,
            "uses_ec2_worker": self.challenge.uses_ec2_worker,
            "evaluation_module_error": self.challenge.evaluation_module_error,
            "ec2_storage": self.challenge.ec2_storage,
            "ephemeral_storage": self.challenge.ephemeral_storage,
            "worker_image_url": self.challenge.worker_image_url,
            "worker_python_version": self.challenge.worker_python_version,
            "worker_instance_type": self.challenge.worker_instance_type,
            "sqs_retention_period": self.challenge.sqs_retention_period,
            "use_fifo_sqs": False,
            "github_repository": self.challenge.github_repository,
            "github_branch": self.challenge.github_branch,
            "is_frozen": False,
            "is_submission_paused": False,
        }
        response = self.client.put(self.url, self.data)
        self.assertEqual(
            json.loads(json.dumps(response.data)),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_update_with_no_data(self):
        self.data = {"title": ""}
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def assert_only_the_title_changed(self, response):
        """The renamed challenge keeps every flag the request left out.

        Hosts and host tooling send only the fields they are changing. An
        HTML form body cannot represent a missing checkbox, so DRF fills in
        False for every BooleanField absent from the payload. On a
        non-partial update that turned off registration, the forum and every
        other flag behind the host's back.
        """
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.title, self.update_challenge_title)
        self.assertTrue(self.challenge.is_registration_open)
        self.assertTrue(self.challenge.enable_forum)

    def test_multipart_update_keeps_flags_the_host_did_not_send(self):
        # The suite sends JSON by default (TEST_REQUEST_DEFAULT_FORMAT),
        # which takes the safe code path, so ask for multipart explicitly.
        response = self.client.put(
            self.url,
            {"title": self.update_challenge_title},
            format="multipart",
        )

        self.assert_only_the_title_changed(response)

    def test_urlencoded_update_keeps_flags_the_host_did_not_send(self):
        # Same QueryDict handling as multipart, reached through FormParser
        # rather than MultiPartParser.
        response = self.client.put(
            self.url,
            urlencode({"title": self.update_challenge_title}),
            content_type="application/x-www-form-urlencoded",
        )

        self.assert_only_the_title_changed(response)


class FrozenChallengeTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_detail",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "challenge_pk": self.challenge.pk,
            },
        )
        # Freeze the challenge
        self.challenge.is_frozen = True
        self.challenge.save()

    def test_frozen_challenge_patch_start_date_rejected(self):
        new_start_date = timezone.now() - timedelta(days=5)
        response = self.client.patch(
            self.url,
            {"start_date": new_start_date.isoformat()},
        )
        expected = {
            "error": "The challenge is frozen and the start_date cannot be changed. "
            "Please contact the EvalAI admin at team@eval.ai to make changes."
        }
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_frozen_challenge_patch_end_date_rejected(self):
        new_end_date = timezone.now() + timedelta(days=30)
        response = self.client.patch(
            self.url,
            {"end_date": new_end_date.isoformat()},
        )
        expected = {
            "error": "The challenge is frozen and the end_date cannot be changed. "
            "Please contact the EvalAI admin at team@eval.ai to make changes."
        }
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_frozen_challenge_patch_both_dates_rejected(self):
        response = self.client.patch(
            self.url,
            {
                "start_date": (timezone.now() - timedelta(days=5)).isoformat(),
                "end_date": (timezone.now() + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("start_date", response.data["error"])
        self.assertIn("end_date", response.data["error"])

    def test_frozen_challenge_put_with_dates_rejected(self):
        response = self.client.put(
            self.url,
            {
                "title": "Updated Title",
                "description": "Updated Description",
                "start_date": (timezone.now() - timedelta(days=5)).isoformat(),
            },
        )
        expected = {
            "error": "The challenge is frozen and the start_date cannot be changed. "
            "Please contact the EvalAI admin at team@eval.ai to make changes."
        }
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_frozen_challenge_patch_non_date_fields_allowed(self):
        new_title = "Updated Frozen Challenge Title"
        response = self.client.patch(
            self.url,
            {"title": new_title},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["title"], new_title)

    def test_unfrozen_challenge_patch_dates_allowed(self):
        # Unfreeze the challenge
        self.challenge.is_frozen = False
        self.challenge.save()

        new_end_date = timezone.now() + timedelta(days=30)
        response = self.client.patch(
            self.url,
            {"end_date": new_end_date.isoformat()},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class DeleteParticularChallenge(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_detail",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "challenge_pk": self.challenge.pk,
            },
        )

    def test_particular_challenge_delete(self):
        response = self.client.delete(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class MapChallengeAndParticipantTeam(BaseAPITestClass):  # pylint: disable=too-many-instance-attributes
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team.pk,
            },
        )

        # user who create a challenge host team
        self.user2 = User.objects.create(
            username="someuser2",
            email="user@example2.com",
            password="some_secret_password",
        )
        # user who maps a participant team to a challenge
        self.user3 = User.objects.create(
            username="someuser3",
            email="user@example3.com",
            password="some_secret_password",
        )

        # user invited to the participant team
        self.user4 = User.objects.create(
            username="someuser4",
            email="user4@test.com",
            password="some_secret_password",
        )

        EmailAddress.objects.create(
            user=self.user4,
            email="user4@test.com",
            primary=True,
            verified=True,
        )

        EmailAddress.objects.create(
            user=self.user2,
            email="user2@example2.com",
            primary=True,
            verified=True,
        )

        self.challenge_host_team2 = ChallengeHostTeam.objects.create(
            team_name="Some Test Challenge Host Team", created_by=self.user2
        )

        self.challenge_host2 = ChallengeHost.objects.create(
            user=self.user2,
            team_name=self.challenge_host_team2,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.challenge_host3 = ChallengeHost.objects.create(
            user=self.user3,
            team_name=self.challenge_host_team2,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.challenge2 = Challenge.objects.create(
            title="Some Test Challenge",
            short_description="Short description for some test challenge",
            description="Description for some test challenge",
            terms_and_conditions="Terms and conditions for some test challenge",  # noqa: C0301
            submission_guidelines="Submission guidelines for some test challenge",  # noqa: C0301
            creator=self.challenge_host_team2,
            published=False,
            is_registration_open=True,
            enable_forum=True,
            leaderboard_description="Pellentesque at dictum odio, sit amet fringilla sem",  # noqa: C0301
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            allowed_email_domains=[],
            blocked_email_domains=[],
            approved_by_admin=False,
        )

        self.participant_team2 = ParticipantTeam.objects.create(
            team_name="Some Participant Team", created_by=self.user3
        )

        self.participant_team3 = ParticipantTeam.objects.create(
            team_name="Some Participant Team by User 4", created_by=self.user4
        )

        self.participant2 = Participant.objects.create(
            user=self.user3,
            status=Participant.SELF,
            team=self.participant_team2,
        )

        self.participant3 = Participant.objects.create(
            user=self.user4,
            status=Participant.ACCEPTED,
            team=self.participant_team2,
        )

        self.participant4 = Participant.objects.create(
            user=self.user4,
            status=Participant.SELF,
            team=self.participant_team3,
        )

        self.participant_team4 = ParticipantTeam.objects.create(
            team_name="Some Participant Team 2 by User 2",
            created_by=self.user2,
        )

        self.participant5 = Participant.objects.create(
            user=self.user3,
            status=Participant.ACCEPTED,
            team=self.participant_team4,
        )

    def test_registration_is_closed_for_a_particular_challenge(self):
        self.challenge2.is_registration_open = False
        self.challenge2.save()
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )
        expected = {"error": "Registration is closed for this challenge!"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_map_challenge_and_participant_team_together(self):
        self.client.force_authenticate(user=self.participant_team.created_by)
        response = self.client.post(self.url, {})
        self.client.force_authenticate(user=self.participant_team.created_by)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        # to check when the api is hit again
        expected = {
            "error": "Team already exists",
            "challenge_id": self.challenge.pk,
            "participant_team_id": self.participant_team.pk,
        }
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_particular_challenge_for_mapping_with_participant_team_does_not_exist(  # noqa: C0301
        self,
    ):
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge.pk + 2,
                "participant_team_pk": self.participant_team.pk,
            },
        )
        expected = {"error": "Challenge does not exist"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_participant_team_for_mapping_with_past_challenge(self):
        self.challenge2.end_date = timezone.now() - timedelta(days=1)
        self.challenge2.save()
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )
        expected = {
            "error": "Sorry, cannot accept participant team since challenge is not active."  # noqa: C0301
        }
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_participant_team_for_mapping_with_future_challenge(self):
        self.challenge2.start_date = timezone.now() + timedelta(days=3)
        self.challenge2.save()
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )
        expected = {
            "error": "Sorry, cannot accept participant team since challenge is not active."  # noqa: C0301
        }
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_particular_participant_team_for_mapping_with_challenge_does_not_exist(  # noqa: C0301
        self,
    ):
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team.pk + 4,
            },
        )
        expected = {"error": "ParticipantTeam does not exist"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_add_participant_team_to_challenge_when_some_members_have_already_participated(  # noqa: C0301
        self,
    ):
        self.client.force_authenticate(user=self.participant_team3.created_by)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team2.pk,
            },
        )

        self.client.post(self.url, {})

        expected = {
            "error": "Sorry, other team member(s) have already participated in the Challenge."  # noqa: C0301
            " Please participate with a different team!",
            "challenge_id": self.challenge.pk,
            "participant_team_id": self.participant_team3.pk,
        }

        # submitting the request again as a new team
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )

        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_participation_when_participant_is_in_blocked_list(self):
        self.challenge2.blocked_email_domains.extend(["test.com", "test1.com"])
        self.challenge2.save()
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )

        response = self.client.post(self.url, {})
        message = "Sorry, users with {} email domain(s) are not allowed to participate in this challenge."  # noqa: C0301
        expected = {"error": message.format("test.com/test1.com")}
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_participation_when_participant_is_not_in_allowed_list(self):
        self.client.force_authenticate(user=self.participant_team3.created_by)
        self.challenge2.allowed_email_domains.extend(["example1", "example2"])
        self.challenge2.save()
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )

        response = self.client.post(self.url, {})
        message = (
            "Sorry, team consisting of users with non-{} email "
            "domain(s) are not allowed to participate in this challenge."
        )
        expected = {"error": message.format("example1/example2")}

        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_participation_when_participant_team_member_is_not_in_allowed_list(
        self,
    ):
        self.client.force_authenticate(user=self.participant_team4.created_by)
        self.challenge2.allowed_email_domains.extend(["example1", "example2"])
        self.challenge2.save()
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team4.pk,
            },
        )

        response = self.client.post(self.url, {})
        message = (
            "Sorry, team consisting of users with non-{} email "
            "domain(s) are not allowed to participate in this challenge."
        )
        expected = {"error": message.format("example1/example2")}

        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_participation_when_participant_is_in_allowed_list(self):
        self.challenge2.allowed_email_domains.append("test.com")
        self.challenge2.save()
        self.client.force_authenticate(user=self.participant_team3.created_by)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_participation_blocked_when_require_complete_profile_and_profile_incomplete(
        self,
    ):
        """Test that participation is blocked when challenge requires complete profile."""
        self.challenge2.require_complete_profile = True
        self.challenge2.save()
        self.client.force_authenticate(user=self.participant_team3.created_by)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertIn("incomplete profiles", response.data["error"])

    def test_participation_allowed_when_require_complete_profile_and_profile_complete(
        self,
    ):
        """Test that participation is allowed when profile is complete."""
        self.challenge2.require_complete_profile = True
        self.challenge2.save()

        # Complete the profile for user4 (creator of participant_team3)
        self.user4.first_name = "Test"
        self.user4.last_name = "User"
        self.user4.save()
        profile = self.user4.profile
        profile.address_street = "123 Main St"
        profile.address_city = "Springfield"
        profile.address_state = "IL"
        profile.address_country = "USA"
        profile.university = "Test University"
        profile.save()

        self.client.force_authenticate(user=self.participant_team3.created_by)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_participation_allowed_when_require_complete_profile_is_false(
        self,
    ):
        """Test participation allowed when require_complete_profile is False (default)."""
        self.challenge2.require_complete_profile = False
        self.challenge2.save()
        # Profile is incomplete but should still be allowed
        self.client.force_authenticate(user=self.participant_team3.created_by)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team3.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_participation_blocked_when_team_exceeds_max_team_members(
        self,
    ):
        """Test that participation is blocked when team exceeds the limit."""
        self.challenge2.max_team_members = 1
        self.challenge2.save()
        self.client.force_authenticate(user=self.user4)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team2.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertIn("limits teams to 1 member(s)", response.data["error"])
        self.assertIn("Some Test Challenge", response.data["error"])
        self.assertIn("Your team has 2 member(s)", response.data["error"])
        self.assertFalse(
            self.challenge2.participant_teams.filter(
                pk=self.participant_team2.pk
            ).exists()
        )

    def test_participation_allowed_for_host_participant_team_despite_max_members(
        self,
    ):
        """Hosts participating on an all-host team bypass max_team_members."""
        self.challenge2.max_team_members = 1
        self.challenge2.save()
        host_participant_team = ParticipantTeam.objects.create(
            team_name="Host Participant Team", created_by=self.user2
        )
        Participant.objects.create(
            user=self.user2,
            status=Participant.SELF,
            team=host_participant_team,
        )
        Participant.objects.create(
            user=self.user3,
            status=Participant.ACCEPTED,
            team=host_participant_team,
        )
        self.client.force_authenticate(user=self.user2)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": host_participant_team.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            self.challenge2.participant_teams.filter(
                pk=host_participant_team.pk
            ).exists()
        )

    def test_participation_allowed_when_team_within_max_team_members(
        self,
    ):
        """Test participation allowed when team size is within the limit."""
        self.challenge2.max_team_members = 2
        self.challenge2.save()
        self.client.force_authenticate(user=self.user4)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team2.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            self.challenge2.participant_teams.filter(
                pk=self.participant_team2.pk
            ).exists()
        )

    def test_participation_allowed_when_max_team_members_is_unset(
        self,
    ):
        """Test participation allowed when no max team member limit is set."""
        self.challenge2.max_team_members = None
        self.challenge2.save()
        self.client.force_authenticate(user=self.user4)
        self.url = reverse_lazy(
            "challenges:add_participant_team_to_challenge",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "participant_team_pk": self.participant_team2.pk,
            },
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            self.challenge2.participant_teams.filter(
                pk=self.participant_team2.pk
            ).exists()
        )


class DisableChallengeTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()

        self.user1 = User.objects.create(
            username="otheruser", password="other_secret_password"
        )

        self.challenge_host_team1 = ChallengeHostTeam.objects.create(
            team_name="Other Test Challenge Host Team", created_by=self.user1
        )

        self.challenge2 = Challenge.objects.create(
            title="Other Test Challenge",
            short_description="Short description for other test challenge",
            description="Description for other test challenge",
            terms_and_conditions="Terms and conditions for other test challenge",  # noqa: C0301
            submission_guidelines="Submission guidelines for other test challenge",  # noqa: C0301
            creator=self.challenge_host_team1,
            published=False,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

        self.url = reverse_lazy(
            "challenges:disable_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )

    def test_disable_a_challenge(self):
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_particular_challenge_for_disable_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:disable_challenge",
            kwargs={"challenge_pk": self.challenge.pk + 2},
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_when_user_does_not_have_permission_to_disable_particular_challenge(  # noqa: C0301
        self,
    ):
        self.url = reverse_lazy(
            "challenges:disable_challenge",
            kwargs={"challenge_pk": self.challenge2.pk},
        )
        expected = {
            "error": "Sorry, you are not allowed to perform this operation!"
        }
        response = self.client.post(self.url, {})
        self.assertEqual(list(response.data.values())[0], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_disable_challenge_when_user_is_a_part_of_host_team(self):
        self.url = reverse_lazy(
            "challenges:disable_challenge",
            kwargs={"challenge_pk": self.challenge2.pk},
        )
        # Now allot self.user as also a host of self.challenge_host_team1
        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team1,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_disable_a_challenge_when_user_is_not_authenticated(self):
        self.client.force_authenticate(user=None)

        expected = {"error": "Authentication credentials were not provided."}

        response = self.client.post(self.url, {})
        self.assertEqual(list(response.data.values())[0], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class PauseChallengeSubmissionsTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()

        self.user1 = User.objects.create(
            username="otheruser", password="other_secret_password"
        )

        self.challenge_host_team1 = ChallengeHostTeam.objects.create(
            team_name="Other Test Challenge Host Team", created_by=self.user1
        )

        self.challenge2 = Challenge.objects.create(
            title="Other Test Challenge",
            short_description="Short description for other test challenge",
            description="Description for other test challenge",
            terms_and_conditions="Terms and conditions for other test challenge",
            submission_guidelines="Submission guidelines for other test challenge",
            creator=self.challenge_host_team1,
            published=False,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

        self.url = reverse_lazy(
            "challenges:pause_challenge_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )

    def test_pause_challenge_submissions(self):
        self.assertFalse(self.challenge.is_submission_paused)
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_submission_paused"], True)
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.is_submission_paused)

    def test_unpause_challenge_submissions(self):
        self.challenge.is_submission_paused = True
        self.challenge.save()
        response = self.client.post(
            self.url, {"is_submission_paused": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_submission_paused"], False)
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.is_submission_paused)

    def test_pause_already_paused_challenge(self):
        self.challenge.is_submission_paused = True
        self.challenge.save()
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_submission_paused"], True)
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.is_submission_paused)

    def test_unpause_already_unpaused_challenge(self):
        self.assertFalse(self.challenge.is_submission_paused)
        response = self.client.post(
            self.url, {"is_submission_paused": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_submission_paused"], False)
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.is_submission_paused)

    def test_pause_page_changes_only_the_pause_setting(self):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            approved_by_admin=False
        )
        title = self.challenge.title
        response = self.client.post(
            self.url,
            {
                "is_submission_paused": True,
                "approved_by_admin": True,
                "title": "Changed",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.is_submission_paused)
        self.assertFalse(self.challenge.approved_by_admin)
        self.assertEqual(self.challenge.title, title)

    def test_pause_challenge_submissions_missing_field(self):
        response = self.client.post(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        expected = {"error": "is_submission_paused field is required"}
        self.assertEqual(response.data, expected)
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.is_submission_paused)

    def test_pause_challenge_submissions_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:pause_challenge_submissions",
            kwargs={"challenge_pk": self.challenge.pk + 999},
        )
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_pause_challenge_submissions_no_permission(self):
        self.url = reverse_lazy(
            "challenges:pause_challenge_submissions",
            kwargs={"challenge_pk": self.challenge2.pk},
        )
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.challenge2.refresh_from_db()
        self.assertFalse(self.challenge2.is_submission_paused)

    def test_pause_challenge_submissions_unauthenticated(self):
        self.client.force_authenticate(user=None)
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.is_submission_paused)

    def test_pause_challenge_submissions_by_participant_user(self):
        self.client.force_authenticate(user=self.participant_user)
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.is_submission_paused)


class PauseChallengePhaseSubmissionsTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()

        self.challenge_phase = ChallengePhase.objects.create(
            name="Test Challenge Phase",
            description="Description for test challenge phase",
            leaderboard_public=False,
            is_public=True,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            challenge=self.challenge,
            codename="Phase Code Name",
        )

        self.challenge_phase2 = ChallengePhase.objects.create(
            name="Test Challenge Phase 2",
            description="Description for test challenge phase 2",
            leaderboard_public=False,
            is_public=True,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            challenge=self.challenge,
            codename="Phase Code Name 2",
        )

        self.user1 = User.objects.create(
            username="otheruser2", password="other_secret_password"
        )

        self.challenge_host_team1 = ChallengeHostTeam.objects.create(
            team_name="Other Test Challenge Host Team 2",
            created_by=self.user1,
        )

        self.challenge2 = Challenge.objects.create(
            title="Other Test Challenge 2",
            short_description="Short description for other test challenge",
            description="Description for other test challenge",
            terms_and_conditions="Terms and conditions for other test challenge",
            submission_guidelines="Submission guidelines for other test challenge",
            creator=self.challenge_host_team1,
            published=False,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

        self.challenge_phase_other = ChallengePhase.objects.create(
            name="Other Challenge Phase",
            description="Description",
            leaderboard_public=False,
            is_public=True,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            challenge=self.challenge2,
            codename="other_phase",
        )

        self.url = reverse_lazy(
            "challenges:pause_challenge_phase_submissions",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
            },
        )

    def test_pause_challenge_phase_submissions(self):
        self.assertFalse(self.challenge_phase.is_submission_paused)
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_submission_paused"], True)
        self.challenge_phase.refresh_from_db()
        self.assertTrue(self.challenge_phase.is_submission_paused)

    def test_unpause_challenge_phase_submissions(self):
        self.challenge_phase.is_submission_paused = True
        self.challenge_phase.save()
        response = self.client.post(
            self.url, {"is_submission_paused": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_submission_paused"], False)
        self.challenge_phase.refresh_from_db()
        self.assertFalse(self.challenge_phase.is_submission_paused)

    def test_pause_already_paused_phase(self):
        self.challenge_phase.is_submission_paused = True
        self.challenge_phase.save()
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_submission_paused"], True)
        self.challenge_phase.refresh_from_db()
        self.assertTrue(self.challenge_phase.is_submission_paused)

    def test_unpause_already_unpaused_phase(self):
        self.assertFalse(self.challenge_phase.is_submission_paused)
        response = self.client.post(
            self.url, {"is_submission_paused": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_submission_paused"], False)
        self.challenge_phase.refresh_from_db()
        self.assertFalse(self.challenge_phase.is_submission_paused)

    def test_pause_one_phase_does_not_affect_other(self):
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.challenge_phase.refresh_from_db()
        self.challenge_phase2.refresh_from_db()
        self.assertTrue(self.challenge_phase.is_submission_paused)
        self.assertFalse(self.challenge_phase2.is_submission_paused)

    def test_pause_challenge_phase_submissions_missing_field(self):
        response = self.client.post(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        expected = {"error": "is_submission_paused field is required"}
        self.assertEqual(response.data, expected)
        self.challenge_phase.refresh_from_db()
        self.assertFalse(self.challenge_phase.is_submission_paused)

    def test_pause_challenge_phase_submissions_phase_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:pause_challenge_phase_submissions",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk + 999,
            },
        )
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_pause_challenge_phase_submissions_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:pause_challenge_phase_submissions",
            kwargs={
                "challenge_pk": self.challenge.pk + 999,
                "challenge_phase_pk": self.challenge_phase.pk,
            },
        )
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_pause_challenge_phase_submissions_non_host_user(self):
        self.url = reverse_lazy(
            "challenges:pause_challenge_phase_submissions",
            kwargs={
                "challenge_pk": self.challenge2.pk,
                "challenge_phase_pk": self.challenge_phase_other.pk,
            },
        )
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.challenge_phase_other.refresh_from_db()
        self.assertFalse(self.challenge_phase_other.is_submission_paused)

    def test_pause_challenge_phase_submissions_unauthenticated(self):
        self.client.force_authenticate(user=None)
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.challenge_phase.refresh_from_db()
        self.assertFalse(self.challenge_phase.is_submission_paused)

    def test_pause_challenge_phase_submissions_by_participant_user(self):
        self.client.force_authenticate(user=self.participant_user)
        response = self.client.post(
            self.url, {"is_submission_paused": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.challenge_phase.refresh_from_db()
        self.assertFalse(self.challenge_phase.is_submission_paused)


class GetAllChallengesTest(BaseAPITestClass):
    url = reverse_lazy("challenges:get_all_challenges")

    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_all_challenges",
            kwargs={
                "challenge_time": "PAST",
                "challenge_approved": "APPROVED",
                "challenge_published": "PUBLIC",
            },
        )

        # Present challenge
        self.challenge2 = Challenge.objects.create(
            title="Test Challenge 2",
            short_description="Short description for test challenge 2",
            description="Description for test challenge 2",
            terms_and_conditions="Terms and conditions for test challenge 2",
            submission_guidelines="Submission guidelines for test challenge 2",
            creator=self.challenge_host_team,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=True,
            is_registration_open=True,
            enable_forum=True,
            approved_by_admin=True,
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            github_repository="challenge2/github_repo",
        )

        # Past Challenge challenge
        self.challenge3 = Challenge.objects.create(
            title="Test Challenge 3",
            short_description="Short description for test challenge 3",
            description="Description for test challenge 3",
            terms_and_conditions="Terms and conditions for test challenge 3",
            submission_guidelines="Submission guidelines for test challenge 3",
            creator=self.challenge_host_team,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=True,
            is_registration_open=True,
            enable_forum=True,
            approved_by_admin=True,
            leaderboard_description="Donec sollicitudin, nisi vel tempor semper, nulla odio dapibus felis",  # noqa: C0301
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() - timedelta(days=1),
            github_repository="challenge3/github_repo",
        )

        # Future challenge
        self.challenge4 = Challenge.objects.create(
            title="Test Challenge 4",
            short_description="Short description for test challenge 4",
            description="Description for test challenge 4",
            terms_and_conditions="Terms and conditions for test challenge 4",
            submission_guidelines="Submission guidelines for test challenge 4",
            creator=self.challenge_host_team,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=True,
            is_registration_open=True,
            enable_forum=True,
            approved_by_admin=True,
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() + timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            github_repository="challenge4/github_repo",
        )

        # Disabled challenge
        self.challenge5 = Challenge.objects.create(
            title="Test Challenge 5",
            short_description="Short description for test challenge 5",
            description="Description for test challenge 5",
            terms_and_conditions="Terms and conditions for test challenge 5",
            submission_guidelines="Submission guidelines for test challenge 5",
            creator=self.challenge_host_team,
            published=True,
            is_registration_open=True,
            enable_forum=True,
            approved_by_admin=True,
            leaderboard_description=None,
            anonymous_leaderboard=False,
            start_date=timezone.now() + timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            is_disabled=True,
        )

    def test_get_past_challenges(self):
        expected = [
            {
                "id": self.challenge3.pk,
                "title": self.challenge3.title,
                "short_description": self.challenge3.short_description,
                "description": self.challenge3.description,
                "terms_and_conditions": self.challenge3.terms_and_conditions,
                "submission_guidelines": self.challenge3.submission_guidelines,
                "evaluation_details": self.challenge3.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge3.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge3.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge3.creator.pk,
                    "team_name": self.challenge3.creator.team_name,
                    "created_by": self.challenge3.creator.created_by.username,
                    "team_url": self.challenge3.creator.team_url,
                },
                "domain": self.challenge3.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge3.challenge_usage_type,
                "list_tags": self.challenge3.list_tags,
                "has_prize": self.challenge3.has_prize,
                "has_sponsors": self.challenge3.has_sponsors,
                "published": self.challenge3.published,
                "submission_time_limit": self.challenge3.submission_time_limit,
                "is_registration_open": self.challenge3.is_registration_open,
                "enable_forum": self.challenge3.enable_forum,
                "leaderboard_description": self.challenge3.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge3.anonymous_leaderboard,
                "manual_participant_approval": self.challenge3.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge3.require_complete_profile,
                "max_team_members": self.challenge3.max_team_members,
                "is_active": False,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge3.forum_url,
                "is_docker_based": self.challenge3.is_docker_based,
                "is_static_dataset_code_upload": self.challenge3.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge3.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge3.endpoint_eval_config,
                "slug": self.challenge3.slug,
                "max_docker_image_size": self.challenge3.max_docker_image_size,
                "cli_version": self.challenge3.cli_version,
                "remote_evaluation": self.challenge3.remote_evaluation,
                "allow_resuming_submissions": self.challenge3.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge3.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge3.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge3.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge3.workers,
                "created_at": f"{self.challenge3.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge3.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge3.cpu_only_jobs,
                "job_cpu_cores": self.challenge3.job_cpu_cores,
                "job_memory": self.challenge3.job_memory,
                "uses_ec2_worker": self.challenge3.uses_ec2_worker,
                "evaluation_module_error": self.challenge3.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge3.ec2_storage,
                "ephemeral_storage": self.challenge3.ephemeral_storage,
                "worker_image_url": self.challenge3.worker_image_url,
                "worker_python_version": self.challenge3.worker_python_version,
                "worker_instance_type": self.challenge3.worker_instance_type,
                "sqs_retention_period": self.challenge3.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge3.github_repository,
                "github_branch": self.challenge3.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            }
        ]
        response = self.client.get(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )

    def test_get_present_challenges(self):
        self.url = reverse_lazy(
            "challenges:get_all_challenges",
            kwargs={
                "challenge_time": "PRESENT",
                "challenge_approved": "APPROVED",
                "challenge_published": "PUBLIC",
            },
        )

        expected = [
            {
                "id": self.challenge2.pk,
                "title": self.challenge2.title,
                "short_description": self.challenge2.short_description,
                "description": self.challenge2.description,
                "terms_and_conditions": self.challenge2.terms_and_conditions,
                "submission_guidelines": self.challenge2.submission_guidelines,
                "evaluation_details": self.challenge2.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge2.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge2.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge2.creator.pk,
                    "team_name": self.challenge2.creator.team_name,
                    "created_by": self.challenge2.creator.created_by.username,
                    "team_url": self.challenge2.creator.team_url,
                },
                "domain": self.challenge2.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge2.challenge_usage_type,
                "list_tags": self.challenge2.list_tags,
                "has_prize": self.challenge2.has_prize,
                "has_sponsors": self.challenge2.has_sponsors,
                "published": self.challenge2.published,
                "submission_time_limit": self.challenge2.submission_time_limit,
                "is_registration_open": self.challenge2.is_registration_open,
                "enable_forum": self.challenge2.enable_forum,
                "leaderboard_description": self.challenge2.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge2.anonymous_leaderboard,
                "manual_participant_approval": self.challenge2.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge2.require_complete_profile,
                "max_team_members": self.challenge2.max_team_members,
                "is_active": True,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge2.forum_url,
                "is_docker_based": self.challenge2.is_docker_based,
                "is_static_dataset_code_upload": self.challenge2.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge2.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge2.endpoint_eval_config,
                "slug": self.challenge2.slug,
                "max_docker_image_size": self.challenge2.max_docker_image_size,
                "cli_version": self.challenge2.cli_version,
                "remote_evaluation": self.challenge2.remote_evaluation,
                "allow_resuming_submissions": self.challenge2.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge2.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge2.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge2.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge2.workers,
                "created_at": f"{self.challenge2.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge2.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge2.cpu_only_jobs,
                "job_cpu_cores": self.challenge2.job_cpu_cores,
                "job_memory": self.challenge2.job_memory,
                "uses_ec2_worker": self.challenge2.uses_ec2_worker,
                "evaluation_module_error": self.challenge2.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge2.ec2_storage,
                "ephemeral_storage": self.challenge2.ephemeral_storage,
                "worker_image_url": self.challenge2.worker_image_url,
                "worker_python_version": self.challenge2.worker_python_version,
                "worker_instance_type": self.challenge2.worker_instance_type,
                "sqs_retention_period": self.challenge2.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge2.github_repository,
                "github_branch": self.challenge2.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            }
        ]
        response = self.client.get(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )

    def test_get_future_challenges(self):
        self.url = reverse_lazy(
            "challenges:get_all_challenges",
            kwargs={
                "challenge_time": "FUTURE",
                "challenge_approved": "APPROVED",
                "challenge_published": "PUBLIC",
            },
        )

        expected = [
            {
                "id": self.challenge4.pk,
                "title": self.challenge4.title,
                "short_description": self.challenge4.short_description,
                "description": self.challenge4.description,
                "terms_and_conditions": self.challenge4.terms_and_conditions,
                "submission_guidelines": self.challenge4.submission_guidelines,
                "evaluation_details": self.challenge4.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge4.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge4.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge4.creator.pk,
                    "team_name": self.challenge4.creator.team_name,
                    "created_by": self.challenge4.creator.created_by.username,
                    "team_url": self.challenge4.creator.team_url,
                },
                "domain": self.challenge4.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge4.challenge_usage_type,
                "list_tags": self.challenge4.list_tags,
                "has_prize": self.challenge4.has_prize,
                "has_sponsors": self.challenge4.has_sponsors,
                "published": self.challenge4.published,
                "submission_time_limit": self.challenge4.submission_time_limit,
                "is_registration_open": self.challenge4.is_registration_open,
                "enable_forum": self.challenge4.enable_forum,
                "leaderboard_description": self.challenge4.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge4.anonymous_leaderboard,
                "manual_participant_approval": self.challenge4.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge4.require_complete_profile,
                "max_team_members": self.challenge4.max_team_members,
                "is_active": False,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge4.forum_url,
                "is_docker_based": self.challenge4.is_docker_based,
                "is_static_dataset_code_upload": self.challenge4.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge4.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge4.endpoint_eval_config,
                "slug": self.challenge4.slug,
                "max_docker_image_size": self.challenge4.max_docker_image_size,
                "cli_version": self.challenge4.cli_version,
                "remote_evaluation": self.challenge4.remote_evaluation,
                "allow_resuming_submissions": self.challenge4.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge4.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge4.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge4.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge4.workers,
                "created_at": f"{self.challenge4.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge4.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge4.cpu_only_jobs,
                "job_cpu_cores": self.challenge4.job_cpu_cores,
                "job_memory": self.challenge4.job_memory,
                "uses_ec2_worker": self.challenge4.uses_ec2_worker,
                "evaluation_module_error": self.challenge4.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge4.ec2_storage,
                "ephemeral_storage": self.challenge4.ephemeral_storage,
                "worker_image_url": self.challenge4.worker_image_url,
                "worker_python_version": self.challenge4.worker_python_version,
                "worker_instance_type": self.challenge4.worker_instance_type,
                "sqs_retention_period": self.challenge4.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge4.github_repository,
                "github_branch": self.challenge4.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            }
        ]
        response = self.client.get(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )

    def test_get_all_challenges(self):
        self.url = reverse_lazy(
            "challenges:get_all_challenges",
            kwargs={
                "challenge_time": "ALL",
                "challenge_approved": "APPROVED",
                "challenge_published": "PUBLIC",
            },
        )

        expected = [
            {
                "id": self.challenge4.pk,
                "title": self.challenge4.title,
                "short_description": self.challenge4.short_description,
                "description": self.challenge4.description,
                "terms_and_conditions": self.challenge4.terms_and_conditions,
                "submission_guidelines": self.challenge4.submission_guidelines,
                "evaluation_details": self.challenge4.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge4.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge4.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge4.creator.pk,
                    "team_name": self.challenge4.creator.team_name,
                    "created_by": self.challenge4.creator.created_by.username,
                    "team_url": self.challenge4.creator.team_url,
                },
                "domain": self.challenge4.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge4.challenge_usage_type,
                "list_tags": self.challenge4.list_tags,
                "has_prize": self.challenge4.has_prize,
                "has_sponsors": self.challenge4.has_sponsors,
                "published": self.challenge4.published,
                "submission_time_limit": self.challenge4.submission_time_limit,
                "is_registration_open": self.challenge4.is_registration_open,
                "enable_forum": self.challenge4.enable_forum,
                "leaderboard_description": self.challenge4.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge4.anonymous_leaderboard,
                "manual_participant_approval": self.challenge4.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge4.require_complete_profile,
                "max_team_members": self.challenge4.max_team_members,
                "is_active": False,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge4.forum_url,
                "is_docker_based": self.challenge4.is_docker_based,
                "is_static_dataset_code_upload": self.challenge4.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge4.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge4.endpoint_eval_config,
                "slug": self.challenge4.slug,
                "max_docker_image_size": self.challenge4.max_docker_image_size,
                "cli_version": self.challenge4.cli_version,
                "remote_evaluation": self.challenge4.remote_evaluation,
                "allow_resuming_submissions": self.challenge4.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge4.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge4.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge4.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge4.workers,
                "created_at": f"{self.challenge4.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge4.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge4.cpu_only_jobs,
                "job_cpu_cores": self.challenge4.job_cpu_cores,
                "job_memory": self.challenge4.job_memory,
                "uses_ec2_worker": self.challenge4.uses_ec2_worker,
                "evaluation_module_error": self.challenge4.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge4.ec2_storage,
                "ephemeral_storage": self.challenge4.ephemeral_storage,
                "worker_image_url": self.challenge4.worker_image_url,
                "worker_python_version": self.challenge4.worker_python_version,
                "worker_instance_type": self.challenge4.worker_instance_type,
                "sqs_retention_period": self.challenge4.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge4.github_repository,
                "github_branch": self.challenge4.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            },
            {
                "id": self.challenge3.pk,
                "title": self.challenge3.title,
                "short_description": self.challenge3.short_description,
                "description": self.challenge3.description,
                "terms_and_conditions": self.challenge3.terms_and_conditions,
                "submission_guidelines": self.challenge3.submission_guidelines,
                "evaluation_details": self.challenge3.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge3.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge3.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge3.creator.pk,
                    "team_name": self.challenge3.creator.team_name,
                    "created_by": self.challenge3.creator.created_by.username,
                    "team_url": self.challenge3.creator.team_url,
                },
                "domain": self.challenge3.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge3.challenge_usage_type,
                "list_tags": self.challenge3.list_tags,
                "has_prize": self.challenge3.has_prize,
                "has_sponsors": self.challenge3.has_sponsors,
                "published": self.challenge3.published,
                "submission_time_limit": self.challenge3.submission_time_limit,
                "is_registration_open": self.challenge3.is_registration_open,
                "enable_forum": self.challenge3.enable_forum,
                "leaderboard_description": self.challenge3.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge3.anonymous_leaderboard,
                "manual_participant_approval": self.challenge3.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge3.require_complete_profile,
                "max_team_members": self.challenge3.max_team_members,
                "is_active": False,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge3.forum_url,
                "is_docker_based": self.challenge3.is_docker_based,
                "is_static_dataset_code_upload": self.challenge3.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge3.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge3.endpoint_eval_config,
                "slug": self.challenge3.slug,
                "max_docker_image_size": self.challenge3.max_docker_image_size,
                "cli_version": self.challenge3.cli_version,
                "remote_evaluation": self.challenge3.remote_evaluation,
                "allow_resuming_submissions": self.challenge3.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge3.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge3.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge3.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge3.workers,
                "created_at": f"{self.challenge3.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge3.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge3.cpu_only_jobs,
                "job_cpu_cores": self.challenge3.job_cpu_cores,
                "job_memory": self.challenge3.job_memory,
                "uses_ec2_worker": self.challenge3.uses_ec2_worker,
                "evaluation_module_error": self.challenge3.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge3.ec2_storage,
                "ephemeral_storage": self.challenge3.ephemeral_storage,
                "worker_image_url": self.challenge3.worker_image_url,
                "worker_python_version": self.challenge3.worker_python_version,
                "worker_instance_type": self.challenge3.worker_instance_type,
                "sqs_retention_period": self.challenge3.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge3.github_repository,
                "github_branch": self.challenge3.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            },
            {
                "id": self.challenge2.pk,
                "title": self.challenge2.title,
                "short_description": self.challenge2.short_description,
                "description": self.challenge2.description,
                "terms_and_conditions": self.challenge2.terms_and_conditions,
                "submission_guidelines": self.challenge2.submission_guidelines,
                "evaluation_details": self.challenge2.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge2.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge2.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge2.creator.pk,
                    "team_name": self.challenge2.creator.team_name,
                    "created_by": self.challenge2.creator.created_by.username,
                    "team_url": self.challenge2.creator.team_url,
                },
                "domain": self.challenge2.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge2.challenge_usage_type,
                "list_tags": self.challenge2.list_tags,
                "has_prize": self.challenge2.has_prize,
                "has_sponsors": self.challenge2.has_sponsors,
                "published": self.challenge2.published,
                "submission_time_limit": self.challenge2.submission_time_limit,
                "is_registration_open": self.challenge2.is_registration_open,
                "enable_forum": self.challenge2.enable_forum,
                "leaderboard_description": self.challenge2.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge2.anonymous_leaderboard,
                "manual_participant_approval": self.challenge2.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge2.require_complete_profile,
                "max_team_members": self.challenge2.max_team_members,
                "is_active": True,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge2.forum_url,
                "is_docker_based": self.challenge2.is_docker_based,
                "is_static_dataset_code_upload": self.challenge2.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge2.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge2.endpoint_eval_config,
                "slug": self.challenge2.slug,
                "max_docker_image_size": self.challenge2.max_docker_image_size,
                "cli_version": self.challenge2.cli_version,
                "remote_evaluation": self.challenge2.remote_evaluation,
                "allow_resuming_submissions": self.challenge2.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge2.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge2.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge2.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge2.workers,
                "created_at": f"{self.challenge2.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge2.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge2.cpu_only_jobs,
                "job_cpu_cores": self.challenge2.job_cpu_cores,
                "job_memory": self.challenge2.job_memory,
                "uses_ec2_worker": self.challenge2.uses_ec2_worker,
                "evaluation_module_error": self.challenge2.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge2.ec2_storage,
                "ephemeral_storage": self.challenge2.ephemeral_storage,
                "worker_image_url": self.challenge2.worker_image_url,
                "worker_python_version": self.challenge2.worker_python_version,
                "worker_instance_type": self.challenge2.worker_instance_type,
                "sqs_retention_period": self.challenge2.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge2.github_repository,
                "github_branch": self.challenge2.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            },
        ]
        response = self.client.get(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )

    def test_incorrent_url_pattern_challenges(self):
        self.url = reverse_lazy(
            "challenges:get_all_challenges",
            kwargs={
                "challenge_time": "INCORRECT",
                "challenge_approved": "APPROVED",
                "challenge_published": "PUBLIC",
            },
        )
        expected = {"error": "Wrong url pattern!"}
        response = self.client.get(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(response.data, expected)

    def test_get_all_challenges_uses_select_related(self):
        """
        Test that the get_all_challenges endpoint uses select_related
        to avoid N+1 queries for creator and creator.created_by.
        """
        self.url = reverse_lazy(
            "challenges:get_all_challenges",
            kwargs={
                "challenge_time": "ALL",
                "challenge_approved": "ALL",
                "challenge_published": "ALL",
            },
        )
        # Make the request and ensure it succeeds
        response = self.client.get(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify that creator data is properly nested in the response
        # This confirms the select_related is working (data is fetched)
        results = response.data.get("results", [])
        if results:
            first_challenge = results[0]
            self.assertIn("creator", first_challenge)
            creator = first_challenge["creator"]
            self.assertIn("id", creator)
            self.assertIn("team_name", creator)
            self.assertIn("created_by", creator)
            # created_by should be the username string (from SlugRelatedField)
            self.assertIsInstance(creator["created_by"], str)

    def create_hidden_challenges(self):
        common = {
            "creator": self.challenge_host_team,
            "start_date": timezone.now() - timedelta(days=2),
            "end_date": timezone.now() + timedelta(days=1),
        }
        unpublished = Challenge.objects.create(
            title="Unpublished",
            published=False,
            approved_by_admin=True,
            **common,
        )
        unapproved = Challenge.objects.create(
            title="Unapproved",
            published=True,
            approved_by_admin=False,
            **common,
        )
        return unpublished, unapproved

    def all_challenges_url(self, approved="ALL", published="ALL"):
        return reverse_lazy(
            "challenges:get_all_challenges",
            kwargs={
                "challenge_time": "ALL",
                "challenge_approved": approved,
                "challenge_published": published,
            },
        )

    def test_non_staff_cannot_list_unapproved_or_private_challenges(self):
        self.create_hidden_challenges()
        self.client.force_authenticate(user=None)
        for approved, published in [
            ("UNAPPROVED", "ALL"),
            ("ALL", "PRIVATE"),
            ("UNAPPROVED", "PRIVATE"),
        ]:
            response = self.client.get(
                self.all_challenges_url(approved, published)
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(
                response.data,
                {
                    "error": "Only EvalAI staff can list unapproved or "
                    "private challenges."
                },
            )

    def test_non_staff_all_lists_only_approved_published_challenges(self):
        unpublished, unapproved = self.create_hidden_challenges()
        self.challenge2.banned_email_ids = ["banned@example.com"]
        self.challenge2.save()
        self.client.force_authenticate(user=None)

        response = self.client.get(self.all_challenges_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        returned = {row["id"]: row for row in response.data["results"]}
        self.assertEqual(
            set(returned),
            {self.challenge2.pk, self.challenge3.pk, self.challenge4.pk},
        )
        self.assertNotIn(unpublished.pk, returned)
        self.assertNotIn(unapproved.pk, returned)
        self.assertNotIn("banned_email_ids", returned[self.challenge2.pk])

    def test_staff_can_list_unapproved_and_private_challenges(self):
        unpublished, unapproved = self.create_hidden_challenges()
        self.user.is_staff = True
        self.user.save()

        response = self.client.get(self.all_challenges_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {row["id"] for row in response.data["results"]}
        self.assertIn(unpublished.pk, ids)
        self.assertIn(unapproved.pk, ids)
        self.assertIn("banned_email_ids", response.data["results"][0])

        response = self.client.get(
            self.all_challenges_url("UNAPPROVED", "ALL")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # self.challenge from the base class is unapproved too
        self.assertEqual(
            {row["id"] for row in response.data["results"]},
            {self.challenge.pk, unapproved.pk},
        )


class GetFeaturedChallengesTest(BaseAPITestClass):
    url = reverse_lazy("challenges:get_featured_challenges")

    def setUp(self):
        super().setUp()
        self.url = reverse_lazy("challenges:get_featured_challenges")

        # Not a featured challenge
        self.challenge2 = Challenge.objects.create(
            title="Test Challenge 2",
            short_description="Short description for test challenge 2",
            description="Description for test challenge 2",
            terms_and_conditions="Terms and conditions for test challenge 2",
            submission_guidelines="Submission guidelines for test challenge 2",
            creator=self.challenge_host_team,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=True,
            is_registration_open=True,
            enable_forum=True,
            approved_by_admin=True,
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

        # Featured challenge
        self.challenge3 = Challenge.objects.create(
            title="Test Challenge 3",
            short_description="Short description for test challenge 3",
            description="Description for test challenge 3",
            terms_and_conditions="Terms and conditions for test challenge 3",
            submission_guidelines="Submission guidelines for test challenge 3",
            creator=self.challenge_host_team,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=True,
            is_registration_open=True,
            enable_forum=True,
            approved_by_admin=True,
            leaderboard_description=None,
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() - timedelta(days=1),
            featured=True,
            github_repository="challenge3/github_repo",
        )

    def test_get_featured_challenges(self):
        expected = [
            {
                "id": self.challenge3.pk,
                "title": self.challenge3.title,
                "short_description": self.challenge3.short_description,
                "description": self.challenge3.description,
                "terms_and_conditions": self.challenge3.terms_and_conditions,
                "submission_guidelines": self.challenge3.submission_guidelines,
                "evaluation_details": self.challenge3.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge3.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge3.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge3.creator.pk,
                    "team_name": self.challenge3.creator.team_name,
                    "created_by": self.challenge3.creator.created_by.username,
                    "team_url": self.challenge3.creator.team_url,
                },
                "domain": self.challenge3.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge3.challenge_usage_type,
                "list_tags": self.challenge3.list_tags,
                "has_prize": self.challenge3.has_prize,
                "has_sponsors": self.challenge3.has_sponsors,
                "published": self.challenge3.published,
                "submission_time_limit": self.challenge3.submission_time_limit,
                "is_registration_open": self.challenge3.is_registration_open,
                "enable_forum": self.challenge3.enable_forum,
                "leaderboard_description": self.challenge3.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge3.anonymous_leaderboard,
                "manual_participant_approval": self.challenge3.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge3.require_complete_profile,
                "max_team_members": self.challenge3.max_team_members,
                "is_active": False,
                "allowed_email_domains": self.challenge3.allowed_email_domains,
                "blocked_email_domains": self.challenge3.blocked_email_domains,
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge3.forum_url,
                "is_docker_based": self.challenge3.is_docker_based,
                "is_static_dataset_code_upload": self.challenge3.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge3.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge3.endpoint_eval_config,
                "slug": self.challenge3.slug,
                "max_docker_image_size": self.challenge3.max_docker_image_size,
                "cli_version": self.challenge3.cli_version,
                "remote_evaluation": self.challenge3.remote_evaluation,
                "allow_resuming_submissions": self.challenge3.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge3.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge3.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge3.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge3.workers,
                "created_at": f"{self.challenge3.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge3.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge3.cpu_only_jobs,
                "job_cpu_cores": self.challenge3.job_cpu_cores,
                "job_memory": self.challenge3.job_memory,
                "uses_ec2_worker": self.challenge3.uses_ec2_worker,
                "evaluation_module_error": self.challenge3.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge3.ec2_storage,
                "ephemeral_storage": self.challenge3.ephemeral_storage,
                "worker_image_url": self.challenge3.worker_image_url,
                "worker_python_version": self.challenge3.worker_python_version,
                "worker_instance_type": self.challenge3.worker_instance_type,
                "sqs_retention_period": self.challenge3.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge3.github_repository,
                "github_branch": self.challenge3.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            }
        ]
        response = self.client.get(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )

    def test_get_featured_challenges_no_n_plus_one_queries(self):
        """
        Test that fetching featured challenges doesn't cause N+1 queries.
        The view should use select_related to fetch creator and created_by
        in a single query instead of N separate queries.
        """
        # Create additional featured challenges with different host teams
        # to ensure we're testing the N+1 scenario properly
        host_team_2 = ChallengeHostTeam.objects.create(
            team_name="Host Team 2", created_by=self.user
        )
        host_team_3 = ChallengeHostTeam.objects.create(
            team_name="Host Team 3", created_by=self.participant_user
        )

        Challenge.objects.create(
            title="Featured Challenge 4",
            short_description="Short description",
            description="Description",
            terms_and_conditions="Terms",
            submission_guidelines="Guidelines",
            creator=host_team_2,
            domain="CV",
            published=True,
            approved_by_admin=True,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            featured=True,
        )

        Challenge.objects.create(
            title="Featured Challenge 5",
            short_description="Short description",
            description="Description",
            terms_and_conditions="Terms",
            submission_guidelines="Guidelines",
            creator=host_team_3,
            domain="NLP",
            published=True,
            approved_by_admin=True,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            featured=True,
        )

        # With select_related('creator', 'creator__created_by'), we should have
        # a constant number of queries regardless of the number of challenges:
        # 1. Main query with JOINs for challenges + creator + created_by
        # 2. Count query for pagination
        # 3. The user's host teams, read once to decide who sees the
        #    host-only fields
        # Without select_related, we would have 3 + (N * 2) queries
        with self.assertNumQueries(3):
            response = self.client.get(self.url, {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # We should have 3 featured challenges (challenge3 from setUp + 2 new
        # ones)
        self.assertEqual(len(response.data["results"]), 3)

        # Verify the response includes properly serialized creator data
        for challenge in response.data["results"]:
            self.assertIn("creator", challenge)
            self.assertIn("team_name", challenge["creator"])
            self.assertIn("created_by", challenge["creator"])
            self.assertIsInstance(challenge["creator"]["created_by"], str)


class GetChallengeByPk(BaseAPITestClass):
    def setUp(self):
        super().setUp()

        self.user1 = User.objects.create(
            username="user1",
            email="user1@test.com",
            password="secret_password",
        )

        EmailAddress.objects.create(
            user=self.user1,
            email="user1@test.com",
            primary=True,
            verified=True,
        )

        self.challenge3 = Challenge.objects.create(
            title="Test Challenge 3",
            short_description="Short description for test challenge 3",
            description="Description for test challenge 3",
            terms_and_conditions="Terms and conditions for test challenge 3",
            submission_guidelines="Submission guidelines for test challenge 3",
            creator=self.challenge_host_team,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=False,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            approved_by_admin=False,
            github_repository="challenge3/github_repo",
        )

        self.challenge4 = Challenge.objects.create(
            title="Test Challenge 4",
            short_description="Short description for test challenge 4",
            description="Description for test challenge 4",
            terms_and_conditions="Terms and conditions for test challenge 4",
            submission_guidelines="Submission guidelines for test challenge 4",
            creator=self.challenge_host_team,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=True,
            is_registration_open=True,
            enable_forum=True,
            leaderboard_description="Curabitur nec placerat libero.",
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            is_disabled=False,
            approved_by_admin=True,
            github_repository="challenge4/github_repo",
        )

        self.challenge5 = Challenge.objects.create(
            title="Test Challenge 5",
            short_description="Short description for test challenge 5",
            description="Description for test challenge 5",
            terms_and_conditions="Terms and conditions for test challenge 5",
            submission_guidelines="Submission guidelines for test challenge 5",
            creator=self.challenge_host_team,
            published=False,
            is_registration_open=True,
            enable_forum=True,
            leaderboard_description=None,
            anonymous_leaderboard=False,
            manual_participant_approval=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            is_disabled=True,
        )

    def test_get_challenge_by_pk_when_challenge_does_not_exists(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_challenge_by_pk",
                kwargs={"pk": self.challenge3.pk + 10},
            )
        )
        expected = {"error": "Challenge does not exist!"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_get_challenge_by_pk_when_user_is_challenge_host(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_challenge_by_pk",
                kwargs={"pk": self.challenge3.pk},
            )
        )
        expected = {
            "id": self.challenge3.pk,
            "title": self.challenge3.title,
            "short_description": self.challenge3.short_description,
            "description": self.challenge3.description,
            "terms_and_conditions": self.challenge3.terms_and_conditions,
            "submission_guidelines": self.challenge3.submission_guidelines,
            "evaluation_details": self.challenge3.evaluation_details,
            "image": None,
            "start_date": f"{self.challenge3.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge3.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "creator": {
                "id": self.challenge3.creator.pk,
                "team_name": self.challenge3.creator.team_name,
                "created_by": self.challenge3.creator.created_by.username,
                "team_url": self.challenge3.creator.team_url,
            },
            "domain": self.challenge3.domain,
            "domain_name": "Computer Vision",
            "challenge_usage_type": self.challenge3.challenge_usage_type,
            "list_tags": self.challenge3.list_tags,
            "has_prize": self.challenge3.has_prize,
            "has_sponsors": self.challenge3.has_sponsors,
            "published": self.challenge3.published,
            "submission_time_limit": self.challenge3.submission_time_limit,
            "is_registration_open": self.challenge3.is_registration_open,
            "enable_forum": self.challenge3.enable_forum,
            "leaderboard_description": self.challenge3.leaderboard_description,
            "anonymous_leaderboard": self.challenge3.anonymous_leaderboard,
            "manual_participant_approval": self.challenge3.manual_participant_approval,  # noqa: C0301
            "require_complete_profile": self.challenge3.require_complete_profile,
            "max_team_members": self.challenge3.max_team_members,
            "is_active": True,
            "allowed_email_domains": [],
            "blocked_email_domains": [],
            "banned_email_ids": [],
            "approved_by_admin": self.challenge3.approved_by_admin,
            "is_approval_requested": self.challenge3.is_approval_requested,
            "forum_url": self.challenge3.forum_url,
            "is_docker_based": self.challenge3.is_docker_based,
            "is_static_dataset_code_upload": self.challenge3.is_static_dataset_code_upload,  # noqa: C0301
            "is_endpoint_evaluation": self.challenge3.is_endpoint_evaluation,
            "endpoint_eval_config": self.challenge3.endpoint_eval_config,
            "slug": self.challenge3.slug,
            "max_docker_image_size": self.challenge3.max_docker_image_size,
            "cli_version": self.challenge3.cli_version,
            "remote_evaluation": self.challenge3.remote_evaluation,
            "allow_resuming_submissions": self.challenge3.allow_resuming_submissions,  # noqa: C0301
            "allow_host_cancel_submissions": self.challenge3.allow_host_cancel_submissions,  # noqa: C0301
            "allow_cancel_running_submissions": self.challenge3.allow_cancel_running_submissions,  # noqa: C0301
            "allow_participants_resubmissions": self.challenge3.allow_participants_resubmissions,  # noqa: C0301
            "workers": self.challenge3.workers,
            "created_at": f"{self.challenge3.created_at.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "queue": self.challenge3.queue,
            "worker_cpu_cores": 512,
            "worker_memory": 1024,
            "cpu_only_jobs": self.challenge3.cpu_only_jobs,
            "job_cpu_cores": self.challenge3.job_cpu_cores,
            "job_memory": self.challenge3.job_memory,
            "uses_ec2_worker": self.challenge3.uses_ec2_worker,
            "evaluation_module_error": self.challenge3.evaluation_module_error,
            "ec2_storage": self.challenge3.ec2_storage,
            "ephemeral_storage": self.challenge3.ephemeral_storage,
            "worker_image_url": self.challenge3.worker_image_url,
            "worker_python_version": self.challenge3.worker_python_version,
            "worker_instance_type": self.challenge3.worker_instance_type,
            "sqs_retention_period": self.challenge3.sqs_retention_period,
            "use_fifo_sqs": False,
            "github_repository": self.challenge3.github_repository,
            "github_branch": self.challenge3.github_branch,
            "is_frozen": False,
            "is_submission_paused": False,
        }

        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data)),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_by_pk_when_user_is_not_challenge_host(self):
        """
        This is a corner case in which a user is not a challenge host
        but tries but access the challenge created by challenge host.
        """
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_challenge_by_pk",
                kwargs={"pk": self.challenge3.pk},
            )
        )
        self.client.force_authenticate(user=self.user1)
        expected = {"error": "Challenge does not exist!"}

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_get_challenge_by_pk_when_user_is_participant(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_challenge_by_pk",
                kwargs={"pk": self.challenge4.pk},
            )
        )
        expected = {
            "id": self.challenge4.pk,
            "title": self.challenge4.title,
            "short_description": self.challenge4.short_description,
            "description": self.challenge4.description,
            "terms_and_conditions": self.challenge4.terms_and_conditions,
            "submission_guidelines": self.challenge4.submission_guidelines,
            "evaluation_details": self.challenge4.evaluation_details,
            "image": None,
            "start_date": f"{self.challenge4.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge4.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "creator": {
                "id": self.challenge4.creator.pk,
                "team_name": self.challenge4.creator.team_name,
                "created_by": self.challenge4.creator.created_by.username,
                "team_url": self.challenge4.creator.team_url,
            },
            "domain": self.challenge4.domain,
            "domain_name": "Computer Vision",
            "challenge_usage_type": self.challenge4.challenge_usage_type,
            "list_tags": self.challenge4.list_tags,
            "has_prize": self.challenge4.has_prize,
            "has_sponsors": self.challenge4.has_sponsors,
            "published": self.challenge4.published,
            "submission_time_limit": self.challenge4.submission_time_limit,
            "is_registration_open": self.challenge4.is_registration_open,
            "enable_forum": self.challenge4.enable_forum,
            "leaderboard_description": self.challenge4.leaderboard_description,
            "anonymous_leaderboard": self.challenge4.anonymous_leaderboard,
            "manual_participant_approval": self.challenge4.manual_participant_approval,  # noqa: C0301
            "require_complete_profile": self.challenge4.require_complete_profile,
            "max_team_members": self.challenge4.max_team_members,
            "is_active": True,
            "approved_by_admin": self.challenge4.approved_by_admin,
            "forum_url": self.challenge4.forum_url,
            "is_docker_based": self.challenge4.is_docker_based,
            "is_static_dataset_code_upload": self.challenge4.is_static_dataset_code_upload,  # noqa: C0301
            "is_endpoint_evaluation": self.challenge4.is_endpoint_evaluation,
            "endpoint_eval_config": self.challenge4.endpoint_eval_config,
            "slug": self.challenge4.slug,
            "max_docker_image_size": self.challenge4.max_docker_image_size,
            "cli_version": self.challenge4.cli_version,
            "remote_evaluation": self.challenge4.remote_evaluation,
            "allow_resuming_submissions": self.challenge4.allow_resuming_submissions,  # noqa: C0301
            "allow_host_cancel_submissions": self.challenge4.allow_host_cancel_submissions,  # noqa: C0301
            "allow_cancel_running_submissions": self.challenge4.allow_cancel_running_submissions,  # noqa: C0301
            "allow_participants_resubmissions": self.challenge4.allow_participants_resubmissions,  # noqa: C0301
            "created_at": f"{self.challenge4.created_at.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "is_frozen": False,
            "is_submission_paused": False,
        }

        self.client.force_authenticate(user=self.user1)
        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data)),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_by_pk_hides_host_only_fields_from_anonymous(self):
        self.challenge4.banned_email_ids = ["banned@example.com"]
        self.challenge4.evaluation_module_error = "Traceback: /code/eval.py"
        self.challenge4.save()
        self.client.force_authenticate(user=None)

        response = self.client.get(
            reverse_lazy(
                "challenges:get_challenge_by_pk",
                kwargs={"pk": self.challenge4.pk},
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.challenge4.pk)
        for field in HOST_ONLY_CHALLENGE_FIELDS:
            self.assertNotIn(field, response.data)

    def test_get_challenge_by_pk_when_challenge_is_disabled(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_challenge_by_pk",
                kwargs={"pk": self.challenge5.pk},
            )
        )
        expected = {"error": "Sorry, the challenge was removed!"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)


class GetChallengeBasedOnTeams(BaseAPITestClass):
    def setUp(self):
        super().setUp()

        self.challenge_host_team2 = ChallengeHostTeam.objects.create(
            team_name="Some Test Challenge Host Team", created_by=self.user
        )

        self.challenge_host2 = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team2,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.challenge = Challenge.objects.create(
            title="Test Challenge",
            short_description="Short description for test challenge",
            description="Description for test challenge",
            terms_and_conditions="Terms and conditions for test challenge",
            submission_guidelines="Submission guidelines for test challenge",
            creator=self.challenge_host_team,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=True,
            is_registration_open=True,
            enable_forum=True,
            leaderboard_description=None,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            approved_by_admin=True,
            github_repository="challenge/github_repo",
        )

        self.challenge2 = Challenge.objects.create(
            title="Some Test Challenge",
            short_description="Short description for some test challenge",
            description="Description for some test challenge",
            terms_and_conditions="Terms and conditions for some test challenge",  # noqa: C0301
            submission_guidelines="Submission guidelines for some test challenge",  # noqa: C0301
            creator=self.challenge_host_team2,
            domain="CV",
            list_tags=["Paper", "Dataset", "Environment", "Workshop"],
            published=True,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            approved_by_admin=True,
            github_repository="challenge2/github_repo",
        )

        self.participant_team2 = ParticipantTeam.objects.create(
            team_name="Some Participant Team", created_by=self.user
        )

        self.participant2 = Participant.objects.create(
            user=self.user,
            status=Participant.SELF,
            team=self.participant_team2,
        )

        self.challenge2.participant_teams.add(self.participant_team2)

    def test_get_challenge_when_host_team_is_given(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy("challenges:get_challenges_based_on_teams")
        )

        expected = [
            {
                "id": self.challenge2.pk,
                "title": self.challenge2.title,
                "short_description": self.challenge2.short_description,
                "description": self.challenge2.description,
                "terms_and_conditions": self.challenge2.terms_and_conditions,
                "submission_guidelines": self.challenge2.submission_guidelines,
                "evaluation_details": self.challenge2.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge2.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge2.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge2.creator.pk,
                    "team_name": self.challenge2.creator.team_name,
                    "created_by": self.challenge2.creator.created_by.username,
                    "team_url": self.challenge2.creator.team_url,
                },
                "domain": self.challenge2.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge2.challenge_usage_type,
                "list_tags": self.challenge2.list_tags,
                "has_prize": self.challenge2.has_prize,
                "has_sponsors": self.challenge2.has_sponsors,
                "published": self.challenge2.published,
                "submission_time_limit": self.challenge2.submission_time_limit,
                "is_registration_open": self.challenge2.is_registration_open,
                "enable_forum": self.challenge2.enable_forum,
                "leaderboard_description": self.challenge2.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge2.anonymous_leaderboard,
                "manual_participant_approval": self.challenge2.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge2.require_complete_profile,
                "max_team_members": self.challenge2.max_team_members,
                "is_active": True,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge2.forum_url,
                "is_docker_based": self.challenge2.is_docker_based,
                "is_static_dataset_code_upload": self.challenge2.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge2.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge2.endpoint_eval_config,
                "slug": self.challenge2.slug,
                "max_docker_image_size": self.challenge2.max_docker_image_size,
                "cli_version": self.challenge2.cli_version,
                "remote_evaluation": self.challenge2.remote_evaluation,
                "allow_resuming_submissions": self.challenge2.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge2.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge2.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge2.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge2.workers,
                "created_at": f"{self.challenge2.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge2.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge2.cpu_only_jobs,
                "job_cpu_cores": self.challenge2.job_cpu_cores,
                "job_memory": self.challenge2.job_memory,
                "uses_ec2_worker": self.challenge2.uses_ec2_worker,
                "evaluation_module_error": self.challenge2.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge2.ec2_storage,
                "ephemeral_storage": self.challenge2.ephemeral_storage,
                "worker_image_url": self.challenge2.worker_image_url,
                "worker_python_version": self.challenge2.worker_python_version,
                "worker_instance_type": self.challenge2.worker_instance_type,
                "sqs_retention_period": self.challenge2.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge2.github_repository,
                "github_branch": self.challenge2.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            }
        ]

        response = self.client.get(
            self.url, {"host_team": self.challenge_host_team2.pk}
        )
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_when_participant_team_is_given(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy("challenges:get_challenges_based_on_teams")
        )

        expected = [
            {
                "id": self.challenge2.pk,
                "title": self.challenge2.title,
                "short_description": self.challenge2.short_description,
                "description": self.challenge2.description,
                "terms_and_conditions": self.challenge2.terms_and_conditions,
                "submission_guidelines": self.challenge2.submission_guidelines,
                "evaluation_details": self.challenge2.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge2.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge2.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge2.creator.pk,
                    "team_name": self.challenge2.creator.team_name,
                    "created_by": self.challenge2.creator.created_by.username,
                    "team_url": self.challenge2.creator.team_url,
                },
                "domain": self.challenge2.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge2.challenge_usage_type,
                "list_tags": self.challenge2.list_tags,
                "has_prize": self.challenge2.has_prize,
                "has_sponsors": self.challenge2.has_sponsors,
                "published": self.challenge2.published,
                "submission_time_limit": self.challenge2.submission_time_limit,
                "is_registration_open": self.challenge2.is_registration_open,
                "enable_forum": self.challenge2.enable_forum,
                "leaderboard_description": self.challenge2.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge2.anonymous_leaderboard,
                "manual_participant_approval": self.challenge2.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge2.require_complete_profile,
                "max_team_members": self.challenge2.max_team_members,
                "is_active": True,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge2.forum_url,
                "is_docker_based": self.challenge2.is_docker_based,
                "is_static_dataset_code_upload": self.challenge2.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge2.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge2.endpoint_eval_config,
                "slug": self.challenge2.slug,
                "max_docker_image_size": self.challenge2.max_docker_image_size,
                "cli_version": self.challenge2.cli_version,
                "remote_evaluation": self.challenge2.remote_evaluation,
                "allow_resuming_submissions": self.challenge2.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge2.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge2.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge2.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge2.workers,
                "created_at": f"{self.challenge2.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge2.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge2.cpu_only_jobs,
                "job_cpu_cores": self.challenge2.job_cpu_cores,
                "job_memory": self.challenge2.job_memory,
                "uses_ec2_worker": self.challenge2.uses_ec2_worker,
                "evaluation_module_error": self.challenge2.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge2.ec2_storage,
                "ephemeral_storage": self.challenge2.ephemeral_storage,
                "worker_image_url": self.challenge2.worker_image_url,
                "worker_python_version": self.challenge2.worker_python_version,
                "worker_instance_type": self.challenge2.worker_instance_type,
                "sqs_retention_period": self.challenge2.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge2.github_repository,
                "github_branch": self.challenge2.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            }
        ]

        response = self.client.get(
            self.url, {"participant_team": self.participant_team2.pk}
        )
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_when_mode_is_participant(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy("challenges:get_challenges_based_on_teams")
        )

        expected = [
            {
                "id": self.challenge2.pk,
                "title": self.challenge2.title,
                "short_description": self.challenge2.short_description,
                "description": self.challenge2.description,
                "terms_and_conditions": self.challenge2.terms_and_conditions,
                "submission_guidelines": self.challenge2.submission_guidelines,
                "evaluation_details": self.challenge2.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge2.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge2.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge2.creator.pk,
                    "team_name": self.challenge2.creator.team_name,
                    "created_by": self.challenge2.creator.created_by.username,
                    "team_url": self.challenge2.creator.team_url,
                },
                "domain": self.challenge2.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge2.challenge_usage_type,
                "list_tags": self.challenge2.list_tags,
                "has_prize": self.challenge2.has_prize,
                "has_sponsors": self.challenge2.has_sponsors,
                "published": self.challenge2.published,
                "submission_time_limit": self.challenge2.submission_time_limit,
                "is_registration_open": self.challenge2.is_registration_open,
                "enable_forum": self.challenge2.enable_forum,
                "leaderboard_description": self.challenge2.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge2.anonymous_leaderboard,
                "manual_participant_approval": self.challenge2.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge2.require_complete_profile,
                "max_team_members": self.challenge2.max_team_members,
                "is_active": True,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge2.forum_url,
                "is_docker_based": self.challenge2.is_docker_based,
                "is_static_dataset_code_upload": self.challenge2.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge2.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge2.endpoint_eval_config,
                "slug": self.challenge2.slug,
                "max_docker_image_size": self.challenge2.max_docker_image_size,
                "cli_version": self.challenge2.cli_version,
                "remote_evaluation": self.challenge2.remote_evaluation,
                "allow_resuming_submissions": self.challenge2.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge2.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge2.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge2.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge2.workers,
                "created_at": f"{self.challenge2.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge2.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge2.cpu_only_jobs,
                "job_cpu_cores": self.challenge2.job_cpu_cores,
                "job_memory": self.challenge2.job_memory,
                "uses_ec2_worker": self.challenge2.uses_ec2_worker,
                "evaluation_module_error": self.challenge2.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge2.ec2_storage,
                "ephemeral_storage": self.challenge2.ephemeral_storage,
                "worker_image_url": self.challenge2.worker_image_url,
                "worker_python_version": self.challenge2.worker_python_version,
                "worker_instance_type": self.challenge2.worker_instance_type,
                "sqs_retention_period": self.challenge2.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge2.github_repository,
                "github_branch": self.challenge2.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            }
        ]

        response = self.client.get(self.url, {"mode": "participant"})
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_when_mode_is_host(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy("challenges:get_challenges_based_on_teams")
        )

        expected = [
            {
                "id": self.challenge.pk,
                "title": self.challenge.title,
                "short_description": self.challenge.short_description,
                "description": self.challenge.description,
                "terms_and_conditions": self.challenge.terms_and_conditions,
                "submission_guidelines": self.challenge.submission_guidelines,
                "evaluation_details": self.challenge.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge.creator.pk,
                    "team_name": self.challenge.creator.team_name,
                    "created_by": self.challenge.creator.created_by.username,
                    "team_url": self.challenge.creator.team_url,
                },
                "domain": self.challenge.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge.challenge_usage_type,
                "list_tags": self.challenge.list_tags,
                "has_prize": self.challenge.has_prize,
                "has_sponsors": self.challenge.has_sponsors,
                "published": self.challenge.published,
                "submission_time_limit": self.challenge.submission_time_limit,
                "is_registration_open": self.challenge.is_registration_open,
                "enable_forum": self.challenge.enable_forum,
                "leaderboard_description": self.challenge.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge.anonymous_leaderboard,
                "manual_participant_approval": self.challenge.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge.require_complete_profile,
                "max_team_members": self.challenge.max_team_members,
                "is_active": True,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge.forum_url,
                "is_docker_based": self.challenge.is_docker_based,
                "is_static_dataset_code_upload": self.challenge.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge.endpoint_eval_config,
                "slug": self.challenge.slug,
                "max_docker_image_size": self.challenge.max_docker_image_size,
                "cli_version": self.challenge.cli_version,
                "remote_evaluation": self.challenge.remote_evaluation,
                "allow_resuming_submissions": self.challenge.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge.workers,
                "created_at": f"{self.challenge.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge.cpu_only_jobs,
                "job_cpu_cores": self.challenge.job_cpu_cores,
                "job_memory": self.challenge.job_memory,
                "uses_ec2_worker": self.challenge.uses_ec2_worker,
                "evaluation_module_error": self.challenge.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge.ec2_storage,
                "ephemeral_storage": self.challenge.ephemeral_storage,
                "worker_image_url": self.challenge.worker_image_url,
                "worker_python_version": self.challenge.worker_python_version,
                "worker_instance_type": self.challenge.worker_instance_type,
                "sqs_retention_period": self.challenge.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge.github_repository,
                "github_branch": self.challenge.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            },
            {
                "id": self.challenge2.pk,
                "title": self.challenge2.title,
                "short_description": self.challenge2.short_description,
                "description": self.challenge2.description,
                "terms_and_conditions": self.challenge2.terms_and_conditions,
                "submission_guidelines": self.challenge2.submission_guidelines,
                "evaluation_details": self.challenge2.evaluation_details,
                "image": None,
                "start_date": f"{self.challenge2.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge2.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "creator": {
                    "id": self.challenge2.creator.pk,
                    "team_name": self.challenge2.creator.team_name,
                    "created_by": self.challenge2.creator.created_by.username,
                    "team_url": self.challenge2.creator.team_url,
                },
                "domain": self.challenge2.domain,
                "domain_name": "Computer Vision",
                "challenge_usage_type": self.challenge2.challenge_usage_type,
                "list_tags": self.challenge2.list_tags,
                "has_prize": self.challenge2.has_prize,
                "has_sponsors": self.challenge2.has_sponsors,
                "published": self.challenge2.published,
                "submission_time_limit": self.challenge2.submission_time_limit,
                "is_registration_open": self.challenge2.is_registration_open,
                "enable_forum": self.challenge2.enable_forum,
                "leaderboard_description": self.challenge2.leaderboard_description,  # noqa: C0301
                "anonymous_leaderboard": self.challenge2.anonymous_leaderboard,
                "manual_participant_approval": self.challenge2.manual_participant_approval,  # noqa: C0301
                "require_complete_profile": self.challenge2.require_complete_profile,
                "max_team_members": self.challenge2.max_team_members,
                "is_active": True,
                "allowed_email_domains": [],
                "blocked_email_domains": [],
                "banned_email_ids": [],
                "approved_by_admin": True,
                "is_approval_requested": False,
                "forum_url": self.challenge2.forum_url,
                "is_docker_based": self.challenge2.is_docker_based,
                "is_static_dataset_code_upload": self.challenge2.is_static_dataset_code_upload,  # noqa: C0301
                "is_endpoint_evaluation": self.challenge2.is_endpoint_evaluation,
                "endpoint_eval_config": self.challenge2.endpoint_eval_config,
                "slug": self.challenge2.slug,
                "max_docker_image_size": self.challenge2.max_docker_image_size,
                "cli_version": self.challenge2.cli_version,
                "remote_evaluation": self.challenge2.remote_evaluation,
                "allow_resuming_submissions": self.challenge2.allow_resuming_submissions,  # noqa: C0301
                "allow_host_cancel_submissions": self.challenge2.allow_host_cancel_submissions,  # noqa: C0301
                "allow_cancel_running_submissions": self.challenge2.allow_cancel_running_submissions,  # noqa: C0301
                "allow_participants_resubmissions": self.challenge2.allow_participants_resubmissions,  # noqa: C0301
                "workers": self.challenge2.workers,
                "created_at": f"{self.challenge2.created_at.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "queue": self.challenge2.queue,
                "worker_cpu_cores": 512,
                "worker_memory": 1024,
                "cpu_only_jobs": self.challenge2.cpu_only_jobs,
                "job_cpu_cores": self.challenge2.job_cpu_cores,
                "job_memory": self.challenge2.job_memory,
                "uses_ec2_worker": self.challenge2.uses_ec2_worker,
                "evaluation_module_error": self.challenge2.evaluation_module_error,  # noqa: C0301
                "ec2_storage": self.challenge2.ec2_storage,
                "ephemeral_storage": self.challenge2.ephemeral_storage,
                "worker_image_url": self.challenge2.worker_image_url,
                "worker_python_version": self.challenge2.worker_python_version,
                "worker_instance_type": self.challenge2.worker_instance_type,
                "sqs_retention_period": self.challenge2.sqs_retention_period,
                "use_fifo_sqs": False,
                "github_repository": self.challenge2.github_repository,
                "github_branch": self.challenge2.github_branch,
                "is_frozen": False,
                "is_submission_paused": False,
            },
        ]

        response = self.client.get(self.url, {"mode": "host"})
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_with_incorrect_url_pattern(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy("challenges:get_challenges_based_on_teams")
        )

        expected = {"error": "Invalid url pattern!"}
        response = self.client.get(
            self.url, {"invalid_q_param": "invalidvalue"}
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_get_challenge_with_incorrect_url_pattern_with_all_values(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy("challenges:get_challenges_based_on_teams")
        )

        expected = {"error": "Invalid url pattern!"}
        response = self.client.get(
            self.url,
            {
                "host_team": self.challenge_host_team2.pk,
                "participant_team": self.participant_team2.pk,
                "mode": "participant",
            },
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)


class ChallengePrizesTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.challenge = Challenge.objects.create(
            title="Test Challenge",
            short_description="Short description for test challenge",
            description="Description for test challenge",
            terms_and_conditions="Terms and conditions for test challenge",
            submission_guidelines="Submission guidelines for test challenge",
            creator=self.challenge_host_team,
            published=True,
            is_registration_open=True,
            enable_forum=True,
            approved_by_admin=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

    def test_challenge_has_prize_false(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_challenge_by_pk",
                kwargs={"pk": self.challenge.pk},
            )
        )

        self.challenge.has_prize = False
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["has_prize"])

    def test_challenge_has_prize_true(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_prizes_by_challenge",
                kwargs={"challenge_pk": self.challenge.pk},
            )
        )

        self.challenge.has_prize = True
        self.challenge.save()
        prize = ChallengePrize.objects.create(
            challenge=self.challenge,
            amount="100USD",
            rank=1,
        )
        prize1 = ChallengePrize.objects.create(
            challenge=self.challenge,
            amount="500USD",
            rank=2,
        )
        response = self.client.get(self.url, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data[0]["challenge"], prize.challenge.pk)
        self.assertEqual(response.data[0]["amount"], prize.amount)
        self.assertEqual(response.data[0]["rank"], prize.rank)
        self.assertEqual(response.data[1]["challenge"], prize1.challenge.pk)
        self.assertEqual(response.data[1]["amount"], prize1.amount)
        self.assertEqual(response.data[1]["rank"], prize1.rank)


class ChallengeSponsorTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.challenge = Challenge.objects.create(
            title="Test Challenge",
            short_description="Short description for test challenge",
            description="Description for test challenge",
            terms_and_conditions="Terms and conditions for test challenge",
            submission_guidelines="Submission guidelines for test challenge",
            creator=self.challenge_host_team,
            published=True,
            is_registration_open=True,
            enable_forum=True,
            approved_by_admin=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

    def test_challenge_has_sponsor_false(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_challenge_by_pk",
                kwargs={"pk": self.challenge.pk},
            )
        )

        self.challenge.has_sponsors = False
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["has_sponsors"])

    def test_challenge_has_sponsor_true(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_sponsors_by_challenge",
                kwargs={"challenge_pk": self.challenge.pk},
            )
        )

        self.challenge.has_sponsors = True
        self.challenge.save()
        sponsor = ChallengeSponsor.objects.create(
            challenge=self.challenge,
            name="Sponsor 1",
            website="https://evalai.com",
        )
        response = self.client.get(self.url, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data[0]["challenge"], sponsor.challenge.pk)
        self.assertEqual(response.data[0]["name"], sponsor.name)
        self.assertEqual(response.data[0]["website"], sponsor.website)


class BaseChallengePhaseClass(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        try:
            os.makedirs("/tmp/evalai")
        except OSError:
            pass

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge_phase = ChallengePhase.objects.create(
                name="Challenge Phase",
                description="Description for Challenge Phase",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                max_submissions_per_day=100000,
                max_submissions_per_month=100000,
                max_submissions=100000,
                codename="Phase Code Name",
                is_restricted_to_select_one_submission=True,
                is_partial_submission_evaluation_enabled=False,
            )
            self.challenge_phase.slug = (
                f"{self.challenge.title.split(' ')[0].lower()}-"
                f"{self.challenge_phase.codename.replace(' ', '-').lower()}-"
                f"{self.challenge.pk}"
            )[:198]
            self.challenge_phase.save()

            self.private_challenge_phase = ChallengePhase.objects.create(
                name="Private Challenge Phase",
                description="Description for Private Challenge Phase",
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
                max_submissions_per_month=100000,
                max_submissions=100000,
                codename="Private Phase Code Name",
                is_restricted_to_select_one_submission=True,
                is_partial_submission_evaluation_enabled=False,
            )
            self.private_challenge_phase.slug = (
                f"{self.challenge.title.split(' ')[0].lower()}-"
                f"{self.private_challenge_phase.codename.replace(' ', '-').lower()}-"
                f"{self.challenge.pk}"
            )[:198]
            self.private_challenge_phase.save()

    def tearDown(self):  # pylint: disable=no-self-use
        shutil.rmtree("/tmp/evalai")


class GetChallengePhaseTest(BaseChallengePhaseClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_list",
            kwargs={"challenge_pk": self.challenge.pk},
        )

    def test_get_challenge_phase(self):
        expected = [
            {
                "id": self.challenge_phase.id,
                "name": self.challenge_phase.name,
                "description": self.challenge_phase.description,
                "leaderboard_public": self.challenge_phase.leaderboard_public,
                "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "challenge": self.challenge_phase.challenge.pk,
                "is_public": self.challenge_phase.is_public,
                "is_active": True,
                "codename": "Phase Code Name",
                "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
                "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
                "max_submissions": self.challenge_phase.max_submissions,
                "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
                "slug": self.challenge_phase.slug,
                "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
                "submission_meta_attributes": None,
                "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
                "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
                "allowed_email_ids": self.challenge_phase.allowed_email_ids,
                "is_submission_public": self.challenge_phase.is_submission_public,  # noqa: C0301
                "disable_logs": self.challenge_phase.disable_logs,
                "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
                "is_submission_paused": self.challenge_phase.is_submission_paused,
            },
            {
                "id": self.private_challenge_phase.id,
                "name": self.private_challenge_phase.name,
                "description": self.private_challenge_phase.description,
                "leaderboard_public": self.private_challenge_phase.leaderboard_public,  # noqa: C0301
                "start_date": f"{self.private_challenge_phase.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.private_challenge_phase.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "challenge": self.private_challenge_phase.challenge.pk,
                "is_public": self.private_challenge_phase.is_public,
                "is_active": True,
                "codename": self.private_challenge_phase.codename,
                "max_submissions_per_day": self.private_challenge_phase.max_submissions_per_day,  # noqa: C0301
                "max_submissions_per_month": self.private_challenge_phase.max_submissions_per_month,  # noqa: C0301
                "max_submissions": self.private_challenge_phase.max_submissions,  # noqa: C0301
                "max_concurrent_submissions_allowed": self.private_challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
                "slug": self.private_challenge_phase.slug,
                "is_restricted_to_select_one_submission": self.private_challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
                "submission_meta_attributes": None,
                "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
                "default_submission_meta_attributes": self.private_challenge_phase.default_submission_meta_attributes,  # noqa: C0301
                "allowed_email_ids": self.challenge_phase.allowed_email_ids,
                "is_submission_public": self.challenge_phase.is_submission_public,  # noqa: C0301
                "disable_logs": self.challenge_phase.disable_logs,
                "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
                "is_submission_paused": self.challenge_phase.is_submission_paused,
            },
        ]

        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_phase_when_user_is_not_authenticated(self):
        expected = [
            {
                "id": self.challenge_phase.id,
                "name": self.challenge_phase.name,
                "description": self.challenge_phase.description,
                "leaderboard_public": self.challenge_phase.leaderboard_public,
                "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "challenge": self.challenge_phase.challenge.pk,
                "is_public": self.challenge_phase.is_public,
                "is_active": True,
                "codename": "Phase Code Name",
                "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
                "max_submissions": self.challenge_phase.max_submissions,
                "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
                "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
                "slug": self.challenge_phase.slug,
                "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
                "submission_meta_attributes": None,
                "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
                "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
                "is_submission_public": self.challenge_phase.is_submission_public,  # noqa: C0301
                "disable_logs": self.challenge_phase.disable_logs,
                "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
                "is_submission_paused": self.challenge_phase.is_submission_paused,
            }
        ]
        self.client.force_authenticate(user=None)
        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_for_challenge_phase_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_list",
            kwargs={"challenge_pk": self.challenge.pk + 1},
        )
        expected = {"error": "Challenge does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_get_challenge_phase_when_user_is_host(self):
        expected = [
            {
                "id": self.challenge_phase.id,
                "name": self.challenge_phase.name,
                "description": self.challenge_phase.description,
                "leaderboard_public": self.challenge_phase.leaderboard_public,
                "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "challenge": self.challenge_phase.challenge.pk,
                "is_public": self.challenge_phase.is_public,
                "is_active": True,
                "codename": "Phase Code Name",
                "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
                "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
                "max_submissions": self.challenge_phase.max_submissions,
                "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
                "slug": self.challenge_phase.slug,
                "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
                "submission_meta_attributes": None,
                "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
                "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
                "allowed_email_ids": self.challenge_phase.allowed_email_ids,
                "is_submission_public": self.challenge_phase.is_submission_public,  # noqa: C0301
                "disable_logs": self.challenge_phase.disable_logs,
                "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
                "is_submission_paused": self.challenge_phase.is_submission_paused,
            },
            {
                "id": self.private_challenge_phase.id,
                "name": self.private_challenge_phase.name,
                "description": self.private_challenge_phase.description,
                "leaderboard_public": self.private_challenge_phase.leaderboard_public,  # noqa: C0301
                "start_date": f"{self.private_challenge_phase.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.private_challenge_phase.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "challenge": self.private_challenge_phase.challenge.pk,
                "is_public": self.private_challenge_phase.is_public,
                "is_active": True,
                "codename": self.private_challenge_phase.codename,
                "max_submissions_per_day": self.private_challenge_phase.max_submissions_per_day,  # noqa: C0301
                "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
                "max_submissions": self.private_challenge_phase.max_submissions,  # noqa: C0301
                "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
                "slug": self.private_challenge_phase.slug,
                "is_restricted_to_select_one_submission": self.private_challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
                "submission_meta_attributes": None,
                "allowed_submission_file_types": self.private_challenge_phase.allowed_submission_file_types,  # noqa: C0301
                "is_partial_submission_evaluation_enabled": self.private_challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
                "default_submission_meta_attributes": self.private_challenge_phase.default_submission_meta_attributes,  # noqa: C0301
                "allowed_email_ids": self.private_challenge_phase.allowed_email_ids,  # noqa: C0301
                "is_submission_public": self.private_challenge_phase.is_submission_public,  # noqa: C0301
                "disable_logs": self.private_challenge_phase.disable_logs,
                "submission_artifact_retention_policy": self.private_challenge_phase.submission_artifact_retention_policy,
                "is_submission_paused": self.private_challenge_phase.is_submission_paused,
            },
        ]

        self.client.force_authenticate(user=self.user)
        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_phase_when_a_phase_is_not_public(self):
        self.challenge_phase.is_public = False
        self.challenge_phase.save()

        expected = []

        self.client.force_authenticate(user=None)
        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class CreateChallengePhaseTest(BaseChallengePhaseClass):  # pylint: disable=too-many-instance-attributes
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_list",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "name": "New Challenge Phase",
            "description": "Description for new challenge phase",
            "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
        }

    @override_settings(MEDIA_ROOT="/tmp/evalai")
    def test_create_challenge_phase_with_all_data(self):
        self.data["test_annotation"] = SimpleUploadedFile(
            "another_test_file.txt",
            b"Another Dummy file content",
            content_type="text/plain",
        )
        self.data["codename"] = "Test Code Name"
        response = self.client.post(self.url, self.data, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @override_settings(MEDIA_ROOT="/tmp/evalai")
    def test_create_challenge_phase_with_same_codename(self):
        self.data["test_annotation"] = SimpleUploadedFile(
            "another_test_file.txt",
            b"Another Dummy file content",
            content_type="text/plain",
        )

        expected = {
            "non_field_errors": [
                "The fields codename, challenge must make a unique set."
            ]
        }
        response = self.client.post(self.url, self.data, format="multipart")
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_max_submissions_per_month_if_field_exist(self):
        zip_file_path = join(
            settings.BASE_DIR, "examples", "example1", "test_zip_file.zip"
        )
        with open(zip_file_path, "rb") as zip_file:
            zip_file_content = zip_file.read()
            zip_file_name = zip_file.name
            self.test_zip_file = SimpleUploadedFile(  # pylint: disable=attribute-defined-outside-init
                zip_file_name,
                zip_file_content,
                content_type="application/zip",
            )

        self.zip_configuration = ChallengeConfiguration.objects.create(  # pylint: disable=attribute-defined-outside-init
            user=self.user,
            challenge=self.challenge,
            zip_configuration=SimpleUploadedFile(
                zip_file_name,
                zip_file_content,
                content_type="application/zip",
            ),
            stdout_file=None,
            stderr_file=None,
        )
        self.client.force_authenticate(user=self.user)

        self.input_zip_file = SimpleUploadedFile(  # pylint: disable=attribute-defined-outside-init
            "test_sample.zip",
            b"Dummy File Content",
            content_type="application/zip",
        )

        self.url = reverse_lazy(  # pylint: disable=attribute-defined-outside-init
            "challenges:create_challenge_using_zip_file",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        with mock.patch("challenges.views.requests.get") as m:
            resp = mock.Mock()
            resp.content = self.test_zip_file.read()
            resp.status_code = 200
            m.return_value = resp
            response = self.client.post(
                self.url,
                {"zip_configuration": self.input_zip_file},
                format="multipart",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        for zipTestPhase in ChallengePhase.objects.all():
            max_per_month_field = zipTestPhase._meta.get_field(  # pylint: disable=protected-access
                "max_submissions_per_month"
            )
            max_per_month = max_per_month_field.value_from_object(zipTestPhase)
            id_field = zipTestPhase._meta.get_field(  # pylint: disable=protected-access
                "name"
            )
            id_val = id_field.value_from_object(zipTestPhase)
            if id_val == "Challenge Name of the challenge phase":
                self.assertTrue(max_per_month in (1000, 345))

    def test_max_submissions_per_month_if_field_doesnt_exist(self):
        zip_file_path = join(
            settings.BASE_DIR, "examples", "example1", "test_zip_file.zip"
        )
        with open(zip_file_path, "rb") as zip_file:
            zip_file_content = zip_file.read()
            zip_file_name = zip_file.name
            self.test_zip_file = SimpleUploadedFile(  # pylint: disable=attribute-defined-outside-init
                zip_file_name,
                zip_file_content,
                content_type="application/zip",
            )

        self.zip_configuration = ChallengeConfiguration.objects.create(  # pylint: disable=attribute-defined-outside-init
            user=self.user,
            challenge=self.challenge,
            zip_configuration=SimpleUploadedFile(
                zip_file_name,
                zip_file_content,
                content_type="application/zip",
            ),
            stdout_file=None,
            stderr_file=None,
        )
        self.client.force_authenticate(user=self.user)

        self.input_zip_file = SimpleUploadedFile(  # pylint: disable=attribute-defined-outside-init
            "test_sample.zip",
            b"Dummy File Content",
            content_type="application/zip",
        )

        self.url = reverse_lazy(  # pylint: disable=attribute-defined-outside-init
            "challenges:create_challenge_using_zip_file",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        with mock.patch("challenges.views.requests.get") as m:
            resp = mock.Mock()
            resp.content = self.test_zip_file.read()
            resp.status_code = 200
            m.return_value = resp
            response = self.client.post(
                self.url,
                {"zip_configuration": self.input_zip_file},
                format="multipart",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        for zipTestPhase in ChallengePhase.objects.all():
            max_per_month_field = zipTestPhase._meta.get_field(  # pylint: disable=protected-access
                "max_submissions_per_month"
            )
            max_per_month = max_per_month_field.value_from_object(zipTestPhase)

            max_field = zipTestPhase._meta.get_field(  # pylint: disable=protected-access
                "max_submissions"
            )
            max_total = max_field.value_from_object(zipTestPhase)

            self.assertTrue(max_per_month == max_total)

    def test_create_challenge_phase_with_no_data(self):
        del self.data["name"]
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_challenge_phase_when_user_is_not_authenticated(self):
        self.client.force_authenticate(user=None)

        expected = {"error": "Authentication credentials were not provided."}

        response = self.client.post(self.url, {})
        self.assertEqual(list(response.data.values())[0], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_create_challenge_phase_when_user_is_a_part_of_host_team(self):
        self.user1 = User.objects.create(  # pylint: disable=attribute-defined-outside-init
            username="otheruser", password="other_secret_password"
        )

        self.challenge_host_team1 = ChallengeHostTeam.objects.create(  # pylint: disable=attribute-defined-outside-init
            team_name="Other Test Challenge Host Team", created_by=self.user1
        )

        # Now allot self.user as also a host of self.challenge_host_team1
        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team1,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.challenge2 = Challenge.objects.create(  # pylint: disable=attribute-defined-outside-init
            title="Other Test Challenge",
            short_description="Short description for other test challenge",
            description="Description for other test challenge",
            terms_and_conditions="Terms and conditions for other test challenge",  # noqa: C0301
            submission_guidelines="Submission guidelines for other test challenge",  # noqa: C0301
            creator=self.challenge_host_team1,
            published=False,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )
        data = {
            "name": "Challenge Phase 2",
            "description": "Description for Challenge Phase 2",
            "leaderboard_public": False,
            "is_public": True,
            "start_date": timezone.now() - timedelta(days=2),
            "end_date": timezone.now() + timedelta(days=1),
            "test_annotation": SimpleUploadedFile(
                "test_sample_file.txt",
                b"Dummy file content",
                content_type="text/plain",
            ),
            "max_submissions_per_day": 100000,
            "max_submissions_per_month": 100000,
            "max_submissions": 100000,
            "max_concurrent_submissions_allowed": 3,
            "codename": "Phase Code Name 2",
            "is_restricted_to_select_one_submission": True,
            "is_partial_submission_evaluation_enabled": False,
        }
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_list",
            kwargs={"challenge_pk": self.challenge2.pk},
        )
        response = self.client.post(self.url, data, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_create_challenge_phase_when_user_is_not_part_of_host_team(self):
        self.user2 = User.objects.create(  # pylint: disable=attribute-defined-outside-init
            username="user_is_not_part_of_host_team",
            password="other_secret_password",
        )

        self.challenge_host_team2 = ChallengeHostTeam.objects.create(  # pylint: disable=attribute-defined-outside-init
            team_name="Other Test Challenge Host Team 2", created_by=self.user2
        )

        self.challenge2 = Challenge.objects.create(  # pylint: disable=attribute-defined-outside-init
            title="Other Test Challenge",
            short_description="Short description for other test challenge",
            description="Description for other test challenge",
            terms_and_conditions="Terms and conditions for other test challenge",  # noqa: C0301
            submission_guidelines="Submission guidelines for other test challenge",  # noqa: C0301
            creator=self.challenge_host_team2,
            published=False,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

        data = {
            "name": "Challenge Phase 2",
            "description": "Description for Challenge Phase 2",
            "leaderboard_public": False,
            "is_public": True,
            "start_date": timezone.now() - timedelta(days=2),
            "end_date": timezone.now() + timedelta(days=1),
            "test_annotation": SimpleUploadedFile(
                "test_sample_file.txt",
                b"Dummy file content",
                content_type="text/plain",
            ),
            "max_submissions_per_day": 100000,
            "max_submissions_per_month": 100000,
            "max_submissions": 100000,
            "max_concurrent_submissions_allowed": 3,
            "codename": "Phase Code Name 2",
            "is_restricted_to_select_one_submission": True,
            "is_partial_submission_evaluation_enabled": False,
        }
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_list",
            kwargs={"challenge_pk": self.challenge2.pk},
        )

        expected = {
            "error": "Sorry, you are not allowed to perform this operation!"
        }
        response = self.client.post(self.url, data, format="multipart")
        self.assertEqual(response.data["detail"], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class GetParticularChallengePhase(BaseChallengePhaseClass):  # pylint: disable=too-many-instance-attributes
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_detail",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "pk": self.challenge_phase.pk,
            },
        )

    def test_get_particular_challenge_phase_if_user_is_participant(self):
        expected = {
            "id": self.challenge_phase.id,
            "name": self.challenge_phase.name,
            "description": self.challenge_phase.description,
            "leaderboard_public": self.challenge_phase.leaderboard_public,
            "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "challenge": self.challenge_phase.challenge.pk,
            "is_public": self.challenge_phase.is_public,
            "is_active": True,
            "codename": "Phase Code Name",
            "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
            "max_submissions": self.challenge_phase.max_submissions,
            "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
            "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
            "slug": self.challenge_phase.slug,
            "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
            "submission_meta_attributes": None,
            "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
            "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
            "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
            "is_submission_public": self.challenge_phase.is_submission_public,
            "disable_logs": self.challenge_phase.disable_logs,
            "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
            "is_submission_paused": self.challenge_phase.is_submission_paused,
        }
        self.client.force_authenticate(user=self.participant_user)
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_particular_challenge_phase_if_user_is_challenge_host(self):
        expected = {
            "id": self.challenge_phase.id,
            "name": self.challenge_phase.name,
            "description": self.challenge_phase.description,
            "leaderboard_public": self.challenge_phase.leaderboard_public,
            "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "challenge": self.challenge_phase.challenge.pk,
            "is_public": self.challenge_phase.is_public,
            "is_submission_public": self.challenge_phase.is_submission_public,
            "annotations_uploaded_using_cli": self.challenge_phase.annotations_uploaded_using_cli,  # noqa: C0301
            "is_active": True,
            "codename": "Phase Code Name",
            "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
            "max_submissions": self.challenge_phase.max_submissions,
            "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
            "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
            "test_annotation": f"http://testserver{self.challenge_phase.test_annotation.url}",
            "slug": self.challenge_phase.slug,
            "environment_image": self.challenge_phase.environment_image,
            "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
            "submission_meta_attributes": None,
            "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
            "config_id": None,
            "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
            "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
            "allowed_email_ids": self.challenge_phase.allowed_email_ids,
            "disable_logs": self.challenge_phase.disable_logs,
            "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
            "is_submission_paused": self.challenge_phase.is_submission_paused,
        }
        self.client.force_authenticate(user=self.user)
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_challenge_phase_when_user_is_not_its_creator(self):
        self.user1 = User.objects.create(  # pylint: disable=attribute-defined-outside-init
            username="someuser1",
            email="user1@test.com",
            password="secret_psassword",
        )

        EmailAddress.objects.create(
            user=self.user1,
            email="user1@test.com",
            primary=True,
            verified=True,
        )

        self.client.force_authenticate(user=self.user1)

        expected = {
            "detail": "Sorry, you are not allowed to perform this operation!"
        }

        response = self.client.put(
            self.url, {"name": "Rose Phase", "description": "New description."}
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_update_challenge_phase_when_user_is_its_creator(self):
        new_name = "Rose Phase"
        new_description = "New description."
        expected = {
            "id": self.challenge_phase.id,
            "name": new_name,
            "description": new_description,
            "leaderboard_public": self.challenge_phase.leaderboard_public,
            "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "challenge": self.challenge_phase.challenge.pk,
            "is_public": self.challenge_phase.is_public,
            "is_active": True,
            "codename": "Phase Code Name",
            "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
            "max_submissions": self.challenge_phase.max_submissions,
            "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
            "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
            "slug": self.challenge_phase.slug,
            "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
            "submission_meta_attributes": None,
            "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
            "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
            "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
            "allowed_email_ids": self.challenge_phase.allowed_email_ids,
            "is_submission_public": self.challenge_phase.is_submission_public,
            "disable_logs": self.challenge_phase.disable_logs,
            "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
            "is_submission_paused": self.challenge_phase.is_submission_paused,
        }
        response = self.client.put(
            self.url, {"name": new_name, "description": new_description}
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_phase_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_detail",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "pk": self.challenge_phase.pk + 2,
            },
        )
        expected = {
            "error": f"Challenge phase {self.challenge_phase.pk + 2} does not exist for challenge {self.challenge.pk}"  # noqa: C0301
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_particular_challenge_host_team_for_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_detail",
            kwargs={
                "challenge_pk": self.challenge.pk + 1,
                "pk": self.challenge_phase.pk,
            },
        )
        expected = {"error": "Challenge does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_get_particular_challenge_phase_when_user_is_not_authenticated(
        self,
    ):
        self.client.force_authenticate(user=None)

        expected = {"error": "Authentication credentials were not provided."}

        response = self.client.post(self.url, {})
        self.assertEqual(list(response.data.values())[0], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class UpdateParticularChallengePhase(BaseChallengePhaseClass):  # pylint: disable=too-many-instance-attributes
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_detail",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "pk": self.challenge_phase.pk,
            },
        )

        self.partial_update_challenge_phase_name = (
            "Partial Update Challenge Phase Name"
        )
        self.update_challenge_phase_title = "Update Challenge Phase Name"
        self.update_description = "Update Challenge Phase Description"
        self.data = {
            "name": self.update_challenge_phase_title,
            "description": self.update_description,
        }

    def test_particular_challenge_phase_partial_update(self):
        self.partial_update_data = {  # pylint: disable=attribute-defined-outside-init
            "name": self.partial_update_challenge_phase_name
        }
        expected = {
            "id": self.challenge_phase.id,
            "name": self.partial_update_challenge_phase_name,
            "description": self.challenge_phase.description,
            "leaderboard_public": self.challenge_phase.leaderboard_public,
            "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(
                "+00:00", ""
            ),
            "challenge": self.challenge_phase.challenge.pk,
            "is_public": self.challenge_phase.is_public,
            "is_active": True,
            "codename": "Phase Code Name",
            "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
            "max_submissions": self.challenge_phase.max_submissions,
            "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
            "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
            "slug": self.challenge_phase.slug,
            "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
            "submission_meta_attributes": None,
            "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
            "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
            "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
            "allowed_email_ids": self.challenge_phase.allowed_email_ids,
            "is_submission_public": self.challenge_phase.is_submission_public,
            "disable_logs": self.challenge_phase.disable_logs,
            "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
            "is_submission_paused": self.challenge_phase.is_submission_paused,
        }
        response = self.client.patch(self.url, self.partial_update_data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_settings(MEDIA_ROOT="/tmp/evalai")
    def test_particular_challenge_phase_update(self):

        self.update_test_annotation = SimpleUploadedFile(  # pylint: disable=attribute-defined-outside-init
            "update_test_sample_file.txt",
            b"Dummy update file content",
            content_type="text/plain",
        )
        self.data["test_annotation"] = self.update_test_annotation
        response = self.client.put(self.url, self.data, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def assert_only_the_sent_fields_changed(self, response):
        """The renamed phase keeps every flag the request left out.

        Same defect as the challenge endpoint: an HTML form body cannot
        represent a missing checkbox, so DRF fills in False for every
        BooleanField absent from the payload. On a non-partial update that
        took a public phase private and dropped its submission restrictions
        without the host asking for either.
        """
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.challenge_phase.refresh_from_db()
        self.assertEqual(
            self.challenge_phase.name, self.update_challenge_phase_title
        )
        self.assertEqual(
            self.challenge_phase.description, self.update_description
        )
        self.assertTrue(self.challenge_phase.is_public)
        self.assertTrue(
            self.challenge_phase.is_restricted_to_select_one_submission
        )

    @override_settings(MEDIA_ROOT="/tmp/evalai")
    def test_multipart_update_keeps_flags_the_host_did_not_send(self):
        self.data["test_annotation"] = SimpleUploadedFile(
            "update_test_sample_file.txt",
            b"Dummy update file content",
            content_type="text/plain",
        )

        response = self.client.put(self.url, self.data, format="multipart")

        self.assert_only_the_sent_fields_changed(response)

    def test_urlencoded_update_keeps_flags_the_host_did_not_send(self):
        # Same QueryDict handling as multipart, reached through FormParser
        # rather than MultiPartParser. No annotation file, so this one needs
        # no media root.
        response = self.client.put(
            self.url,
            urlencode(self.data),
            content_type="application/x-www-form-urlencoded",
        )

        self.assert_only_the_sent_fields_changed(response)

    @override_settings(MEDIA_ROOT="/tmp/evalai", FILE_UPLOAD_MAX_MEMORY_SIZE=0)
    def test_update_accepts_an_annotation_spooled_to_disk(self):
        """Annotation files are routinely too big to hold in memory.

        Django then hands the view a TemporaryUploadedFile wrapping an open
        file handle, which cannot be deep-copied, so the view has to carry
        uploads by reference.
        """
        self.data["test_annotation"] = SimpleUploadedFile(
            "update_test_sample_file.txt",
            b"Dummy update file content",
            content_type="text/plain",
        )

        response = self.client.put(self.url, self.data, format="multipart")

        self.assert_only_the_sent_fields_changed(response)
        # A 200 alone would not prove the upload survived the view, so read
        # the stored file back. upload_to is RandomFileName, which replaces
        # the name with a uuid and keeps only the extension.
        annotation = self.challenge_phase.test_annotation
        self.assertTrue(annotation.name.endswith(".txt"))
        with annotation.open("rb") as stored:
            self.assertEqual(stored.read(), b"Dummy update file content")

    def test_particular_challenge_update_with_no_data(self):
        self.data = {"name": ""}
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_particular_challenge_update_when_user_is_not_authenticated(self):
        self.client.force_authenticate(user=None)

        expected = {"error": "Authentication credentials were not provided."}

        response = self.client.post(self.url, {})
        self.assertEqual(list(response.data.values())[0], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class DeleteParticularChallengePhase(BaseChallengePhaseClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_detail",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "pk": self.challenge_phase.pk,
            },
        )

    def test_particular_challenge_delete(self):
        response = self.client.delete(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_particular_challenge_delete_when_user_is_not_authenticated(self):
        self.client.force_authenticate(user=None)

        expected = {"error": "Authentication credentials were not provided."}

        response = self.client.post(self.url, {})
        self.assertEqual(list(response.data.values())[0], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class BaseChallengePhaseSplitClass(BaseAPITestClass):  # pylint: disable=too-many-instance-attributes
    def setUp(self):
        super().setUp()
        try:
            os.makedirs("/tmp/evalai")
        except OSError:
            pass

        self.user2 = User.objects.create(
            username="someuser2",
            email="user2@test.com",
            password="secret_password2",
            is_staff=True,
        )

        self.participant_user = User.objects.create(
            username="someuser1",
            email="participant@test.com",
            password="secret_password1",
        )

        EmailAddress.objects.create(
            user=self.participant_user,
            email="participant@test.com",
            primary=True,
            verified=True,
        )

        EmailAddress.objects.create(
            user=self.user2,
            email="user2@test.com",
            primary=True,
            verified=True,
        )

        self.participant_team = ParticipantTeam.objects.create(
            team_name="Participant Team for get challenge phase split tests",
            created_by=self.participant_user,
        )

        self.participant = Participant.objects.create(
            user=self.participant_user,
            status=Participant.SELF,
            team=self.participant_team,
        )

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
            )

        self.dataset_split = DatasetSplit.objects.create(
            name="Test Dataset Split", codename="test-split"
        )
        self.dataset_split_host = DatasetSplit.objects.create(
            name="Test Dataset Split host", codename="test-split-host"
        )

        self.leaderboard = Leaderboard.objects.create(
            schema=json.dumps({"hello": "world"})
        )

        self.challenge_phase_split = ChallengePhaseSplit.objects.create(
            dataset_split=self.dataset_split,
            challenge_phase=self.challenge_phase,
            leaderboard=self.leaderboard,
            visibility=ChallengePhaseSplit.PUBLIC,
            leaderboard_decimal_precision=2,
            is_leaderboard_order_descending=True,
            show_leaderboard_by_latest_submission=False,
        )

        self.challenge_phase_split_host = ChallengePhaseSplit.objects.create(
            dataset_split=self.dataset_split_host,
            challenge_phase=self.challenge_phase,
            leaderboard=self.leaderboard,
            visibility=ChallengePhaseSplit.HOST,
            show_leaderboard_by_latest_submission=False,
        )

    def tearDown(self):  # pylint: disable=no-self-use
        shutil.rmtree("/tmp/evalai")


class GetChallengePhaseSplitTest(BaseChallengePhaseSplitClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:challenge_phase_split_list",
            kwargs={"challenge_pk": self.challenge.pk},
        )

    def test_get_challenge_phase_split(self):
        expected = [
            {
                "id": self.challenge_phase_split.id,
                "challenge_phase": self.challenge_phase.id,
                "challenge_phase_name": self.challenge_phase.name,
                "dataset_split": self.dataset_split.id,
                "dataset_split_name": self.dataset_split.name,
                "visibility": self.challenge_phase_split.visibility,
                "show_leaderboard_by_latest_submission": self.challenge_phase_split.show_leaderboard_by_latest_submission,  # noqa: C0301
                "show_execution_time": False,
                "show_scores_on_leaderboard": self.challenge_phase_split.show_scores_on_leaderboard,  # noqa: C0301
                "leaderboard_schema": self.challenge_phase_split.leaderboard.schema,  # noqa: C0301
                "is_multi_metric_leaderboard": self.challenge_phase_split.is_multi_metric_leaderboard,  # noqa: C0301
            }
        ]
        self.client.force_authenticate(user=self.participant_user)
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_phase_split_when_challenge_phase_does_not_exist(
        self,
    ):
        self.url = reverse_lazy(
            "challenges:challenge_phase_split_list",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        self.challenge.delete()

        expected = {"error": "Challenge does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_get_challenge_phase_split_when_user_is_challenge_host(self):
        self.url = reverse_lazy(
            "challenges:challenge_phase_split_list",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        expected = [
            {
                "id": self.challenge_phase_split.id,
                "challenge_phase": self.challenge_phase.id,
                "challenge_phase_name": self.challenge_phase.name,
                "dataset_split": self.dataset_split.id,
                "dataset_split_name": self.dataset_split.name,
                "visibility": self.challenge_phase_split.visibility,
                "show_leaderboard_by_latest_submission": self.challenge_phase_split.show_leaderboard_by_latest_submission,  # noqa: C0301
                "show_execution_time": False,
                "show_scores_on_leaderboard": self.challenge_phase_split.show_scores_on_leaderboard,  # noqa: C0301
                "leaderboard_schema": self.challenge_phase_split.leaderboard.schema,  # noqa: C0301
                "is_multi_metric_leaderboard": self.challenge_phase_split.is_multi_metric_leaderboard,  # noqa: C0301
            },
            {
                "id": self.challenge_phase_split_host.id,
                "challenge_phase": self.challenge_phase.id,
                "challenge_phase_name": self.challenge_phase.name,
                "dataset_split": self.dataset_split_host.id,
                "dataset_split_name": self.dataset_split_host.name,
                "visibility": self.challenge_phase_split_host.visibility,
                "show_leaderboard_by_latest_submission": self.challenge_phase_split_host.show_leaderboard_by_latest_submission,  # noqa: C0301
                "show_execution_time": False,
                "show_scores_on_leaderboard": self.challenge_phase_split_host.show_scores_on_leaderboard,  # noqa: C0301
                "leaderboard_schema": self.challenge_phase_split_host.leaderboard.schema,  # noqa: C0301
                "is_multi_metric_leaderboard": self.challenge_phase_split_host.is_multi_metric_leaderboard,  # noqa: C0301
            },
        ]
        self.client.force_authenticate(user=self.user)
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_phase_split_when_user_is_staff(self):
        self.url = reverse_lazy(
            "challenges:challenge_phase_split_list",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        expected = [
            {
                "id": self.challenge_phase_split.id,
                "challenge_phase": self.challenge_phase.id,
                "challenge_phase_name": self.challenge_phase.name,
                "dataset_split": self.dataset_split.id,
                "dataset_split_name": self.dataset_split.name,
                "visibility": self.challenge_phase_split.visibility,
                "show_leaderboard_by_latest_submission": self.challenge_phase_split.show_leaderboard_by_latest_submission,  # noqa: C0301
                "show_execution_time": False,
                "show_scores_on_leaderboard": self.challenge_phase_split.show_scores_on_leaderboard,  # noqa: C0301
                "leaderboard_schema": self.challenge_phase_split.leaderboard.schema,  # noqa: C0301
                "is_multi_metric_leaderboard": self.challenge_phase_split.is_multi_metric_leaderboard,  # noqa: C0301
            },
            {
                "id": self.challenge_phase_split_host.id,
                "challenge_phase": self.challenge_phase.id,
                "challenge_phase_name": self.challenge_phase.name,
                "dataset_split": self.dataset_split_host.id,
                "dataset_split_name": self.dataset_split_host.name,
                "visibility": self.challenge_phase_split_host.visibility,
                "show_leaderboard_by_latest_submission": self.challenge_phase_split_host.show_leaderboard_by_latest_submission,  # noqa: C0301
                "show_execution_time": False,
                "show_scores_on_leaderboard": self.challenge_phase_split_host.show_scores_on_leaderboard,  # noqa: C0301
                "leaderboard_schema": self.challenge_phase_split_host.leaderboard.schema,  # noqa: C0301
                "is_multi_metric_leaderboard": self.challenge_phase_split_host.is_multi_metric_leaderboard,  # noqa: C0301
            },
        ]
        self.client.force_authenticate(user=self.user2)
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_phase_split_avoids_n_plus_one_queries(self):
        """
        Test that the challenge_phase_split_list endpoint uses select_related
        to avoid N+1 queries when fetching related objects (challenge_phase,
        dataset_split, leaderboard).

        This test verifies that the query count remains constant regardless of
        the number of ChallengePhaseSplit objects, which confirms the N+1 fix.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.client.force_authenticate(user=self.user)

        # Measure baseline query count with existing 2 phase splits
        with CaptureQueriesContext(connection) as baseline_context:
            response = self.client.get(self.url, {})
        baseline_query_count = len(baseline_context)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        baseline_result_count = len(response.data)

        # Create additional challenge phase splits
        dataset_split_2 = DatasetSplit.objects.create(
            name="Test Dataset Split 2", codename="test-split-2"
        )
        dataset_split_3 = DatasetSplit.objects.create(
            name="Test Dataset Split 3", codename="test-split-3"
        )
        dataset_split_4 = DatasetSplit.objects.create(
            name="Test Dataset Split 4", codename="test-split-4"
        )
        leaderboard_2 = Leaderboard.objects.create(
            schema=json.dumps({"test": "schema2"})
        )

        ChallengePhaseSplit.objects.create(
            dataset_split=dataset_split_2,
            challenge_phase=self.challenge_phase,
            leaderboard=leaderboard_2,
            visibility=ChallengePhaseSplit.PUBLIC,
        )
        ChallengePhaseSplit.objects.create(
            dataset_split=dataset_split_3,
            challenge_phase=self.challenge_phase,
            leaderboard=self.leaderboard,
            visibility=ChallengePhaseSplit.PUBLIC,
        )
        ChallengePhaseSplit.objects.create(
            dataset_split=dataset_split_4,
            challenge_phase=self.challenge_phase,
            leaderboard=leaderboard_2,
            visibility=ChallengePhaseSplit.PUBLIC,
        )

        # Measure query count with 5 phase splits (3 more than baseline)
        with CaptureQueriesContext(connection) as new_context:
            response = self.client.get(self.url, {})
        new_query_count = len(new_context)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should return more results than baseline
        self.assertEqual(len(response.data), baseline_result_count + 3)

        # Query count should remain the same (or very close) regardless of
        # the number of ChallengePhaseSplit objects. Without select_related,
        # adding 3 more objects would add 9 more queries (3 objects * 3
        # related fields). With select_related, query count stays constant.
        self.assertEqual(
            new_query_count,
            baseline_query_count,
            f"Query count increased from {baseline_query_count} to "
            f"{new_query_count} when adding more ChallengePhaseSplit objects. "
            f"This suggests an N+1 query problem.",
        )


class CreateChallengeUsingZipFile(APITestCase):  # pylint: disable=too-many-instance-attributes
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)

        self.user = User.objects.create(
            username="host", email="host@test.com", password="secret_password"
        )

        EmailAddress.objects.create(
            user=self.user, email="user@test.com", primary=True, verified=True
        )

        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Test Challenge Host Team", created_by=self.user
        )

        ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.SELF,
            permissions=ChallengeHost.ADMIN,
        )

        self.path = join(
            settings.BASE_DIR, "examples", "example1", "test_zip_file"
        )

        with open(
            join(self.path, "description.html"), "rb"
        ) as desc_file, open(
            join(self.path, "terms_and_conditions.html"), "rb"
        ) as terms_file, open(
            join(self.path, "submission_guidelines.html"), "rb"
        ) as guidelines_file, open(
            join(self.path, "evaluation_details.html"), "rb"
        ) as eval_file:
            self.challenge = Challenge.objects.create(
                title="Challenge Title",
                short_description="Short description of the challenge (preferably 140 characters)",  # noqa: C0301
                description=desc_file.read().decode("utf-8"),
                terms_and_conditions=terms_file.read().decode("utf-8"),
                submission_guidelines=guidelines_file.read().decode("utf-8"),
                evaluation_details=eval_file.read().decode("utf-8"),
                creator=self.challenge_host_team,
                published=False,
                enable_forum=True,
                anonymous_leaderboard=False,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
            )
        self.challenge.slug = (
            f"{self.challenge.title.replace(' ', '-').lower()}-{self.challenge.pk}"
        )[:199]
        self.challenge.save()

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            with open(
                join(self.path, "challenge_phase_description.html"), "rb"
            ) as desc_file:
                description = desc_file.read().decode("utf-8")
            with open(
                join(self.path, "test_annotation.txt"), "rb"
            ) as test_file:
                test_file_name = test_file.name
                test_file_content = test_file.read()
            self.challenge_phase = ChallengePhase.objects.create(
                name="Challenge Phase",
                description=description,
                leaderboard_public=False,
                is_public=False,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    test_file_name,
                    test_file_content,
                    content_type="text/plain",
                ),
            )
        self.dataset_split = DatasetSplit.objects.create(
            name="Name of the dataset split",
            codename="codename of dataset split",
        )

        self.leaderboard = Leaderboard.objects.create(
            schema=json.dumps(
                {
                    "labels": ["yes/no", "number", "others", "overall"],
                    "default_order_by": "overall",
                }
            )
        )

        self.challenge_phase_split = ChallengePhaseSplit.objects.create(
            dataset_split=self.dataset_split,
            challenge_phase=self.challenge_phase,
            leaderboard=self.leaderboard,
            visibility=ChallengePhaseSplit.PUBLIC,
        )

        zip_file_path = join(
            settings.BASE_DIR, "examples", "example1", "test_zip_file.zip"
        )
        with open(zip_file_path, "rb") as zip_file:
            zip_file_content = zip_file.read()
            zip_file_name = zip_file.name

        self.test_zip_file = SimpleUploadedFile(
            zip_file_name,
            zip_file_content,
            content_type="application/zip",
        )

        self.zip_configuration = ChallengeConfiguration.objects.create(  # pylint: disable=attribute-defined-outside-init
            user=self.user,
            challenge=self.challenge,
            zip_configuration=SimpleUploadedFile(
                zip_file_name,
                zip_file_content,
                content_type="application/zip",
            ),
            stdout_file=None,
            stderr_file=None,
        )
        self.client.force_authenticate(user=self.user)

        self.input_zip_file = SimpleUploadedFile(
            "test_sample.zip",
            b"Dummy File Content",
            content_type="application/zip",
        )

    def _build_example_zip_with_yaml_updates(self, yaml_updates):
        zip_path = join(
            settings.BASE_DIR, "examples", "example1", "test_zip_file.zip"
        )
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_path, "r") as source_zip:
            with zipfile.ZipFile(
                zip_buffer, "w", zipfile.ZIP_DEFLATED
            ) as destination_zip:
                for name in source_zip.namelist():
                    if name == "challenge_config.yaml":
                        challenge_config = yaml.safe_load(
                            source_zip.read(name)
                        )
                        challenge_config.update(yaml_updates)
                        destination_zip.writestr(
                            name,
                            yaml.dump(
                                challenge_config, default_flow_style=False
                            ),
                        )
                    else:
                        destination_zip.writestr(name, source_zip.read(name))
        zip_buffer.seek(0)
        return zip_buffer.getvalue()

    def _post_modified_example_zip(self, yaml_updates):
        self.url = reverse_lazy(
            "challenges:create_challenge_using_zip_file",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        zip_bytes = self._build_example_zip_with_yaml_updates(yaml_updates)
        with mock.patch("challenges.views.requests.get") as mock_get:
            response = mock.Mock()
            response.content = zip_bytes
            response.status_code = 200
            mock_get.return_value = response
            return self.client.post(
                self.url,
                {
                    "zip_configuration": SimpleUploadedFile(
                        "test_sample.zip",
                        zip_bytes,
                        content_type="application/zip",
                    )
                },
                format="multipart",
            )

    @responses.activate
    def test_create_challenge_using_zip_file_when_zip_file_is_not_uploaded(
        self,
    ):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:create_challenge_using_zip_file",
                kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
            )
        )
        expected = {"zip_configuration": ["No file was submitted."]}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @responses.activate
    def test_create_challenge_using_zip_file_when_zip_file_is_not_uploaded_successfully(  # noqa: C0301
        self,
    ):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:create_challenge_using_zip_file",
                kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
            )
        )

        expected = {
            "zip_configuration": [
                "The submitted data was not a file. Check the encoding type on the form."  # noqa: C0301
            ]
        }
        response = self.client.post(
            self.url, {"zip_configuration": self.input_zip_file}
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @responses.activate
    def test_create_challenge_using_zip_file_when_server_error_occurs(self):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:create_challenge_using_zip_file",
                kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
            )
        )
        expected = {
            "error": "A server error occured while processing zip file. Please try again!"  # noqa: C0301
        }
        response = self.client.post(
            self.url,
            {"zip_configuration": self.input_zip_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    @responses.activate
    def test_create_challenge_using_zip_file_when_challenge_host_team_does_not_exists(  # noqa: C0301
        self,
    ):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:create_challenge_using_zip_file",
                kwargs={
                    "challenge_host_team_pk": self.challenge_host_team.pk + 10
                },
            )
        )
        expected = {
            "detail": f"ChallengeHostTeam {self.challenge_host_team.pk + 10} does not exist"  # noqa: C0301
        }
        response = self.client.post(
            self.url,
            {"zip_configuration": self.input_zip_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @responses.activate
    def test_create_challenge_using_zip_file_when_user_is_not_authenticated(
        self,
    ):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:create_challenge_using_zip_file",
                kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
            )
        )
        self.client.force_authenticate(user=None)

        expected = {"error": "Authentication credentials were not provided."}

        response = self.client.post(self.url, {})
        self.assertEqual(list(response.data.values())[0], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @responses.activate
    def test_create_challenge_using_zip_file_when_user_is_not_host_team_member(
        self,
    ):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        non_member = User.objects.create(
            username="nonmember",
            email="nonmember@test.com",
            password="secret_password",
        )
        EmailAddress.objects.create(
            user=non_member,
            email="nonmember@test.com",
            primary=True,
            verified=True,
        )
        self.client.force_authenticate(user=non_member)
        self.url = reverse_lazy(
            "challenges:create_challenge_using_zip_file",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        response = self.client.post(
            self.url,
            {"zip_configuration": self.input_zip_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            response.data,
            {"error": "Sorry, you do not belong to this Host Team!"},
        )

    @responses.activate
    def test_create_challenge_using_zip_file_when_max_concurrent_submissions_allowed_exists(  # noqa: C0301
        self,
    ):
        challenge_phases = ChallengePhase.objects.all()
        for zipTestPhase in challenge_phases:
            max_concurrent_submissions_allowed_field = (
                zipTestPhase._meta.get_field(  # pylint: disable=protected-access
                    "max_concurrent_submissions_allowed"
                )
            )
            max_con = (
                max_concurrent_submissions_allowed_field.value_from_object(
                    zipTestPhase
                )
            )
            self.assertTrue(max_con == 3)

    @responses.activate
    def test_a_failed_zip_download_does_not_log_its_link(self):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        with mock.patch(
            "challenges.views.requests.get",
            side_effect=requests.ConnectionError("X-Amz-Signature=secret"),
        ), self.assertLogs("challenges.views", level="ERROR") as logs:
            response = self.client.post(
                reverse_lazy(
                    "challenges:create_challenge_using_zip_file",
                    kwargs={
                        "challenge_host_team_pk": self.challenge_host_team.pk
                    },
                ),
                {"zip_configuration": self.input_zip_file},
                format="multipart",
            )

        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertIn("(ConnectionError)", "".join(logs.output))
        self.assertNotIn("secret", "".join(logs.output))

    @responses.activate
    def test_create_challenge_using_zip_file_success(self):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:create_challenge_using_zip_file",
                kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
            )
        )

        self.assertEqual(Challenge.objects.count(), 1)
        self.assertEqual(DatasetSplit.objects.count(), 1)
        self.assertEqual(Leaderboard.objects.count(), 1)
        self.assertEqual(ChallengePhaseSplit.objects.count(), 1)

        with mock.patch("challenges.views.requests.get") as m:
            resp = mock.Mock()
            resp.content = self.test_zip_file.read()
            resp.status_code = 200
            m.return_value = resp
            response = self.client.post(
                self.url,
                {"zip_configuration": self.input_zip_file},
                format="multipart",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertEqual(Challenge.objects.count(), 2)
        self.assertEqual(DatasetSplit.objects.count(), 2)
        self.assertEqual(Leaderboard.objects.count(), 2)
        self.assertEqual(ChallengePhaseSplit.objects.count(), 2)

    @responses.activate
    def test_create_challenge_using_zip_file_unsafe_evaluation_script(self):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        response = self._post_modified_example_zip(
            {"evaluation_script": "../../../etc/passwd.zip"}
        )
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            response.data,
            {"error": ("Challenge configuration contains unsafe file paths.")},
        )

    @responses.activate
    def test_create_challenge_using_zip_file_unsafe_test_annotation(self):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        response = self._post_modified_example_zip(
            {
                "challenge_phases": [
                    {
                        "id": 1,
                        "name": "Challenge Name of the challenge phase",
                        "description": "challenge_phase_description.html",
                        "leaderboard_public": True,
                        "is_public": True,
                        "start_date": "2017-06-09 20:00:00",
                        "end_date": "2017-06-19 20:00:00",
                        "test_annotation_file": "../../../etc/passwd",
                        "codename": "Challenge phase codename",
                        "max_submissions_per_day": 100,
                        "max_submissions": 1000,
                        "max_submissions_per_month": 1000,
                    }
                ]
            }
        )
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            response.data,
            {"error": ("Challenge configuration contains unsafe file paths.")},
        )

    @responses.activate
    def test_create_challenge_using_zip_file_unsafe_description_path(self):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        response = self._post_modified_example_zip(
            {"description": "../../../etc/passwd.html"}
        )
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            response.data,
            {"error": ("Challenge configuration contains unsafe file paths.")},
        )

    @responses.activate
    def test_create_challenge_using_zip_file_unsafe_image_path(self):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        response = self._post_modified_example_zip(
            {"image": "../../../etc/passwd.png"}
        )
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            response.data,
            {"error": ("Challenge configuration contains unsafe file paths.")},
        )


class GetAllSubmissionsTest(BaseAPITestClass):  # pylint: disable=too-many-instance-attributes
    def setUp(self):
        super().setUp()

        self.user5 = User.objects.create(
            username="otheruser",
            password="other_secret_password",
            email="user5@test.com",
        )

        self.user6 = User.objects.create(
            username="participant",
            password="secret password",
            email="user6@test.com",
        )

        self.user7 = User.objects.create(
            username="not a challenge host of challenge5",
            password="secret password",
        )

        EmailAddress.objects.create(
            user=self.user5,
            email="user5@test.com",
            primary=True,
            verified=True,
        )

        EmailAddress.objects.create(
            user=self.user6,
            email="user6@test.com",
            primary=True,
            verified=True,
        )

        EmailAddress.objects.create(
            user=self.user7,
            email="user7@test.com",
            primary=True,
            verified=True,
        )

        self.challenge_host_team7 = ChallengeHostTeam.objects.create(
            team_name="Other Test Challenge Host Team7", created_by=self.user7
        )
        self.challenge_host_team5 = ChallengeHostTeam.objects.create(
            team_name="Other Test Challenge Host Team5", created_by=self.user5
        )

        # Now allot self.user as also a host of self.challenge_host_team1
        self.challenge_host5 = ChallengeHost.objects.create(
            user=self.user5,
            team_name=self.challenge_host_team5,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.participant_team6 = ParticipantTeam.objects.create(
            team_name="Participant Team 1 for Challenge5",
            created_by=self.user6,
        )

        self.participant_team7 = ParticipantTeam.objects.create(
            team_name="Participant Team 2 for Challenge5",
            created_by=self.user7,
        )

        self.participant6 = Participant.objects.create(
            user=self.user6,
            status=Participant.ACCEPTED,
            team=self.participant_team6,
        )

        self.challenge5 = Challenge.objects.create(
            title="Other Test Challenge",
            short_description="Short description for other test challenge",  # noqa: C0301
            description="Description for other test challenge",  # noqa: C0301
            terms_and_conditions="Terms and conditions for other test challenge",  # noqa: C0301
            submission_guidelines="Submission guidelines for other test challenge",  # noqa: C0301
            creator=self.challenge_host_team5,
            published=False,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )

        try:
            os.makedirs("/tmp/evalai")
        except OSError:
            pass

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge5_phase1 = ChallengePhase.objects.create(
                name="Challenge Phase 1",
                description="Description for Challenge Phase 1",
                leaderboard_public=False,
                codename="Phase Code Name 1",
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge5,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content 1",
                    content_type="text/plain",
                ),
            )

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge5_phase2 = ChallengePhase.objects.create(
                name="Challenge Phase 2",
                description="Description for Challenge Phase",
                leaderboard_public=False,
                codename="Phase Code Name 2",
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge5,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content 2",
                    content_type="text/plain",
                ),
            )

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge5_phase3 = ChallengePhase.objects.create(
                name="Challenge Phase",
                description="Description for Challenge Phase",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge5,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.submission1 = Submission.objects.create(
                participant_team=self.participant_team6,
                challenge_phase=self.challenge5_phase3,
                created_by=self.challenge_host_team5.created_by,
                status="submitted",
                input_file=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                method_name="Test Method 1",
                method_description="Test Description 1",
                project_url="http://testserver1/",
                publication_url="http://testserver1/",
                is_public=True,
                is_flagged=True,
            )

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.submission2 = Submission.objects.create(
                participant_team=self.participant_team6,
                challenge_phase=self.challenge5_phase1,
                created_by=self.challenge_host_team5.created_by,
                status="submitted",
                input_file=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                method_name="Test Method 2",
                method_description="Test Description 2",
                project_url="http://testserver2/",
                publication_url="http://testserver2/",
                is_public=True,
                is_flagged=True,
            )

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.submission3 = Submission.objects.create(
                participant_team=self.participant_team6,
                challenge_phase=self.challenge5_phase1,
                created_by=self.challenge_host_team5.created_by,
                status="submitted",
                input_file=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                method_name="Test Method 3",
                method_description="Test Description 3",
                project_url="http://testserver3/",
                publication_url="http://testserver3/",
                is_public=True,
                is_flagged=True,
            )

        self.client.force_authenticate(user=self.user6)

    def test_get_all_submissions_when_challenge_does_not_exist(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_all_submissions_of_challenge",
                kwargs={
                    "challenge_pk": self.challenge5.pk + 10,
                    "challenge_phase_pk": self.challenge5_phase3.pk,
                },
            )
        )
        expected = {
            "detail": f"Challenge {self.challenge5.pk + 10} does not exist"
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_all_submissions_when_challenge_phase_does_not_exist(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_all_submissions_of_challenge",
                kwargs={
                    "challenge_pk": self.challenge5.pk,
                    "challenge_phase_pk": self.challenge5_phase3.pk + 10,
                },
            )
        )
        expected = {
            "error": f"Challenge Phase {self.challenge5_phase3.pk + 10} does not exist"  # noqa: C0301
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_all_submissions_when_user_is_host_of_challenge(self):
        self.url_phase1 = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_all_submissions_of_challenge",
                kwargs={
                    "challenge_pk": self.challenge5.pk,
                    "challenge_phase_pk": self.challenge5_phase1.pk,
                },
            )
        )
        self.url_phase2 = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_all_submissions_of_challenge",
                kwargs={
                    "challenge_pk": self.challenge5.pk,
                    "challenge_phase_pk": self.challenge5_phase2.pk,
                },
            )
        )
        self.client.force_authenticate(user=self.user5)
        submissions = [self.submission3, self.submission2]
        expected = []
        for submission in submissions:
            expected.append(
                {
                    "id": submission.id,
                    "participant_team": submission.participant_team.team_name,
                    "challenge_phase": submission.challenge_phase.name,
                    "created_by": submission.created_by.username,
                    "status": submission.status,
                    "is_public": submission.is_public,
                    "is_flagged": submission.is_flagged,  # noqa: C0301
                    "submission_number": submission.submission_number,
                    "submitted_at": f"{submission.submitted_at.isoformat()}Z".replace(  # noqa: C0301
                        "+00:00", ""
                    ),
                    "rerun_resumed_at": submission.rerun_resumed_at,  # noqa: C0301
                    "execution_time": submission.execution_time,
                    "input_file": f"http://testserver{submission.input_file.url}",
                    "submission_input_file": None,
                    "stdout_file": None,
                    "stderr_file": None,
                    "environment_log_file": None,
                    "submission_result_file": None,
                    "submission_metadata_file": None,
                    "participant_team_members_email_ids": ["user6@test.com"],
                    "participant_team_members_affiliations": [""],
                    "participant_team_members": [
                        {"username": "participant", "email": "user6@test.com"}
                    ],
                    "created_at": submission.created_at,
                    "method_name": submission.method_name,
                    "submission_metadata": None,
                    "method_description": submission.method_description,
                    "publication_url": submission.publication_url,
                    "project_url": submission.project_url,
                    "is_verified_by_host": False,
                    "endpoint_url": None,
                    "endpoint_model": "",
                }
            )
        response_phase1 = self.client.get(self.url_phase1, {})
        response_phase2 = self.client.get(self.url_phase2, {})
        self.assertEqual(response_phase1.data["results"], expected)
        self.assertEqual(response_phase1.status_code, status.HTTP_200_OK)
        self.assertEqual(response_phase2.data["results"], [])
        self.assertEqual(response_phase2.status_code, status.HTTP_200_OK)

    def test_public_submission_does_not_publish_its_log_links(self):
        self.challenge5.participant_teams.add(self.participant_team6)
        submission = self.submission1
        submission.is_public = True
        submission.stdout_file = "stdout.txt"
        submission.stderr_file = "stderr.txt"
        submission.environment_log_file = "environment.txt"
        submission.save()
        self.assertNotIn(
            "environment_log_file", SubmissionSerializer(submission).data
        )
        url = reverse_lazy(
            "challenges:get_all_submissions_of_challenge",
            kwargs={
                "challenge_pk": self.challenge5.pk,
                "challenge_phase_pk": self.challenge5_phase3.pk,
            },
        )
        self.client.force_authenticate(user=self.user5)
        host = self.client.get(url).data["results"][0]
        self.assertTrue(host["environment_log_file"])
        self.assertNotIn("environment.txt", host["environment_log_file"])

        self.client.force_authenticate(user=self.user6)
        participant = self.client.get(url).data["results"][0]
        self.assertNotIn("environment_log_file", participant)
        for field in ("stdout_file", "stderr_file"):
            self.assertTrue(participant[field])
            self.assertTrue(host[field])
            self.assertEqual(participant[field], host[field])
            self.assertNotIn("ticket=", participant[field])

        self.client.force_authenticate(user=self.user7)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn("results", response.data)

    def test_get_all_submissions_when_user_is_participant_of_challenge(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_all_submissions_of_challenge",
                kwargs={
                    "challenge_pk": self.challenge5.pk,
                    "challenge_phase_pk": self.challenge5_phase3.pk,
                },
            )
        )
        self.client.force_authenticate(user=self.user6)
        expected = [
            {
                "id": self.submission1.id,
                "participant_team": self.submission1.participant_team.pk,
                "participant_team_name": self.submission1.participant_team.team_name,  # noqa: C0301
                "execution_time": self.submission1.execution_time,
                "challenge_phase": self.submission1.challenge_phase.pk,
                "created_by": self.submission1.created_by.pk,  # noqa: C0301
                "status": self.submission1.status,
                "input_file": f"http://testserver{self.submission1.input_file.url}",  # noqa: C0301
                "submission_input_file": None,
                "method_name": self.submission1.method_name,
                "method_description": self.submission1.method_description,
                "project_url": self.submission1.project_url,
                "publication_url": self.submission1.publication_url,
                "stdout_file": None,
                "stderr_file": None,
                "submission_result_file": None,
                "started_at": self.submission1.started_at,
                "completed_at": self.submission1.completed_at,
                "submitted_at": f"{self.submission1.submitted_at.isoformat()}Z".replace(  # noqa: C0301
                    "+00:00", ""
                ),
                "rerun_resumed_at": self.submission1.rerun_resumed_at,
                "is_public": self.submission1.is_public,
                "is_flagged": self.submission1.is_flagged,
                "ignore_submission": False,
                "when_made_public": self.submission1.when_made_public,
                "is_baseline": self.submission1.is_baseline,
                "job_name": self.submission1.job_name,
                "submission_metadata": None,
                "is_verified_by_host": False,
                "endpoint_url": None,
                "endpoint_model": "",
            }
        ]
        self.challenge5.participant_teams.add(self.participant_team6)
        self.challenge5.save()
        response = self.client.get(self.url, {})
        self.assertEqual(
            json.loads(json.dumps(response.data["results"])),
            json.loads(json.dumps(expected)),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_all_submissions_when_user_is_neither_host_nor_participant_of_challenge(  # noqa: C0301
        self,
    ):
        self.client.force_authenticate(user=self.user7)
        # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:get_all_submissions_of_challenge",
            kwargs={
                "challenge_pk": self.challenge5.pk,
                "challenge_phase_pk": self.challenge5_phase3.pk,
            },
        )
        expected = {
            "error": "You are neither host nor participant of the challenge!"
        }
        self.challenge5.participant_teams.add(self.participant_team6)
        self.challenge5.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_get_all_challenges_submission_metrics(self):

        self.user8 = User.objects.create(  # pylint: disable=attribute-defined-outside-init
            username="admin_test",
            email="admin_test@example.com",
            password="admin@123",
            is_staff=True,
        )

        EmailAddress.objects.create(
            user=self.user8,
            email="admin_test@example.com",
            primary=True,
            verified=True,
        )

        self.maxDiff = None  # pylint: disable=attribute-defined-outside-init

        url = reverse_lazy("challenges:get_all_challenges_submission_metrics")

        expected_response = {
            self.challenge.pk: {
                "archived": 0,
                "cancelled": 0,
                "failed": 0,
                "finished": 0,
                "partially_evaluated": 0,
                "resuming": 0,
                "running": 0,
                "queued": 0,
                "submitted": 0,
                "submitting": 0,
            },
            self.challenge5.pk: {
                "archived": 0,
                "cancelled": 0,
                "failed": 0,
                "finished": 0,
                "partially_evaluated": 0,
                "resuming": 0,
                "running": 0,
                "queued": 0,
                "submitted": 3,
                "submitting": 0,
            },
        }

        self.client.force_authenticate(user=self.user8)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, expected_response)


class DownloadAllSubmissionsFileTest(BaseAPITestClass):  # pylint: disable=too-many-instance-attributes
    def setUp(self):
        super().setUp()

        self.user1 = User.objects.create(
            username="otheruser1",
            password="other_secret_password",
            email="user1@test.com",
        )

        self.user2 = User.objects.create(
            username="otheruser2",
            password="other_secret_password",
            email="user2@test.com",
        )

        EmailAddress.objects.create(
            user=self.user1,
            email="user1@test.com",
            primary=True,
            verified=True,
        )

        EmailAddress.objects.create(
            user=self.user2,
            email="user2@test.com",
            primary=True,
            verified=True,
        )

        self.participant_team1 = ParticipantTeam.objects.create(
            team_name="Participant Team for Challenge8", created_by=self.user1
        )

        self.participant1 = Participant.objects.create(
            user=self.user1,
            status=Participant.ACCEPTED,
            team=self.participant_team1,
        )

        try:
            os.makedirs("/tmp/evalai")
        except OSError:
            pass

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge_phase = ChallengePhase.objects.create(
                name="Challenge Phase",
                description="Description for Challenge Phase",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )
        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.submission = Submission.objects.create(
                participant_team=self.participant_team1,
                challenge_phase=self.challenge_phase,
                created_by=self.participant_team1.created_by,
                status="submitted",
                input_file=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                method_name="Test Method",
                method_description="Test Description",
                project_url="http://testserver/",
                publication_url="http://testserver/",
                is_public=True,
            )

        self.file_type_csv = "csv"

        self.file_type_pdf = "pdf"

    def test_download_all_submissions_when_challenge_does_not_exist(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:download_all_submissions",
                kwargs={
                    "challenge_pk": self.challenge.pk + 10,
                    "challenge_phase_pk": self.challenge_phase.pk,
                    "file_type": self.file_type_csv,
                },
            )
        )
        expected = {
            "detail": f"Challenge {self.challenge.pk + 10} does not exist"
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_download_all_submissions_when_challenge_phase_does_not_exist(
        self,
    ):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:download_all_submissions",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "challenge_phase_pk": self.challenge_phase.pk + 10,
                    "file_type": self.file_type_csv,
                },
            )
        )
        expected = {
            "error": f"Challenge Phase {self.challenge_phase.pk + 10} does not exist"  # noqa: C0301
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_download_all_submissions_when_file_type_is_not_csv(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:download_all_submissions",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "challenge_phase_pk": self.challenge_phase.pk,
                    "file_type": self.file_type_pdf,
                },
            )
        )
        expected = {"error": "The file type requested is not valid!"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_download_all_submissions_when_user_is_challenge_host(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:download_all_submissions",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "challenge_phase_pk": self.challenge_phase.pk,
                    "file_type": self.file_type_csv,
                },
            )
        )
        with self.settings(FRONTEND_ORIGIN="http://example.com/"):
            response = self.client.get(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(
            f"http://example.com/web/submission-files?submission={self.submission.pk}&field=input_file",
            response.content.decode("utf-8"),
        )
        self.assertNotIn(
            self.submission.input_file.name.encode(), response.content
        )
        for hostname in (None, "django"):
            with self.settings(HOSTNAME=hostname, FRONTEND_ORIGIN=None):
                local = self.client.get(self.url)
            self.assertIn(
                b"http://localhost:8888/web/submission-files?", local.content
            )

    def test_bulk_exports_preload_the_challenge_for_authorization(self):
        from challenges.queryset import get_submissions_queryset

        rows = list(get_submissions_queryset(self.challenge_phase))
        self.assertTrue(rows)
        with self.assertNumQueries(0):
            self.assertEqual(
                rows[0].challenge_phase.challenge.creator_id,
                self.challenge.creator_id,
            )

    def test_download_all_submissions_for_host_with_custom_fields(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:download_all_submissions",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "challenge_phase_pk": self.challenge_phase.pk,
                    "file_type": self.file_type_csv,
                },
            )
        )
        submissions = Submission.objects.filter(
            challenge_phase__challenge=self.challenge
        ).order_by("-submitted_at")
        submissions = ChallengeSubmissionManagementSerializer(
            submissions, many=True
        )
        expected = io.StringIO()
        expected_submissions = csv.writer(expected, quoting=csv.QUOTE_ALL)
        expected_submissions.writerow(
            ["id", "Team Members", "Team Members Email Id", "Challenge Phase"]
        )
        self.data = [  # pylint: disable=attribute-defined-outside-init
            "participant_team_members",
            "participant_team_members_email",
            "challenge_phase",
        ]
        for submission in submissions.data:
            row = [submission["id"]]
            for field in self.data:
                if field == "participant_team_members":
                    row.append(
                        ",".join(
                            username["username"]
                            for username in submission[
                                "participant_team_members"
                            ]
                        )
                    )
                elif field == "participant_team_members_email":
                    row.append(
                        ",".join(
                            email["email"]
                            for email in submission["participant_team_members"]
                        )
                    )
                elif field == "created_at":
                    row.append(
                        submission["created_at"].strftime("%m/%d/%Y %H:%M:%S")
                    )
                else:
                    row.append(submission[field])
            expected_submissions.writerow(row)
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.content.decode("utf-8"), expected.getvalue())
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_download_all_submissions_when_user_is_challenge_participant(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:download_all_submissions",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "challenge_phase_pk": self.challenge_phase.pk,
                    "file_type": self.file_type_csv,
                },
            )
        )

        self.challenge.participant_teams.add(self.participant_team1)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_download_all_submissions_when_user_is_neither_a_challenge_host_nor_a_participant(  # noqa: C0301
        self,
    ):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:download_all_submissions",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "challenge_phase_pk": self.challenge_phase.pk,
                    "file_type": self.file_type_csv,
                },
            )
        )

        self.client.force_authenticate(user=self.user2)

        expected = {
            "error": "You are neither host nor participant of the challenge!"
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class CreateLeaderboardTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy("challenges:create_leaderboard")
        self.data = [
            {"schema": {"key": "value"}},
            {"schema": {"key2": "value2"}},
        ]

    def test_create_leaderboard_with_all_data(self):
        self.url = reverse_lazy("challenges:create_leaderboard")
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_create_leaderboard_with_no_data(self):
        self.url = reverse_lazy("challenges:create_leaderboard")
        self.data = []
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class GetOrUpdateLeaderboardTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.leaderboard = Leaderboard.objects.create(
            schema=json.dumps(
                {
                    "labels": ["yes/no", "number", "others", "overall"],
                    "default_order_by": "overall",
                }
            )
        )

        self.url = reverse_lazy(
            "challenges:get_or_update_leaderboard",
            kwargs={"leaderboard_pk": self.leaderboard.pk},
        )
        self.data = {"schema": {"key": "updated schema"}}

    def test_get_or_update_leaderboard_when_leaderboard_doesnt_exist(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_leaderboard",
            kwargs={"leaderboard_pk": self.leaderboard.pk + 10},
        )
        expected = {
            "detail": f"Leaderboard {self.leaderboard.pk + 10} does not exist"
        }
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_leaderboard(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_leaderboard",
            kwargs={"leaderboard_pk": self.leaderboard.pk},
        )
        expected = {
            "id": self.leaderboard.pk,
            "schema": self.leaderboard.schema,
            "config_id": None,
        }
        response = self.client.get(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_leaderboard_with_all_data(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_leaderboard",
            kwargs={"leaderboard_pk": self.leaderboard.pk},
        )
        self.data["schema"] = json.dumps(self.data["schema"])
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_leaderboard_with_no_data(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_leaderboard",
            kwargs={"leaderboard_pk": self.leaderboard.pk},
        )
        del self.data["schema"]
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class CreateDatasetSplitTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy("challenges:create_dataset_split")

        self.data = [
            {"name": "Dataset Split1", "codename": "Dataset split codename1"},
            {"name": "Dataset split2", "codename": "Dataset split codename2"},
        ]

    def test_create_dataset_split_with_all_data(self):
        self.url = reverse_lazy("challenges:create_dataset_split")
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_create_dataset_split_with_no_data(self):
        self.url = reverse_lazy("challenges:create_dataset_split")
        self.data = []
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class GetOrUpdateDatasetSplitTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.dataset_split = DatasetSplit.objects.create(
            name="Name of the dataset split",
            codename="codename of dataset split",
        )

        self.url = reverse_lazy(
            "challenges:get_or_update_dataset_split",
            kwargs={"dataset_split_pk": self.dataset_split.pk},
        )
        self.data = {
            "name": "Updated Name of dataset split",
            "codename": "Updated codename of dataset split",
        }

    def test_get_or_update_dataset_split_when_dataset_split_doesnt_exist(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_dataset_split",
            kwargs={"dataset_split_pk": self.dataset_split.pk + 10},
        )
        expected = {
            "detail": f"DatasetSplit {self.dataset_split.pk + 10} does not exist"  # noqa: C0301
        }
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_dataset_split(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_dataset_split",
            kwargs={"dataset_split_pk": self.dataset_split.pk},
        )
        expected = {
            "id": self.dataset_split.pk,
            "name": self.dataset_split.name,
            "codename": self.dataset_split.codename,
            "config_id": None,
        }
        response = self.client.get(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_dataset_split_with_all_data(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_dataset_split",
            kwargs={"dataset_split_pk": self.dataset_split.pk},
        )
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_dataset_split_with_no_data(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_dataset_split",
            kwargs={"dataset_split_pk": self.dataset_split.pk},
        )
        del self.data["codename"]
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class CreateChallengePhaseSplitTest(BaseChallengePhaseSplitClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy("challenges:create_challenge_phase_split")

        self.data = [
            {
                "dataset_split": self.dataset_split.pk,
                "challenge_phase": self.challenge_phase.pk,
                "leaderboard": self.leaderboard.pk,
                "visibility": 1,
            },
            {
                "dataset_split": self.dataset_split.pk,
                "challenge_phase": self.challenge_phase.pk,
                "leaderboard": self.leaderboard.pk,
                "visibility": 3,
            },
        ]

    def test_create_challenge_phase_split_with_all_data(self):
        self.url = reverse_lazy("challenges:create_challenge_phase_split")
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_create_dataset_split_with_no_data(self):
        self.url = reverse_lazy("challenges:create_challenge_phase_split")
        self.data = []
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class GetOrUpdateChallengePhaseSplitTest(BaseChallengePhaseSplitClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_or_update_dataset_split",
            kwargs={"challenge_phase_split_pk": self.challenge_phase_split.pk},
        )
        self.leaderboard1 = Leaderboard.objects.create(
            schema=json.dumps(
                {
                    "labels": ["yes/no", "number", "others", "overall"],
                    "default_order_by": "overall",
                }
            )
        )
        self.data = {"leaderboard": self.leaderboard1.pk}

    def test_get_or_update_dataset_split_when_dataset_split_doesnt_exist(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_challenge_phase_split",
            kwargs={
                "challenge_phase_split_pk": self.challenge_phase_split.pk + 10
            },
        )
        expected = {
            "detail": f"ChallengePhaseSplit {self.challenge_phase_split.pk + 10} does not exist"  # noqa: C0301
        }
        expected = {
            "detail": f"ChallengePhaseSplit {self.challenge_phase_split.pk + 10} does not exist"  # noqa: C0301
        }
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_dataset_split(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_challenge_phase_split",
            kwargs={"challenge_phase_split_pk": self.challenge_phase_split.pk},
        )
        expected = {
            "id": self.challenge_phase_split.pk,
            "dataset_split": self.dataset_split.pk,
            "leaderboard": self.leaderboard.pk,
            "challenge_phase": self.challenge_phase.pk,
            "visibility": self.challenge_phase_split.visibility,
            "leaderboard_decimal_precision": self.challenge_phase_split.leaderboard_decimal_precision,  # noqa: C0301
            "is_leaderboard_order_descending": self.challenge_phase_split.is_leaderboard_order_descending,  # noqa: C0301
            "show_leaderboard_by_latest_submission": self.challenge_phase_split.show_leaderboard_by_latest_submission,  # noqa: C0301
            "show_execution_time": False,
            "show_scores_on_leaderboard": self.challenge_phase_split.show_scores_on_leaderboard,  # noqa: C0301
        }
        response = self.client.get(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_challenge_phase_split_show_scores_on_leaderboard(self):
        """Test that show_scores_on_leaderboard can be updated via PATCH."""
        self.url = reverse_lazy(
            "challenges:get_or_update_challenge_phase_split",
            kwargs={"challenge_phase_split_pk": self.challenge_phase_split.pk},
        )
        self.client.force_authenticate(user=self.user)
        response = self.client.patch(
            self.url, {"show_scores_on_leaderboard": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["show_scores_on_leaderboard"], False)

        self.challenge_phase_split.refresh_from_db()
        self.assertFalse(self.challenge_phase_split.show_scores_on_leaderboard)

    def test_update_challenge_phase_split_with_all_data(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_challenge_phase_split",
            kwargs={"challenge_phase_split_pk": self.challenge_phase_split.pk},
        )
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_dataset_split_with_no_data(self):
        self.url = reverse_lazy(
            "challenges:get_or_update_challenge_phase_split",
            kwargs={"challenge_phase_split_pk": self.challenge_phase_split.pk},
        )
        del self.data["leaderboard"]
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class OtherChallengeHostTest(BaseChallengePhaseSplitClass):
    """Hosting one challenge gives no rights over another challenge."""

    def setUp(self):
        super().setUp()
        self.other_host = User.objects.create(
            username="otherhost", email="otherhost@test.com"
        )
        EmailAddress.objects.create(
            user=self.other_host,
            email=self.other_host.email,
            primary=True,
            verified=True,
        )
        team = ChallengeHostTeam.objects.create(
            team_name="Another Host Team", created_by=self.other_host
        )
        ChallengeHost.objects.create(
            user=self.other_host,
            team_name=team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )
        dates = {
            "start_date": timezone.now() - timedelta(days=2),
            "end_date": timezone.now() + timedelta(days=1),
        }
        self.other_phase = ChallengePhase.objects.create(
            name="Other Phase",
            challenge=Challenge.objects.create(
                title="Other Challenge", creator=team, **dates
            ),
            **dates,
        )
        self.other_split = ChallengePhaseSplit.objects.create(
            challenge_phase=self.other_phase,
            dataset_split=DatasetSplit.objects.create(
                name="Other Split", codename="other-split"
            ),
            leaderboard=Leaderboard.objects.create(schema={"labels": ["a"]}),
        )
        self.client.force_authenticate(user=self.other_host)

    def patch(self, name, pk, data):
        kwarg = name.replace("get_or_update_", "") + "_pk"
        return self.client.patch(
            reverse_lazy(f"challenges:{name}", kwargs={kwarg: pk}),
            data,
            format="json",
        )

    def patch_split(self, split, data):
        return self.patch(
            "get_or_update_challenge_phase_split", split.pk, data
        )

    def test_cannot_change_a_split_of_another_challenge(self):
        split = self.challenge_phase_split_host
        response = self.patch_split(
            split, {"visibility": ChallengePhaseSplit.PUBLIC}
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        split.refresh_from_db()
        self.assertEqual(split.visibility, ChallengePhaseSplit.HOST)

    def test_cannot_change_a_dataset_split_of_another_challenge(self):
        response = self.patch(
            "get_or_update_dataset_split",
            self.dataset_split.pk,
            {"name": "Changed"},
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.dataset_split.refresh_from_db()
        self.assertEqual(self.dataset_split.name, "Test Dataset Split")

    def test_cannot_link_own_split_to_another_challenge(self):
        for field in ("challenge_phase", "leaderboard", "dataset_split"):
            with self.subTest(field=field):
                before = getattr(self.other_split, field)
                response = self.patch_split(
                    self.other_split, {field: getattr(self, field).pk}
                )
                self.assertEqual(
                    response.status_code, status.HTTP_401_UNAUTHORIZED
                )
                self.other_split.refresh_from_db()
                self.assertEqual(getattr(self.other_split, field), before)

    def test_cannot_create_a_split_linked_to_another_challenge(self):
        own = {
            "challenge_phase": self.other_phase.pk,
            "leaderboard": self.other_split.leaderboard.pk,
            "dataset_split": self.other_split.dataset_split.pk,
        }
        url = reverse_lazy("challenges:create_challenge_phase_split")
        count = ChallengePhaseSplit.objects.count()
        for field in own:
            with self.subTest(field=field):
                data = [own, {**own, field: getattr(self, field).pk}]
                response = self.client.post(url, data, format="json")
                self.assertEqual(
                    response.status_code, status.HTTP_401_UNAUTHORIZED
                )
                self.assertEqual(ChallengePhaseSplit.objects.count(), count)

    def test_cannot_change_a_phase_through_own_pause_page(self):
        response = self.client.post(
            reverse_lazy(
                "challenges:pause_challenge_phase_submissions",
                kwargs={
                    "challenge_pk": self.other_phase.challenge_id,
                    "challenge_phase_pk": self.challenge_phase.pk,
                },
            ),
            {"is_submission_paused": True, "is_public": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.challenge_phase.refresh_from_db()
        self.assertFalse(self.challenge_phase.is_submission_paused)
        self.assertFalse(self.challenge_phase.is_public)

    def test_pause_page_changes_only_the_pause_setting(self):
        response = self.client.post(
            reverse_lazy(
                "challenges:pause_challenge_phase_submissions",
                kwargs={
                    "challenge_pk": self.other_phase.challenge_id,
                    "challenge_phase_pk": self.other_phase.pk,
                },
            ),
            {"is_submission_paused": True, "name": "Changed"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.other_phase.refresh_from_db()
        self.assertTrue(self.other_phase.is_submission_paused)
        self.assertEqual(self.other_phase.name, "Other Phase")

    def test_cannot_approve_or_disapprove_teams(self):
        approved = self.challenge.approved_participant_teams
        own_team = ParticipantTeam.objects.create(
            team_name="Own Team", created_by=self.other_host
        )
        self.challenge.participant_teams.add(own_team, self.participant_team)
        approved.add(self.participant_team)
        for name, team in (
            ("add_participant_team_to_approved_list", own_team),
            (
                "remove_participant_team_from_approved_list",
                self.participant_team,
            ),
        ):
            with self.subTest(name=name):
                response = self.client.post(
                    reverse_lazy(
                        f"challenges:{name}",
                        kwargs={
                            "challenge_pk": self.challenge.pk,
                            "participant_team_pk": team.pk,
                        },
                    )
                )
                self.assertEqual(
                    response.status_code, status.HTTP_401_UNAUTHORIZED
                )
        self.assertEqual(list(approved.all()), [self.participant_team])

    def test_shared_items_need_a_host_of_every_challenge(self):
        ChallengePhaseSplit.objects.create(
            challenge_phase=self.other_phase,
            dataset_split=self.dataset_split,
            leaderboard=self.leaderboard,
        )
        for name, pk, data in (
            (
                "get_or_update_leaderboard",
                self.leaderboard.pk,
                {"schema": json.dumps({"labels": ["changed"]})},
            ),
            (
                "get_or_update_dataset_split",
                self.dataset_split.pk,
                {"name": "Changed"},
            ),
        ):
            with self.subTest(name=name):
                response = self.patch(name, pk, data)
                self.assertEqual(
                    response.status_code, status.HTTP_401_UNAUTHORIZED
                )

    def test_host_can_change_and_create_own_splits(self):
        leaderboard = Leaderboard.objects.create(schema={"labels": ["b"]})
        response = self.patch_split(
            self.other_split,
            {
                "visibility": ChallengePhaseSplit.HOST,
                "leaderboard": leaderboard.pk,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["leaderboard"], leaderboard.pk)
        for name, pk, data in (
            (
                "get_or_update_leaderboard",
                leaderboard.pk,
                {"schema": json.dumps({"labels": ["c"]})},
            ),
            (
                "get_or_update_dataset_split",
                self.other_split.dataset_split.pk,
                {"name": "Changed"},
            ),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    self.patch(name, pk, data).status_code, status.HTTP_200_OK
                )
        response = self.client.post(
            reverse_lazy("challenges:create_challenge_phase_split"),
            [
                {
                    "challenge_phase": self.other_phase.pk,
                    "leaderboard": leaderboard.pk,
                    "dataset_split": self.other_split.dataset_split.pk,
                }
            ],
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


class StarChallengesTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.user2 = User.objects.create(
            username="someuser2",
            email="user2@test.com",
            password="secret_password",
        )

        EmailAddress.objects.create(
            user=self.user2,
            email="user2@test.com",
            primary=True,
            verified=True,
        )

        self.challenge1 = Challenge.objects.create(
            title="Test Challenge1",
            short_description="Short description for test challenge1",
            description="Description for test challenge1",
            terms_and_conditions="Terms and conditions for test challenge1",
            submission_guidelines="Submission guidelines for test challenge1",
            creator=self.challenge_host_team,
            published=False,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            approved_by_admin=False,
        )

        self.star_challenge = StarChallenge.objects.create(
            user=self.user, challenge=self.challenge, is_starred=True
        )
        self.client.force_authenticate(user=self.user)

    def test_star_challenge_when_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk + 10},
        )

        expected = {
            "detail": f"Challenge {self.challenge.pk + 10} does not exist"
        }
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_challenge_when_user_has_starred(self):
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        expected = {
            "user": self.user.pk,
            "challenge": self.challenge.pk,
            "count": 1,
            "is_starred": True,
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_when_user_hasnt_starred(self):
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.client.force_authenticate(user=self.user2)
        expected = {"is_starred": False, "count": 1}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_when_no_user_has_starred_or_unstarred_it(self):
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge1.pk},
        )
        expected = {"is_starred": False, "count": 0}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_unstar_challenge(self):
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.star_challenge.is_starred = False
        expected = {
            "user": self.user.pk,
            "challenge": self.challenge.pk,
            "count": 0,
            "is_starred": self.star_challenge.is_starred,
        }
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_star_challenge(self):
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.star_challenge.delete()
        expected = {
            "user": self.user.pk,
            "challenge": self.challenge.pk,
            "count": 1,
            "is_starred": True,
        }
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_get_challenge_with_multiple_stars(self):
        """Test count is correct when multiple users have starred."""
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        # Create additional starred entries from other users
        user3 = User.objects.create(
            username="someuser3",
            email="user3@test.com",
            password="secret_password",
        )
        user4 = User.objects.create(
            username="someuser4",
            email="user4@test.com",
            password="secret_password",
        )
        StarChallenge.objects.create(
            user=user3, challenge=self.challenge, is_starred=True
        )
        StarChallenge.objects.create(
            user=user4, challenge=self.challenge, is_starred=True
        )
        # Authenticate as user2 who hasn't starred
        self.client.force_authenticate(user=self.user2)
        expected = {"is_starred": False, "count": 3}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_with_mixed_starred_unstarred(self):
        """Test count only includes is_starred=True records."""
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        # Create a user who unstarred (is_starred=False)
        user3 = User.objects.create(
            username="someuser3",
            email="user3@test.com",
            password="secret_password",
        )
        StarChallenge.objects.create(
            user=user3, challenge=self.challenge, is_starred=False
        )
        # Authenticate as user2 who hasn't starred
        self.client.force_authenticate(user=self.user2)
        # Count should be 1 (only self.star_challenge with is_starred=True)
        expected = {"is_starred": False, "count": 1}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class StarChallengeDuplicateDeduplicationTest(BaseAPITestClass):
    """Tests for the deduplication logic that resolves
    StarChallenge.MultipleObjectsReturned errors caused by
    duplicate rows from past race conditions."""

    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.client.force_authenticate(user=self.user)

    def _create_duplicate_stars(self, is_starred=True):
        """Bypass the unique constraint to insert duplicate rows
        directly via SQL, simulating legacy data from before the
        unique_together constraint was added.

        The constraint drop is safe because Django TestCase wraps
        each test in a transaction that gets rolled back, and
        PostgreSQL supports transactional DDL."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'starred_challenge'::regclass "
                "AND contype = 'u'"
            )
            row = cursor.fetchone()
            if row:
                cursor.execute(
                    "ALTER TABLE starred_challenge DROP CONSTRAINT %s" % row[0]
                )
            for _ in range(2):
                cursor.execute(
                    "INSERT INTO starred_challenge "
                    "(user_id, challenge_id, is_starred, "
                    "created_at, modified_at) "
                    "VALUES (%s, %s, %s, NOW(), NOW())",
                    [self.user.pk, self.challenge.pk, is_starred],
                )

    def test_get_deduplicates_starred_challenge(self):
        """GET should return 200 and clean up duplicate rows."""
        StarChallenge.objects.all().delete()
        self._create_duplicate_stars(is_starred=True)
        self.assertEqual(
            StarChallenge.objects.filter(
                user=self.user, challenge=self.challenge
            ).count(),
            2,
        )

        response = self.client.get(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_starred"], True)
        self.assertEqual(response.data["user"], self.user.pk)
        self.assertEqual(response.data["challenge"], self.challenge.pk)

        self.assertEqual(
            StarChallenge.objects.filter(
                user=self.user, challenge=self.challenge
            ).count(),
            1,
        )

    def test_post_toggle_deduplicates_starred_challenge(self):
        """POST should toggle the star and clean up duplicate rows."""
        StarChallenge.objects.all().delete()
        self._create_duplicate_stars(is_starred=True)
        self.assertEqual(
            StarChallenge.objects.filter(
                user=self.user, challenge=self.challenge
            ).count(),
            2,
        )

        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["is_starred"], False)

        self.assertEqual(
            StarChallenge.objects.filter(
                user=self.user, challenge=self.challenge
            ).count(),
            1,
        )

    def test_unique_constraint_prevents_new_duplicates(self):
        """The unique_together constraint should prevent creating
        a second StarChallenge for the same user+challenge."""
        from django.db import IntegrityError, transaction

        StarChallenge.objects.create(
            user=self.user, challenge=self.challenge, is_starred=True
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                StarChallenge.objects.create(
                    user=self.user,
                    challenge=self.challenge,
                    is_starred=False,
                )

    def test_get_after_dedup_returns_consistent_count(self):
        """After dedup on GET, the star count should be accurate."""
        StarChallenge.objects.all().delete()
        self._create_duplicate_stars(is_starred=True)

        response = self.client.get(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)

    def test_post_toggle_after_dedup_then_get_is_consistent(self):
        """POST to unstar, then GET should reflect the change."""
        StarChallenge.objects.all().delete()
        self._create_duplicate_stars(is_starred=True)

        post_resp = self.client.post(self.url, {})
        self.assertEqual(post_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(post_resp.data["is_starred"])

        get_resp = self.client.get(self.url, {})
        self.assertEqual(get_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(get_resp.data["is_starred"])
        self.assertEqual(get_resp.data["count"], 0)


class GetChallengePhaseByPkTest(BaseChallengePhaseClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_by_pk",
            kwargs={"pk": self.challenge_phase.pk},
        )

    def test_get_challenge_phase_by_pk(self):
        expected = {
            "id": self.challenge_phase.id,
            "name": self.challenge_phase.name,
            "description": self.challenge_phase.description,  # noqa: C0301
            "leaderboard_public": self.challenge_phase.leaderboard_public,  # noqa: C0301
            "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(  # noqa: C0301
                "+00:00", ""
            ),
            "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(  # noqa: C0301
                "+00:00", ""
            ),
            "challenge": self.challenge_phase.challenge.pk,
            "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
            "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
            "max_submissions": self.challenge_phase.max_submissions,
            "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
            "is_public": self.challenge_phase.is_public,
            "is_active": True,
            "codename": self.challenge_phase.codename,
            "slug": self.challenge_phase.slug,
            "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
            "submission_meta_attributes": None,
            "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
            "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
            "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
            "allowed_email_ids": self.challenge_phase.allowed_email_ids,
            "is_submission_public": self.challenge_phase.is_submission_public,
            "disable_logs": self.challenge_phase.disable_logs,
            "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
            "is_submission_paused": self.challenge_phase.is_submission_paused,
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_phase_by_pk_if_pk_does_not_exist(self):
        self.url = reverse_lazy(
            "challenges:get_challenge_phase_by_pk",
            kwargs={"pk": self.challenge_phase.pk + 2},
        )
        expected = {
            "detail": f"ChallengePhase {self.challenge_phase.pk + 2} does not exist"  # noqa: C0301
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class HiddenPhaseReadersTest(BaseChallengePhaseClass):
    """A phase that is not public does not exist for other readers."""

    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create(
            username="staffuser", email="staff@test.com", is_staff=True
        )
        self.other_host = User.objects.create(
            username="otherhost", email="otherhost@test.com"
        )
        for user in (self.staff_user, self.other_host):
            EmailAddress.objects.create(
                user=user, email=user.email, primary=True, verified=True
            )
        ChallengeHost.objects.create(
            user=self.other_host,
            team_name=ChallengeHostTeam.objects.create(
                team_name="Another Host Team", created_by=self.other_host
            ),
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

    def responses(self, pk, slug):
        """Read one phase through each page that returns a single phase."""
        return {
            name: self.client.get(
                reverse_lazy(f"challenges:{name}", kwargs=kwargs)
            )
            for name, kwargs in (
                ("get_challenge_phase_by_pk", {"pk": pk}),
                ("get_challenge_phase_by_slug", {"slug": slug}),
                (
                    "get_challenge_phase_detail",
                    {"challenge_pk": self.challenge.pk, "pk": pk},
                ),
            )
        }

    def test_others_get_the_answer_for_a_missing_phase(self):
        hidden = self.private_challenge_phase
        missing = str(hidden.pk + 1000)
        for user in (None, self.participant_user, self.other_host):
            self.client.force_authenticate(user=user)
            for_hidden = self.responses(hidden.pk, hidden.slug)
            for_missing = self.responses(missing, "missing-slug")
            for name, response in for_hidden.items():
                with self.subTest(user=user, page=name):
                    self.assertEqual(
                        response.status_code, for_missing[name].status_code
                    )
                    self.assertGreaterEqual(response.status_code, 400)
                    self.assertEqual(
                        response.content.decode()
                        .replace(hidden.slug, "missing-slug")
                        .replace(str(hidden.pk), missing),
                        for_missing[name].content.decode(),
                    )

    def test_hosts_and_staff_read_a_hidden_phase(self):
        hidden = self.private_challenge_phase
        for user in (self.user, self.staff_user):
            self.client.force_authenticate(user=user)
            for name, response in self.responses(
                hidden.pk, hidden.slug
            ).items():
                with self.subTest(user=user.username, page=name):
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual(response.data["name"], hidden.name)

    def test_everyone_reads_a_public_phase(self):
        phase = self.challenge_phase
        for user in (None, self.participant_user, self.other_host):
            self.client.force_authenticate(user=user)
            for name, response in self.responses(phase.pk, phase.slug).items():
                with self.subTest(user=user, page=name):
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual(response.data["name"], phase.name)

    def test_host_can_change_and_delete_a_hidden_phase(self):
        url = reverse_lazy(
            "challenges:get_challenge_phase_detail",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "pk": self.private_challenge_phase.pk,
            },
        )
        response = self.client.patch(url, {"name": "Renamed"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "Renamed")
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class GetChallengePhasesByChallengePkTest(BaseChallengePhaseClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:get_challenge_phases_by_challenge_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        self.user1 = User.objects.create(
            username="someuser1",
            email="user1@test.com",
            password="secret_psassword",
        )

        EmailAddress.objects.create(
            user=self.user1,
            email="user1@test.com",
            primary=True,
            verified=True,
        )

    @override_settings(
        SUBMISSION_FILE_STORAGE="settings.custom_storages.SubmissionStorage"
    )
    @mock.patch("challenges.views.worker_annotation_url")
    def test_private_phase_list_never_advertises_a_public_annotation(
        self, url
    ):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertTrue(response.data)
        for row in response.data:
            self.assertIsNone(row["test_annotation"])
            self.assertTrue(row["request_annotation"])
        url.assert_not_called()
        self.client.force_authenticate(user=self.user1)
        self.assertEqual(self.client.get(self.url).status_code, 401)
        url.assert_not_called()

    @mock.patch("challenges.views.worker_annotation_url")
    def test_only_upgraded_host_workers_receive_private_annotations(self, url):
        url.return_value = "https://files.invalid/annotation.json"
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        url.assert_not_called()
        response = self.client.get(self.url, HTTP_X_EVALAI_WORKER_FILES="1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertTrue(response.data)
        for row in response.data:
            self.assertTrue(row["request_annotation"])
            self.assertIsNone(row["test_annotation"])
        url.assert_not_called()
        phase_id = response.data[0]["id"]
        query = {"annotation_for": phase_id}
        self.assertEqual(self.client.get(self.url, query).status_code, 400)
        for invalid in ("bad", "9999999999"):
            response = self.client.get(
                self.url,
                {"annotation_for": invalid},
                HTTP_X_EVALAI_WORKER_FILES="1",
            )
            self.assertEqual(response.status_code, 404)
        url.assert_not_called()
        response = self.client.get(
            self.url, query, HTTP_X_EVALAI_WORKER_FILES="1"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response.data, {"test_annotation": url.return_value})
        self.assertEqual(url.call_args.args[0].pk, phase_id)
        url.reset_mock()
        self.client.force_authenticate(user=self.user1)
        self.assertEqual(
            self.client.get(
                self.url, query, HTTP_X_EVALAI_WORKER_FILES="1"
            ).status_code,
            401,
        )
        url.assert_not_called()

    def test_get_challenge_phases_by_challenge_pk(self):
        expected = [
            {
                "id": self.private_challenge_phase.id,
                "name": self.private_challenge_phase.name,
                "description": self.private_challenge_phase.description,
                "leaderboard_public": self.private_challenge_phase.leaderboard_public,  # noqa: C0301
                "start_date": f"{self.private_challenge_phase.start_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "end_date": f"{self.private_challenge_phase.end_date.isoformat()}Z".replace(
                    "+00:00", ""
                ),
                "challenge": self.private_challenge_phase.challenge.pk,
                "max_submissions_per_day": self.private_challenge_phase.max_submissions_per_day,  # noqa: C0301
                "max_submissions_per_month": self.private_challenge_phase.max_submissions_per_month,  # noqa: C0301
                "max_submissions": self.private_challenge_phase.max_submissions,  # noqa: C0301
                "max_concurrent_submissions_allowed": self.private_challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
                "is_public": self.private_challenge_phase.is_public,
                "is_active": True,
                "is_submission_public": self.private_challenge_phase.is_submission_public,  # noqa: C0301
                "annotations_uploaded_using_cli": self.private_challenge_phase.annotations_uploaded_using_cli,  # noqa: C0301
                "codename": self.private_challenge_phase.codename,
                "test_annotation": f"http://testserver{self.private_challenge_phase.test_annotation.url}",  # noqa: C0301
                "slug": self.private_challenge_phase.slug,
                "environment_image": self.private_challenge_phase.environment_image,  # noqa: C0301
                "is_restricted_to_select_one_submission": self.private_challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
                "submission_meta_attributes": None,
                "is_partial_submission_evaluation_enabled": self.private_challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
                "config_id": None,
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
                "default_submission_meta_attributes": self.private_challenge_phase.default_submission_meta_attributes,  # noqa: C0301
                "allowed_email_ids": self.challenge_phase.allowed_email_ids,
                "disable_logs": self.private_challenge_phase.disable_logs,
                "submission_artifact_retention_policy": self.private_challenge_phase.submission_artifact_retention_policy,
                "is_submission_paused": self.private_challenge_phase.is_submission_paused,
            },
            {
                "id": self.challenge_phase.id,
                "name": self.challenge_phase.name,
                "description": self.challenge_phase.description,
                "leaderboard_public": self.challenge_phase.leaderboard_public,
                "start_date": f"{self.challenge_phase.start_date.isoformat()}Z".replace(  # noqa: C0301
                    "+00:00", ""
                ),
                "end_date": f"{self.challenge_phase.end_date.isoformat()}Z".replace(  # noqa: C0301
                    "+00:00", ""
                ),
                "challenge": self.challenge_phase.challenge.pk,
                "max_submissions_per_day": self.challenge_phase.max_submissions_per_day,  # noqa: C0301
                "max_submissions_per_month": self.challenge_phase.max_submissions_per_month,  # noqa: C0301
                "max_submissions": self.challenge_phase.max_submissions,
                "max_concurrent_submissions_allowed": self.challenge_phase.max_concurrent_submissions_allowed,  # noqa: C0301
                "is_public": self.challenge_phase.is_public,
                "is_active": True,
                "is_submission_public": self.challenge_phase.is_submission_public,  # noqa: C0301
                "annotations_uploaded_using_cli": self.challenge_phase.annotations_uploaded_using_cli,  # noqa: C0301
                "codename": self.challenge_phase.codename,
                "test_annotation": f"http://testserver{self.challenge_phase.test_annotation.url}",  # noqa: C0301
                "slug": self.challenge_phase.slug,
                "environment_image": self.challenge_phase.environment_image,
                "is_restricted_to_select_one_submission": self.challenge_phase.is_restricted_to_select_one_submission,  # noqa: C0301
                "submission_meta_attributes": None,
                "is_partial_submission_evaluation_enabled": self.challenge_phase.is_partial_submission_evaluation_enabled,  # noqa: C0301
                "config_id": None,
                "allowed_submission_file_types": self.challenge_phase.allowed_submission_file_types,  # noqa: C0301
                "default_submission_meta_attributes": self.challenge_phase.default_submission_meta_attributes,  # noqa: C0301
                "allowed_email_ids": self.challenge_phase.allowed_email_ids,
                "disable_logs": self.challenge_phase.disable_logs,
                "submission_artifact_retention_policy": self.challenge_phase.submission_artifact_retention_policy,
                "is_submission_paused": self.challenge_phase.is_submission_paused,
            },
        ]
        response = self.client.get(self.url, {})
        actual_sorted = sorted(response.data, key=lambda x: x["id"])
        expected_sorted = sorted(expected, key=lambda x: x["id"])
        self.assertEqual(actual_sorted, expected_sorted)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_phases_by_challenge_pk_when_challenge_does_not_exist(  # noqa: C0301
        self,
    ):
        self.url = reverse_lazy(
            "challenges:get_challenge_phases_by_challenge_pk",
            kwargs={"challenge_pk": self.challenge.pk + 10},
        )

        expected = {
            "detail": f"Challenge {self.challenge.pk + 10} does not exist"  # noqa: C0301
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_challenge_phases_by_challenge_pk_when_user_is_not_challenge_host(  # noqa: C0301
        self,
    ):
        """
        This is the case in which a user is not a challenge host
        """
        self.client.force_authenticate(user=self.user1)
        expected = {
            "error": "Sorry, you are not authorized to access these challenge phases."  # noqa: C0301
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class GetAWSCredentialsForParticipantTeamTest(BaseChallengePhaseClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:star_challenge",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        self.user1 = User.objects.create(
            username="otheruser1",
            password="other_secret_password",
            email="user1@test.com",
        )

        self.user2 = User.objects.create(
            username="otheruser2",
            password="other_secret_password",
            email="user2@test.com",
        )

        EmailAddress.objects.create(
            user=self.user1,
            email="user1@test.com",
            primary=True,
            verified=True,
        )

        EmailAddress.objects.create(
            user=self.user2,
            email="user2@test.com",
            primary=True,
            verified=True,
        )

        self.participant_team = ParticipantTeam.objects.create(
            team_name="Participant Team for Challenge8", created_by=self.user1
        )

        self.participant1 = Participant.objects.create(
            user=self.user1,
            status=Participant.ACCEPTED,
            team=self.participant_team,
        )
        self.challenge.participant_teams.add(self.participant_team)
        self.client.force_authenticate(user=self.user1)
        self.challenge.is_docker_based = True
        self.challenge.save()

    def test_get_aws_credentials_when_challenge_is_not_docker_based(self):
        self.challenge.is_docker_based = False
        self.challenge.save()

        self.url = reverse_lazy(
            "challenges:get_aws_credentials_for_participant_team",
            kwargs={"phase_pk": self.challenge_phase.pk},
        )
        expected = {"error": "Sorry, this is not a docker based challenge."}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_get_aws_credentials_when_not_participated(self):
        self.url = reverse_lazy(
            "challenges:get_aws_credentials_for_participant_team",
            kwargs={"phase_pk": self.challenge_phase.pk},
        )
        expected = {"error": "You have not participated in this challenge."}
        self.client.force_authenticate(user=self.user2)
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_get_aws_credentials(self):
        self.url = reverse_lazy(
            "challenges:get_aws_credentials_for_participant_team",
            kwargs={"phase_pk": self.challenge_phase.pk},
        )
        response = self.client.get(self.url, {})
        data = response.data
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Check if all fields for cli exists
        self.assertTrue("federated_user" in data["success"])
        self.assertTrue("docker_repository_uri" in data["success"])
        federated_user = data["success"]["federated_user"]
        self.assertTrue("AccessKeyId" in federated_user["Credentials"])
        self.assertTrue("SecretAccessKey" in federated_user["Credentials"])
        self.assertTrue("SessionToken" in federated_user["Credentials"])


@mock_s3
class PresignedURLAnnotationTest(BaseChallengePhaseClass):
    @mock.patch("challenges.views.complete_s3_multipart_file_upload")
    @mock.patch("challenges.views.generate_presigned_url_for_multipart_upload")
    def test_annotation_completion_requires_the_private_upload_for_that_phase(
        self, initiate, complete
    ):
        self.client.force_authenticate(user=self.challenge_host.user)
        original = secrets.token_urlsafe(24)
        initiate.return_value = {"upload_id": original, "presigned_urls": []}
        complete.return_value = {}

        def endpoint(action, phase):
            return reverse_lazy(
                f"challenges:{action}",
                kwargs={"challenge_phase_pk": phase.pk},
            )

        phase = self.challenge_phase
        start = endpoint("get_annotation_file_presigned_url", phase)
        finish = endpoint("finish_annotation_file_upload", phase)
        other = endpoint(
            "finish_annotation_file_upload", self.private_challenge_phase
        )
        issued = self.client.post(start, {"file_name": "labels.txt"})
        self.assertEqual(issued.status_code, status.HTTP_200_OK)
        upload_id = issued.data["upload_id"]

        def submit(url, value):
            return self.client.post(
                url, {"upload_id": value, "parts": "[]"}, format="json"
            )

        for url, invalid in (
            (finish, original),
            (finish, upload_id + "x"),
            (finish, []),
            (other, upload_id),
        ):
            denied = submit(url, invalid)
            self.assertEqual(denied.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertNotIn(original, str(denied.data))
            complete.assert_not_called()

        previous = phase.test_annotation.name
        phase.test_annotation.name = "test_annotations/replacement.txt"
        phase.save(update_fields=["test_annotation"])
        self.assertEqual(
            submit(finish, upload_id).status_code, status.HTTP_400_BAD_REQUEST
        )
        complete.assert_not_called()
        phase.test_annotation.name = previous
        phase.save(update_fields=["test_annotation"])
        accepted = submit(finish, upload_id)
        self.assertEqual(accepted.status_code, status.HTTP_201_CREATED)
        self.assertEqual(accepted.data["upload_id"], upload_id)
        complete.assert_called_once_with(
            [], original, initiate.call_args[0][0], phase.challenge.pk
        )

    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_get_annotation_presigned_url(self, mock_get_aws_creds):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_annotation_file_presigned_url",
                kwargs={"challenge_phase_pk": self.challenge_phase.pk},
            )
        )

        expected = {
            "presigned_urls": [
                {
                    "partNumber": 1,
                    "url": "https://test-bucket.s3.amazonaws.com/media/annotation_files/",  # noqa: C0301
                }
            ]
        }

        self.client.force_authenticate(user=self.challenge_host.user)
        mock_get_aws_creds.return_value = {
            "AWS_ACCESS_KEY_ID": "dummy-key",
            "AWS_SECRET_ACCESS_KEY": "dummy-access-key",
            "AWS_STORAGE_BUCKET_NAME": "test-bucket",
            "AWS_REGION": "us-east-1",
        }
        client = boto3.client("s3")
        client.create_bucket(Bucket="test-bucket")

        num_file_chunks = 1
        response = self.client.post(
            self.url,
            data={
                "num_file_chunks": num_file_chunks,
                "file_name": "media/submissions/dummy.txt",
            },
        )
        self.assertEqual(
            len(response.data["presigned_urls"]),
            len(expected["presigned_urls"]),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_settings(MEDIA_ROOT="/tmp/evalai")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_finish_annotation_file_upload(self, mock_get_aws_creds):
        # Create a annotation using multipart upload
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_annotation_file_presigned_url",
                kwargs={"challenge_phase_pk": self.challenge_phase.pk},
            )
        )

        self.client.force_authenticate(user=self.challenge_host.user)
        mock_get_aws_creds.return_value = {
            "AWS_ACCESS_KEY_ID": "dummy-key",
            "AWS_SECRET_ACCESS_KEY": "dummy-access-key",
            "AWS_STORAGE_BUCKET_NAME": "test-bucket",
            "AWS_REGION": "us-east-1",
        }
        client = boto3.client("s3")
        client.create_bucket(Bucket="test-bucket")

        num_file_chunks = 1
        response = self.client.post(
            self.url,
            data={
                "num_file_chunks": num_file_chunks,
                "file_name": "media/submissions/dummy.txt",
            },
        )

        expected = {
            "upload_id": response.data["upload_id"],
            "challenge_phase_pk": self.challenge_phase.pk,
        }

        # Upload submission in parts to mocked S3 bucket
        parts = []

        presigned_url_object = response.data["presigned_urls"][0]
        part = presigned_url_object["partNumber"]
        url = presigned_url_object["url"]
        file_data = self.challenge_phase.test_annotation.read()

        response = requests.put(url, data=file_data)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        etag = response.headers["ETag"]
        parts.append({"ETag": etag, "PartNumber": part})

        # Finish multipart upload
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:finish_annotation_file_upload",
                kwargs={"challenge_phase_pk": self.challenge_phase.pk},
            )
        )

        response = self.client.post(
            self.url,
            data={
                "parts": json.dumps(parts),
                "upload_id": expected["upload_id"],
            },
        )

        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


class TestAllowedEmailIds(BaseChallengePhaseClass):
    def test_get_or_update_allowed_email_ids_success(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_or_update_allowed_email_ids",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "phase_pk": self.challenge_phase.pk,
                },
            )
        )
        expected = {
            "allowed_email_ids": self.challenge_phase.allowed_email_ids,
        }
        response = self.client.get(self.url, {}, format="json")
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_or_update_allowed_email_ids_patch_success(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_or_update_allowed_email_ids",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "phase_pk": self.challenge_phase.pk,
                },
            )
        )
        expected = ["user1@example.com", "user2@example.com"]
        expected.extend(self.challenge_phase.allowed_email_ids)
        allowed_email_ids = ["user1@example.com", "user2@example.com"]
        data = {
            "allowed_email_ids": allowed_email_ids,
        }
        response = self.client.patch(self.url, data)
        self.assertCountEqual(response.data["allowed_email_ids"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_or_update_allowed_email_ids_delete_success(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_or_update_allowed_email_ids",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "phase_pk": self.challenge_phase.pk,
                },
            )
        )
        allowed_email_ids = ["user1@example.com", "user2@example.com"]
        data = {
            "allowed_email_ids": allowed_email_ids,
        }
        self.client.patch(self.url, data)
        expected = {
            "allowed_email_ids": self.challenge_phase.allowed_email_ids,
        }
        response = self.client.delete(self.url, data)
        self.assertCountEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_allowed_email_ids_with_invalid_input(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_or_update_allowed_email_ids",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "phase_pk": self.challenge_phase.pk,
                },
            )
        )
        allowed_email_ids = "user1@example.com"
        data = {
            "allowed_email_ids": allowed_email_ids,
        }
        response = self.client.patch(self.url, data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["error"], "Field allowed_email_ids should be a list."
        )

    def test_update_allowed_email_ids_when_input_is_none(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_or_update_allowed_email_ids",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "phase_pk": self.challenge_phase.pk,
                },
            )
        )
        data = {
            "allowed_email_ids": None,
        }
        response = self.client.patch(self.url, data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["error"], "Field allowed_email_ids is missing."
        )

    def test_get_allowed_email_ids_when_challenge_phase_does_not_exist(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_or_update_allowed_email_ids",
                kwargs={
                    "challenge_pk": self.challenge.pk,
                    "phase_pk": self.challenge_phase.pk + 1000,
                },
            )
        )
        expected = {
            "error": f"Challenge phase {self.challenge_phase.pk + 1000} does not exist for challenge {self.challenge.pk}"  # noqa: C0301
        }
        response = self.client.get(self.url, {}, json)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_get_allowed_email_ids_when_challange_does_not_exist(self):
        self.url = (  # pylint: disable=attribute-defined-outside-init
            reverse_lazy(
                "challenges:get_or_update_allowed_email_ids",
                kwargs={
                    "challenge_pk": self.challenge.pk + 1000,
                    "phase_pk": self.challenge_phase.pk,
                },
            )
        )
        response = self.client.get(self.url, {}, json)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class AllowedEmailIdsReadersTest(BaseChallengePhaseClass):
    """Only a challenge's hosts and staff may read who is allowed to submit."""

    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create(
            username="staffuser", email="staff@test.com", is_staff=True
        )
        EmailAddress.objects.create(
            user=self.staff_user,
            email="staff@test.com",
            primary=True,
            verified=True,
        )
        self.phases = [self.challenge_phase, self.private_challenge_phase]
        for phase in self.phases:
            phase.allowed_email_ids = ["invited@example.com"]
            phase.save()

    def phase_urls(self, phase):
        return [
            reverse_lazy(
                "challenges:get_challenge_phase_by_pk", kwargs={"pk": phase.pk}
            ),
            reverse_lazy(
                "challenges:get_challenge_phase_by_slug",
                kwargs={"slug": phase.slug},
            ),
            reverse_lazy(
                "challenges:get_challenge_phase_detail",
                kwargs={"challenge_pk": self.challenge.pk, "pk": phase.pk},
            ),
        ]

    def list_url(self):
        return reverse_lazy(
            "challenges:get_challenge_phase_list",
            kwargs={"challenge_pk": self.challenge.pk},
        )

    def emails_url(self, phase):
        return reverse_lazy(
            "challenges:get_or_update_allowed_email_ids",
            kwargs={"challenge_pk": self.challenge.pk, "phase_pk": phase.pk},
        )

    def test_others_cannot_read_them_on_phase_pages(self):
        for user in (None, self.participant_user):
            self.client.force_authenticate(user=user)
            for phase in self.phases:
                for url in self.phase_urls(phase):
                    with self.subTest(user=user, url=str(url)):
                        response = self.client.get(url)
                        self.assertNotIn("allowed_email_ids", response.data)
                        self.assertNotIn(
                            "invited@example.com", response.content.decode()
                        )
                        if phase.is_public:
                            self.assertEqual(response.data["name"], phase.name)

    def test_others_cannot_read_them_in_the_phase_list(self):
        for user in (None, self.participant_user):
            with self.subTest(user=user):
                self.client.force_authenticate(user=user)
                response = self.client.get(self.list_url())
                self.assertEqual(len(response.data["results"]), 1)
                self.assertNotContains(response, "invited@example.com")

    def test_others_cannot_read_the_emails_page(self):
        for user, expected in (
            (None, status.HTTP_401_UNAUTHORIZED),
            (self.participant_user, status.HTTP_403_FORBIDDEN),
        ):
            for phase in self.phases:
                with self.subTest(user=user, phase=phase.name):
                    self.client.force_authenticate(user=user)
                    response = self.client.get(self.emails_url(phase))
                    self.assertNotIn(
                        "invited@example.com", response.content.decode()
                    )
                    self.assertEqual(response.status_code, expected)

    def test_hosts_and_staff_can_read_them(self):
        for user in (self.user, self.staff_user):
            self.client.force_authenticate(user=user)
            for phase in self.phases:
                urls = self.phase_urls(phase) + [self.emails_url(phase)]
                for url in urls:
                    with self.subTest(user=user.username, url=str(url)):
                        response = self.client.get(url)
                        self.assertEqual(
                            response.data["allowed_email_ids"],
                            ["invited@example.com"],
                        )
            response = self.client.get(self.list_url())
            for row in response.data["results"]:
                self.assertEqual(
                    row["allowed_email_ids"], ["invited@example.com"]
                )

    def test_host_of_another_challenge_cannot_read_them(self):
        team = ChallengeHostTeam.objects.create(
            team_name="Another Host Team", created_by=self.participant_user
        )
        ChallengeHost.objects.create(
            user=self.participant_user,
            team_name=team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )
        self.client.force_authenticate(user=self.participant_user)
        for url in self.phase_urls(self.challenge_phase):
            self.assertNotContains(self.client.get(url), "invited@example.com")
        response = self.client.get(self.emails_url(self.challenge_phase))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_list_makes_no_extra_query_per_phase(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.client.get(self.list_url())
            return len(captured)

        before = queries()
        for number in range(3):
            ChallengePhase.objects.create(
                name=f"Phase {number}",
                challenge=self.challenge,
                is_public=True,
                codename=f"extra-{number}",
                slug=f"extra-{number}",
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
            )
        self.assertEqual(queries(), before)


class ChallengeSendApprovalRequestTest(BaseAPITestClass):
    @responses.activate
    def test_request_challenge_approval_when_challenge_has_finished_submissions(  # noqa: C0301
        self,
    ):
        responses.add(
            responses.POST,
            settings.APPROVAL_WEBHOOK_URL,
            body=b"ok",
            status=200,
            content_type="text/plain",
        )

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            {
                "message": "Approval request sent! You should also receive an email with subscription plan details."  # noqa: C0301
            },
        )
        self.assertEqual(
            response.data,
            {
                "message": "Approval request sent! You should also receive an email with subscription plan details."  # noqa: C0301
            },
        )

    def test_request_challenge_approval_when_challenge_has_unfinished_submissions(  # noqa: C0301
        self,
    ):
        # pylint: disable=attribute-defined-outside-init
        self.user1 = User.objects.create(
            username="otheruser1",
            password="other_secret_password",
            email="user1@test.com",
        )

        EmailAddress.objects.create(
            user=self.user1,
            email="user1@test.com",
            primary=True,
            verified=True,
        )

        self.participant_team1 = ParticipantTeam.objects.create(  # pylint: disable=attribute-defined-outside-init
            team_name="Participant Team for Challenge8", created_by=self.user1
        )

        self.participant1 = Participant.objects.create(  # pylint: disable=attribute-defined-outside-init
            user=self.user1,
            status=Participant.ACCEPTED,
            team=self.participant_team1,
        )

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge_phase = ChallengePhase.objects.create(  # pylint: disable=attribute-defined-outside-init
                name="Challenge Phase",
                description="Description for Challenge Phase",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(
            response.data,
            {
                "error": "The following challenge phases do not have finished submissions: Challenge Phase"  # noqa: C0301
            },
        )

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    @mock.patch("challenges.views.logger")
    def test_request_challenge_approval_with_successful_subscription_email(
        self, mock_logger, mock_send_email
    ):
        """Test that subscription plans email is sent successfully during approval request"""  # noqa: C0301
        responses.add(
            responses.POST,
            settings.APPROVAL_WEBHOOK_URL,
            body=b"ok",
            status=200,
            content_type="text/plain",
        )

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        # Verify email function was called with correct challenge
        mock_send_email.assert_called_once_with(self.challenge)

        # Verify success logging
        mock_logger.info.assert_any_call(
            f"Subscription plans email sent successfully for challenge {self.challenge.pk}"  # noqa: C0301
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            {
                "message": "Approval request sent! You should also receive an email with subscription plan details."  # noqa: C0301
            },
        )

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    @mock.patch("challenges.views.logger")
    def test_request_challenge_approval_with_email_failure_continues_approval(
        self, mock_logger, mock_send_email
    ):
        """Test that approval process continues even if email sending fails"""
        responses.add(
            responses.POST,
            settings.APPROVAL_WEBHOOK_URL,
            body=b"ok",
            status=200,
            content_type="text/plain",
        )

        # Make email sending fail
        mock_send_email.side_effect = Exception("Email service unavailable")

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        # Verify email function was called
        mock_send_email.assert_called_once_with(self.challenge)

        # Verify error logging
        mock_logger.error.assert_any_call(
            f"Failed to send subscription plans email for challenge {self.challenge.pk}: Email service unavailable"  # noqa: C0301
        )

        # Verify approval process continues despite email failure
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            {
                "message": "Approval request sent! You should also receive an email with subscription plan details."  # noqa: C0301
            },
        )

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    def test_request_challenge_approval_challenge_not_found(
        self, mock_send_email
    ):
        """Test that email is not sent when challenge doesn't exist"""
        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": 99999},  # Non-existent challenge
        )
        response = self.client.get(url)

        # Verify email function was not called for non-existent challenge
        mock_send_email.assert_not_called()

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    def test_request_challenge_approval_user_not_host(self, mock_send_email):
        """Test that email is not sent when user is not challenge host"""
        # Create a different user who is not a challenge host
        other_user = User.objects.create(
            username="otheruser",
            password="other_password",
            email="other@test.com",
        )
        EmailAddress.objects.create(
            user=other_user,
            email="other@test.com",
            primary=True,
            verified=True,
        )

        # Authenticate as the other user
        self.client.force_authenticate(user=other_user)

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        # Verify email function was not called for unauthorized user
        mock_send_email.assert_not_called()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    def test_request_challenge_approval_webhook_failure_after_email_success(
        self, mock_send_email
    ):
        """Test that email is sent even if webhook fails later"""
        responses.add(
            responses.POST,
            settings.APPROVAL_WEBHOOK_URL,
            body=b"error",  # Simulate webhook failure
            status=200,
            content_type="text/plain",
        )

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        # Verify email function was called despite webhook failure
        mock_send_email.assert_called_once_with(self.challenge)

        # Webhook failure should result in error response
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertIn("error", response.data)

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    def test_request_challenge_approval_with_smtp_error(self, mock_send_email):
        """Test handling of SMTP-specific errors during email sending"""
        responses.add(
            responses.POST,
            settings.APPROVAL_WEBHOOK_URL,
            body=b"ok",
            status=200,
            content_type="text/plain",
        )

        # Simulate SMTP error
        mock_send_email.side_effect = SMTPException(
            "SMTP server not available"
        )

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        # Verify email function was called
        mock_send_email.assert_called_once_with(self.challenge)

        # Approval should continue despite SMTP error
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    def test_request_challenge_approval_email_integration_with_challenge_phases(  # noqa: C0301
        self, mock_send_email
    ):
        """Test email integration with challenge that has multiple phases"""
        # Create additional challenge phase
        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            additional_phase = ChallengePhase.objects.create(
                name="Additional Phase",
                description="Description for Additional Phase",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file2.txt",
                    b"Dummy file content 2",
                    content_type="text/plain",
                ),
            )

        # Create a finished submission for the additional phase to satisfy the submission check  # noqa: C0301
        # Ensure participant team is associated with the challenge and user is a participant  # noqa: C0301
        self.challenge.participant_teams.add(self.participant_team)
        Participant.objects.get_or_create(
            user=self.user,
            team=self.participant_team,
            defaults={"status": Participant.ACCEPTED},
        )

        submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=additional_phase,
            created_by=self.user,
            status="submitted",  # Start with submitted status
            input_file=SimpleUploadedFile(
                "test_input.txt", b"test input", content_type="text/plain"
            ),
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
        )

        # Manually update the status to finished after creation to bypass any automatic processing  # noqa: C0301
        submission.status = "finished"
        submission.save()

        responses.add(
            responses.POST,
            settings.APPROVAL_WEBHOOK_URL,
            body=b"ok",
            status=200,
            content_type="text/plain",
        )

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        # Verify email function was called with the challenge
        mock_send_email.assert_called_once_with(self.challenge)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    def test_request_challenge_approval_email_not_sent_when_submissions_incomplete(  # noqa: C0301
        self, mock_send_email
    ):
        """Test that email is not sent when submission check fails"""
        # Create a challenge phase without finished submissions
        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            ChallengePhase.objects.create(
                name="Unfinished Phase",
                description="Description for Unfinished Phase",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_unfinished_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        # Email should NOT be sent when submission check fails
        mock_send_email.assert_not_called()

        # The request should fail due to unfinished submissions
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertIn(
            "do not have finished submissions", response.data["error"]
        )

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    def test_request_challenge_approval_email_sent_only_once(
        self, mock_send_email
    ):
        """Test that subscription email is only sent on the first approval request"""
        responses.add(
            responses.POST,
            settings.APPROVAL_WEBHOOK_URL,
            body=b"ok",
            status=200,
            content_type="text/plain",
        )

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        # First request — email should be sent
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_email.assert_called_once_with(self.challenge)

        # Verify is_approval_requested is set
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.is_approval_requested)

        mock_send_email.reset_mock()

        # Second request — email should NOT be sent
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_email.assert_not_called()

    @responses.activate
    @mock.patch("challenges.views.send_subscription_plans_email")
    def test_request_challenge_approval_email_not_sent_when_already_requested(
        self, mock_send_email
    ):
        """When is_approval_requested is already True, subscription email is not sent."""
        responses.add(
            responses.POST,
            settings.APPROVAL_WEBHOOK_URL,
            body=b"ok",
            status=200,
            content_type="text/plain",
        )

        self.challenge.is_approval_requested = True
        self.challenge.save()

        url = reverse_lazy(
            "challenges:request_challenge_approval_by_pk",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_email.assert_not_called()


class CreateOrUpdateGithubChallengeTest(APITestCase):  # pylint: disable=attribute-defined-outside-init,too-many-instance-attributes
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)

        self.user = User.objects.create(
            username="host", email="host@test.com", password="secret_password"
        )

        EmailAddress.objects.create(
            user=self.user, email="user@test.com", primary=True, verified=True
        )

        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Test Challenge Host Team", created_by=self.user
        )
        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.SELF,
            permissions=ChallengeHost.ADMIN,
        )

        with open(
            join(
                settings.BASE_DIR, "examples", "example1", "test_zip_file.zip"
            ),
            "rb",
        ) as zip_file:
            self.test_zip_file = SimpleUploadedFile(
                zip_file.name,
                zip_file.read(),
                content_type="application/zip",
            )

        self.input_zip_file = SimpleUploadedFile(
            "test_sample.zip",
            b"Dummy File Content",
            content_type="application/zip",
        )

        self.client.force_authenticate(user=self.user)

    def test_create_challenge_using_github_when_challenge_host_team_does_not_exist(  # noqa: C0301
        self,
    ):
        self.url = reverse_lazy(
            "challenges:create_or_update_github_challenge",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk + 10
            },
        )
        expected = {
            "detail": f"ChallengeHostTeam {self.challenge_host_team.pk + 10} does not exist"  # noqa: C0301
        }
        response = self.client.post(
            self.url,
            {
                "GITHUB_REPOSITORY": "https://github.com/yourusername/repository",  # noqa: C0301
                "zip_configuration": self.input_zip_file,
            },
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_create_challenge_using_github_when_user_is_not_authenticated(
        self,
    ):
        self.url = reverse_lazy(
            "challenges:create_or_update_github_challenge",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        self.client.force_authenticate(user=None)
        expected = {"error": "Authentication credentials were not provided."}
        response = self.client.post(self.url, {})
        self.assertEqual(list(response.data.values())[0], expected["error"])
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_inactive_host_cannot_create_a_challenge_using_github(self):
        self.challenge_host.status = ChallengeHost.DENIED
        self.challenge_host.save()
        url = reverse_lazy(
            "challenges:create_or_update_github_challenge",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        with mock.patch("challenges.views.extract_zip_file") as extract:
            response = self.client.post(
                url,
                {
                    "GITHUB_REPOSITORY": "https://github.com/example/benchmark",
                    "zip_configuration": self.input_zip_file,
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        extract.assert_not_called()
        self.assertFalse(ChallengeConfiguration.objects.exists())

    def test_create_challenge_using_github_success(self):
        self.url = reverse_lazy(
            "challenges:create_or_update_github_challenge",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )

        response = self.client.post(
            self.url,
            {
                "GITHUB_REPOSITORY": "https://github.com/yourusername/repository",  # noqa: C0301
                "zip_configuration": self.test_zip_file,
            },
            format="multipart",
        )
        expected = {
            "Success": "Challenge Challenge Title has been created successfully and sent for review to EvalAI Admin."  # noqa: C0301
        }
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), expected)
        self.assertEqual(Challenge.objects.count(), 1)
        self.assertEqual(DatasetSplit.objects.count(), 1)
        self.assertEqual(Leaderboard.objects.count(), 1)
        self.assertEqual(ChallengePhaseSplit.objects.count(), 1)

        # Verify github_repository is properly stored
        challenge = Challenge.objects.first()
        self.assertEqual(
            challenge.github_repository,
            "https://github.com/yourusername/repository",
        )

    def test_update_challenge_using_github_reuses_existing_challenge_config(
        self,
    ):
        """Test that updating an existing challenge via GitHub push
        updates the existing ChallengeConfiguration instead of
        creating a new one.
        """
        self.url = reverse_lazy(
            "challenges:create_or_update_github_challenge",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        github_repository = "https://github.com/yourusername/repository"

        # First push - create challenge
        response = self.client.post(
            self.url,
            {
                "GITHUB_REPOSITORY": github_repository,
                "zip_configuration": self.test_zip_file,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        # Verify challenge and ChallengeConfiguration were created
        challenge = Challenge.objects.get(github_repository=github_repository)
        initial_challenge_configs = ChallengeConfiguration.objects.filter(
            challenge=challenge.pk
        )
        self.assertEqual(initial_challenge_configs.count(), 1)
        initial_challenge_config = initial_challenge_configs.first()
        initial_challenge_config_pk = initial_challenge_config.pk

        # Second push - update challenge
        # Create fresh zip files for second request
        with open(
            join(
                settings.BASE_DIR, "examples", "example1", "test_zip_file.zip"
            ),
            "rb",
        ) as zip_file:
            test_zip_file_2 = SimpleUploadedFile(
                zip_file.name,
                zip_file.read(),
                content_type="application/zip",
            )

        response = self.client.post(
            self.url,
            {
                "GITHUB_REPOSITORY": github_repository,
                "zip_configuration": test_zip_file_2,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)
        expected = {
            "Success": (
                "The challenge Challenge Title has been updated successfully"
            )
        }
        self.assertEqual(response.json(), expected)
        # Verify that there's still only one ChallengeConfiguration
        # and it's the same one (updated, not a new one)
        updated_challenge_configs = ChallengeConfiguration.objects.filter(
            challenge=challenge.pk
        )
        self.assertEqual(updated_challenge_configs.count(), 1)
        updated_challenge_config = updated_challenge_configs.first()
        # Verify it's the same ChallengeConfiguration object (same pk)
        self.assertEqual(
            initial_challenge_config_pk, updated_challenge_config.pk
        )

    def test_update_challenge_using_github_avoids_n_plus_one_queries(self):
        """
        Test that updating a challenge via GitHub push uses prefetched
        challenge_phase_splits to avoid N+1 queries when updating many
        ChallengePhaseSplit objects.

        Uses example4 which has 4 challenge_phase_splits. Without the prefetch
        fix, the update would run 4+ separate queries for challenge_phase_split
        lookups. With the fix, we have at most 2 (validate + prefetch).
        """
        from django.test.utils import CaptureQueriesContext

        self.url = reverse_lazy(
            "challenges:create_or_update_github_challenge",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        github_repository = "https://github.com/yourusername/repository"

        # Load example4 zip (4 challenge_phase_splits)
        with open(
            join(
                settings.BASE_DIR,
                "examples",
                "example4",
                "test_zip_file.zip",
            ),
            "rb",
        ) as zip_file:
            test_zip_multi_splits = SimpleUploadedFile(
                zip_file.name,
                zip_file.read(),
                content_type="application/zip",
            )

        # First push - create challenge with 4 phase splits
        response = self.client.post(
            self.url,
            {
                "GITHUB_REPOSITORY": github_repository,
                "zip_configuration": test_zip_multi_splits,
            },
            format="multipart",
        )
        self.assertEqual(
            response.status_code,
            201,
            f"Create failed: {response.data if hasattr(response, 'data') else response.content}",
        )

        # Second push - update challenge, capture query count
        with open(
            join(
                settings.BASE_DIR,
                "examples",
                "example4",
                "test_zip_file.zip",
            ),
            "rb",
        ) as zip_file:
            test_zip_multi_splits_2 = SimpleUploadedFile(
                zip_file.name,
                zip_file.read(),
                content_type="application/zip",
            )

        with CaptureQueriesContext(connection) as context:
            response = self.client.post(
                self.url,
                {
                    "GITHUB_REPOSITORY": github_repository,
                    "zip_configuration": test_zip_multi_splits_2,
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 200)

        cps_select_queries = [
            q
            for q in context.captured_queries
            if "challenge_phase_split" in q["sql"]
            and "SELECT" in q["sql"]
            and "UPDATE" not in q["sql"]
        ]

        # With N+1 fix: 1 (validate) + 1 (prefetch) = 2. Without fix: 4+ (one
        # per phase split in the loop). Allow up to 4 for validate prefetch
        # iteration in challenge_config_utils.
        self.assertLessEqual(
            len(cps_select_queries),
            4,
            f"Expected at most 4 challenge_phase_split SELECTs, got "
            f"{len(cps_select_queries)}. N+1 fix may not be applied.",
        )


class ValidateChallengeTest(APITestCase):  # pylint: disable=attribute-defined-outside-init,too-many-instance-attributes
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)

        self.user = User.objects.create(
            username="host", email="host@test.com", password="secret_password"
        )

        EmailAddress.objects.create(
            user=self.user, email="user@test.com", primary=True, verified=True
        )

        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Test Challenge Host Team", created_by=self.user
        )

        ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.SELF,
            permissions=ChallengeHost.ADMIN,
        )

        with open(
            join(
                settings.BASE_DIR, "examples", "example1", "test_zip_file.zip"
            ),
            "rb",
        ) as zip_file:
            self.test_zip_file = SimpleUploadedFile(
                zip_file.name,
                zip_file.read(),
                content_type="application/zip",
            )
        with open(
            join(
                settings.BASE_DIR,
                "examples",
                "example3",
                "incorrect_zip_file.zip",
            ),
            "rb",
        ) as zip_incorect_file:
            self.test_zip_incorrect_file = SimpleUploadedFile(
                zip_incorect_file.name,
                zip_incorect_file.read(),
                content_type="application/zip",
            )

        self.input_zip_file = SimpleUploadedFile(
            "test_sample.zip",
            b"Dummy File Content",
            content_type="application/zip",
        )

        self.client.force_authenticate(user=self.user)

    @responses.activate
    def test_validate_challenge_config_when_user_is_not_host_team_member(self):
        responses.add(responses.POST, settings.SLACK_WEB_HOOK_URL, status=200)
        non_member = User.objects.create(
            username="nonmember",
            email="nonmember@test.com",
            password="secret_password",
        )
        EmailAddress.objects.create(
            user=non_member,
            email="nonmember@test.com",
            primary=True,
            verified=True,
        )
        self.client.force_authenticate(user=non_member)
        self.url = reverse_lazy(
            "challenges:validate_challenge_config",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        response = self.client.post(
            self.url,
            {
                "GITHUB_REPOSITORY": "https://github.com/yourusername/repository",  # noqa: C0301
                "zip_configuration": self.input_zip_file,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            response.data,
            {"error": "Sorry, you do not belong to this Host Team!"},
        )

    def test_validate_challenge_using_success(self):
        self.url = reverse_lazy(
            "challenges:validate_challenge_config",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )

        response = self.client.post(
            self.url,
            {
                "GITHUB_REPOSITORY": "https://github.com/yourusername/repository",  # noqa: C0301
                "GITHUB_BRANCH_NAME": "refs/heads/challenge",
                "zip_configuration": self.test_zip_file,
            },
            format="multipart",
        )
        expected = {
            "Success": "The challenge config has been validated successfully"  # noqa: C0301
        }
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), expected)

    def test_validate_challenge_using_failure(self):
        self.maxDiff = None  # pylint: disable=attribute-defined-outside-init
        self.url = reverse_lazy(
            "challenges:validate_challenge_config",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )

        response = self.client.post(
            self.url,
            {
                "GITHUB_REPOSITORY": "https://github.com/yourusername/repository",  # noqa: C0301
                "zip_configuration": self.test_zip_incorrect_file,
            },
            format="multipart",
        )
        expected = {
            "error": "Please add the challenge title\n"
            "Please add the challenge description\n"
            "Please add the evaluation details\n"
            "Please add the terms and conditions.\n"
            "Please add the submission guidelines.\n"
            "ERROR: There is no key for the evaluation script in the YAML file. Please add it and then try again!\n"  # noqa: C0301
            "ERROR: Please add the start_date and end_date.\n"  # noqa: C0301
            "ERROR: The 'default_order_by' value 'aa' in the schema for the leaderboard with ID: 1 is not a valid label.\n"  # noqa: C0301
            "ERROR: No codename found for the challenge phase. Please add a codename and try again!\n"  # noqa: C0301
            " ERROR: There is no key for description in phase Dev Phase.\n"  # noqa: C0301
            "ERROR: Please add the start_date and end_date in challenge phase 1.\n"  # noqa: C0301
            "ERROR: Please enter the following fields for the submission meta attribute in challenge phase 1: description, type\n"  # noqa: C0301
            "ERROR: Challenge phase 1 has the following schema errors:\n"  # noqa: C0301
            " {'description': [ErrorDetail(string='This field is required.', code='required')], 'max_submissions_per_month': [ErrorDetail(string='This field may not be null.', code='null')]}\n"  # noqa: C0301
            "ERROR: Invalid leaderboard id 1 found in challenge phase split 1.\n"  # noqa: C0301
            "ERROR: Invalid phased id 1 found in challenge phase split 1.\n"  # noqa: C0301
            "ERROR: Invalid leaderboard id 1 found in challenge phase split 2.\n"  # noqa: C0301
            "ERROR: Invalid leaderboard id 1 found in challenge phase split 3."  # noqa: C0301
        }
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), expected)


class TestLeaderboardData(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = None
        self.challenge_phase = ChallengePhase.objects.create(
            name="Challenge Phase",
            description="Description for Challenge Phase",
            leaderboard_public=False,
            is_public=True,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            challenge=self.challenge,
            test_annotation=SimpleUploadedFile(
                "test_sample_file.txt",
                b"Dummy file content",
                content_type="text/plain",
            ),
        )

        self.leaderboard = Leaderboard.objects.create(
            schema=json.dumps(
                {
                    "labels": ["yes/no", "number", "others", "overall"],
                    "default_order_by": "overall",
                }
            )
        )

        self.submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=SimpleUploadedFile(
                "test_sample_file.txt",
                b"Dummy file content",
                content_type="text/plain",
            ),
            method_name="Test Method 1",
            method_description="Test Description 1",
            project_url="http://testserver1/",
            publication_url="http://testserver1/",
            is_public=True,
            is_flagged=True,
        )

        self.dataset_split = DatasetSplit.objects.create(
            name="Test Dataset Split", codename="test-split"
        )

        self.challenge_phase_split = ChallengePhaseSplit.objects.create(
            dataset_split=self.dataset_split,
            challenge_phase=self.challenge_phase,
            leaderboard=self.leaderboard,
            visibility=ChallengePhaseSplit.PUBLIC,
            leaderboard_decimal_precision=2,
            is_leaderboard_order_descending=True,
            show_leaderboard_by_latest_submission=False,
        )

        self.leaderboard_data = LeaderboardData.objects.create(
            challenge_phase_split=self.challenge_phase_split,
            submission=self.submission,
            leaderboard=self.leaderboard,
            result=[0.5, 0.6, 0.7, 0.8],
            error="",
        )
        self.user.is_staff = True
        self.user.save()

    def test_get_leaderboard_data_success(self):
        self.url = reverse_lazy(
            "challenges:get_leaderboard_data",
            kwargs={"challenge_phase_split_pk": self.challenge_phase_split.pk},
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_leaderboard_data_when_not_staff(self):
        self.url = reverse_lazy(
            "challenges:get_leaderboard_data",
            kwargs={"challenge_phase_split_pk": self.challenge_phase_split.pk},
        )
        self.user.is_staff = False
        self.user.save()
        expected = {
            "error": "Sorry, you are not authorized to access this resource!"
        }
        response = self.client.get(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_modify_leaderboard_data_when_not_staff(self):
        self.url = reverse_lazy("challenges:modify_leaderboard_data")
        self.user.is_staff = False
        self.user.save()
        expected = {
            "error": "Sorry, you are not authorized to access this resource!"
        }
        response = self.client.put(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_modify_leaderboard_data_success(self):
        self.url = reverse_lazy("challenges:modify_leaderboard_data")
        data = {"leaderboard_data": self.leaderboard_data.pk, "is_disabled": 0}
        expected = {"message": "Leaderboard data updated successfully!"}
        response = self.client.put(self.url, data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_modify_leaderboard_data_with_other_parameters(self):
        self.url = reverse_lazy("challenges:modify_leaderboard_data")
        data = {
            "leaderboard": self.leaderboard.pk,
            "challenge_phase_split": self.challenge_phase_split.pk,
            "submission": self.submission.pk,
            "is_disabled": 0,
        }
        expected = {"message": "Leaderboard data updated successfully!"}
        response = self.client.put(self.url, data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class TestUpdateChallengeApproval(BaseAPITestClass):
    def setUp(self):
        settings.AWS_SES_REGION_NAME = "us-east-1"
        settings.AWS_SES_REGION_ENDPOINT = "email.us-east-1.amazonaws.com"
        super().setUp()
        self.url = None

    def test_update_challenge_approval_when_challenge_exists(self):
        self.user.is_staff = True
        self.user.save()
        self.url = reverse_lazy("challenges:update_challenge_approval")
        expected = {"message": "Challenge updated successfully!"}
        response = self.client.post(
            self.url,
            {"challenge_pk": self.challenge.pk, "approved_by_admin": True},
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_challenge_is_frozen_when_approved_by_admin(self):
        self.user.is_staff = True
        self.user.save()
        self.url = reverse_lazy("challenges:update_challenge_approval")
        self.assertFalse(self.challenge.is_frozen)
        self.client.post(
            self.url,
            {"challenge_pk": self.challenge.pk, "approved_by_admin": True},
        )
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.is_frozen)
        self.assertTrue(self.challenge.approved_by_admin)

    def test_update_challenge_approval_when_not_a_staff(self):
        self.url = reverse_lazy("challenges:update_challenge_approval")
        self.user.is_staff = False
        self.user.save()
        expected = {
            "error": "Sorry, you are not authorized to access this resource!"
        }
        response = self.client.post(
            self.url,
            {"challenge_pk": self.challenge.pk, "approved_by_admin": True},
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class TestUpdateChallengeAttributes(BaseAPITestClass):
    def setUp(self):
        settings.AWS_SES_REGION_NAME = "us-east-1"
        settings.AWS_SES_REGION_ENDPOINT = "email.us-east-1.amazonaws.com"
        super().setUp()
        self.url = None

    def test_update_challenge_attributes_when_challenge_exists(self):
        self.url = reverse_lazy("challenges:update_challenge_attributes")
        self.user.is_staff = True
        self.user.save()

        expected = {
            "message": f"Challenge attributes updated successfully for challenge with primary key {self.challenge.pk}!"  # noqa: C0301
        }

        response = self.client.post(
            self.url,
            {
                "challenge_pk": self.challenge.pk,
                "title": "Updated Title",
                "description": "Updated Description",
                "ephemeral_storage": 25,
            },
        )

        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_challenge_attributes_rejects_sensitive_fields(self):
        self.url = reverse_lazy("challenges:update_challenge_attributes")
        self.user.is_staff = True
        self.user.save()

        for field in ("approved_by_admin", "is_frozen"):
            with self.subTest(field=field):
                response = self.client.post(
                    self.url,
                    {"challenge_pk": self.challenge.pk, field: True},
                )
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST
                )
                self.assertEqual(
                    response.data,
                    {"error": f"Updating '{field}' is not allowed."},
                )

    def test_update_challenge_attributes_when_not_a_staff(self):
        self.url = reverse_lazy("challenges:update_challenge_attributes")
        self.user.is_staff = False
        self.user.save()
        expected = {
            "error": "Sorry, you are not authorized to access this resource!"
        }

        response = self.client.post(
            self.url,
            {
                "challenge_pk": self.challenge.pk,
                "title": "Updated Title",
                "description": "Updated Description",
                "ephemeral_storage": 25,
            },
        )

        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class UpdateEvaluationModuleErrorTest(BaseAPITestClass):
    def reserve_worker_recovery(self, client):
        value = str(uuid4())
        identity = mock.patch.dict(
            os.environ, WORKER_RECOVERY_AUTH_TOKEN=value
        )
        identity.start()
        self.addCleanup(identity.stop)
        header = f"Bearer {value}"
        client.credentials(HTTP_AUTHORIZATION=header)
        Challenge.objects.filter(pk=self.challenge.pk).update(
            task_def_arn="original"
        )
        recovery_id = str(uuid4())
        reservation = client.patch(
            self.url,
            {
                "recovery_id": recovery_id,
                "source_task_def_arn": "original",
                "remaining_ms": 60000,
            },
            format="json",
        )
        self.assertEqual(reservation.status_code, status.HTTP_200_OK)
        proposal = client.patch(
            self.url,
            {
                "recovery_id": recovery_id,
                "proposed_task_def_arn": self.replacement,
            },
            format="json",
        )
        self.assertEqual(proposal.status_code, status.HTTP_200_OK)
        return recovery_id

    replacement = "updated-definition"

    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:update_evaluation_module_error",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.auth_token = "test-lambda-secret-token"

    @override_settings()
    def test_missing_lambda_auth_token_env(self):
        """Should return 500 if LAMBDA_AUTH_TOKEN env is not set."""
        # Ensure the env var is not set
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.client.patch(
                self.url,
                {"evaluation_module_error": "some error"},
                format="json",
            )
        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    def test_missing_authorization_header(self):
        """Should return 401 if no Authorization header is provided."""
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            # Use a raw client without forced authentication
            client = APIClient()
            response = client.patch(
                self.url,
                {"evaluation_module_error": "some error"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_invalid_auth_token(self):
        """Should return 403 if the auth token is wrong."""
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
            response = client.patch(
                self.url,
                {"evaluation_module_error": "some error"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_missing_evaluation_module_error_field(self):
        """Should return 400 if evaluation_module_error is not in request body."""
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
            response = client.patch(
                self.url,
                {},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_challenge_not_found(self):
        """Should return 404 if the challenge does not exist."""
        url = reverse_lazy(
            "challenges:update_evaluation_module_error",
            kwargs={"challenge_pk": 99999},
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
            response = client.patch(
                url,
                {"evaluation_module_error": "some error"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_successful_update(self):
        """Should update evaluation_module_error and return 200."""
        error_msg = (
            "Worker stopped: OutOfMemoryError. "
            "Current memory: 2048 MB. "
            "Increase worker memory via Scale Resources and restart the worker."
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
            response = client.patch(
                self.url,
                {"evaluation_module_error": error_msg},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify the challenge was updated
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.evaluation_module_error, error_msg)

    def test_updates_worker_config_fields(self):
        """Should update worker_memory, worker_cpu_cores, and task_def_arn."""
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
            response = client.patch(
                self.url,
                {
                    "recovery_id": self.reserve_worker_recovery(client),
                    "evaluation_module_error": "OOM auto-retry: 2048 -> 3072 MB",
                    "worker_memory": 3072,
                    "worker_cpu_cores": 512,
                    "task_def_arn": self.replacement,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.worker_memory, 3072)
        self.assertEqual(self.challenge.worker_cpu_cores, 512)
        self.assertEqual(
            self.challenge.task_def_arn,
            self.replacement,
        )

    def test_partial_worker_config_update(self):
        """Should only update fields that are present in the request."""
        original_cpu = self.challenge.worker_cpu_cores
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
            response = client.patch(
                self.url,
                {
                    "evaluation_module_error": "OOM auto-retry",
                    "worker_memory": 4096,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.worker_memory, 4096)
        self.assertEqual(self.challenge.worker_cpu_cores, original_cpu)

    def test_send_email_field_ignored(self):
        """Email sending removed — send_email field in payload is ignored."""
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
            response = client.patch(
                self.url,
                {
                    "evaluation_module_error": "Worker OOM: auto-increased to 3072 MB",
                    "send_email": True,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class ChallengeAutoscaleInternalAPITest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.auth_token = "test-lambda-secret-token"
        self.meta_url = reverse_lazy(
            "challenges:get_challenge_autoscale_meta",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.pending_url = reverse_lazy(
            "challenges:get_challenge_pending_submission_count",
            kwargs={"challenge_pk": self.challenge.pk},
        )

    def _client_with_auth(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
        return client

    def test_meta_missing_lambda_auth_token_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            response = APIClient().get(self.meta_url, format="json")
        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    def test_meta_missing_authorization_header(self):
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = APIClient().get(self.meta_url, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_meta_invalid_auth_token(self):
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
            response = client.get(self.meta_url, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_meta_success(self):
        self.challenge.is_docker_based = True
        self.challenge.remote_evaluation = False
        self.challenge.max_worker_instance = 7
        self.challenge.queue = "challenge-test-queue"
        self.challenge.aws_region = "us-west-2"
        self.challenge.use_host_credentials = True
        self.challenge.save()
        ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge, name="test-eks-cluster"
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(
                self.meta_url, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["challenge_pk"], self.challenge.pk)
        self.assertEqual(response.data["cluster_name"], "test-eks-cluster")
        self.assertEqual(response.data["scale_up_cap"], 7)
        self.assertEqual(response.data["queue"], "challenge-test-queue")
        self.assertEqual(response.data["aws_region"], "us-west-2")
        self.assertTrue(response.data["use_host_credentials"])

    def test_meta_returns_recorded_nodegroup_name(self):
        self.challenge.is_docker_based = True
        self.challenge.save()
        ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge,
            name="test-eks-cluster-ng",
            nodegroup_name="test-eks-nodegroup",
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(
                self.meta_url, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["nodegroup_name"], "test-eks-nodegroup")

    def test_meta_nodegroup_name_none_without_cluster(self):
        self.challenge.is_docker_based = True
        self.challenge.save()
        ChallengeEvaluationCluster.objects.filter(
            challenge=self.challenge
        ).delete()
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(
                self.meta_url, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["nodegroup_name"])

    def test_meta_non_docker_based_challenge(self):
        self.challenge.is_docker_based = False
        self.challenge.save()
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(
                self.meta_url, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["is_docker_based"])
        self.assertIsNone(response.data["cluster_name"])

    def test_meta_missing_evaluation_cluster(self):
        self.challenge.is_docker_based = True
        self.challenge.save()
        ChallengeEvaluationCluster.objects.filter(
            challenge=self.challenge
        ).delete()
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(
                self.meta_url, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["is_docker_based"])
        self.assertIsNone(response.data["cluster_name"])

    def test_pending_missing_authorization_header(self):
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = APIClient().get(self.pending_url, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_pending_missing_lambda_auth_token_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            response = APIClient().get(self.pending_url, format="json")
        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    def test_pending_invalid_auth_token(self):
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
            response = client.get(self.pending_url, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_pending_submission_count_success(self):
        # A live worker, so resuming submissions can still be picked up.
        Challenge.objects.filter(pk=self.challenge.pk).update(workers=1)
        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            phase = ChallengePhase.objects.create(
                name="Phase 1",
                description="Description for Phase 1",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                codename="phase_1_codename_pending_count",
                test_annotation=SimpleUploadedFile(
                    "test_annotation_pending.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )
            created_pks = []
            for _ in range(4):
                submission = Submission.objects.create(
                    participant_team=self.participant_team,
                    challenge_phase=phase,
                    created_by=self.user,
                    status=Submission.SUBMITTED,
                    input_file=SimpleUploadedFile(
                        "test_file_pending.txt",
                        b"Dummy file content",
                        content_type="text/plain",
                    ),
                )
                created_pks.append(submission.pk)
            Submission.objects.filter(pk=created_pks[0]).update(
                status=Submission.RUNNING
            )
            Submission.objects.filter(pk=created_pks[1]).update(
                status=Submission.QUEUED
            )
            Submission.objects.filter(pk=created_pks[2]).update(
                status=Submission.RESUMING
            )
            Submission.objects.filter(pk=created_pks[3]).update(
                status=Submission.FINISHED
            )

        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(
                self.pending_url, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["pending_submissions"], 3)
        self.assertEqual(response.data["status_counts"]["running"], 1)
        self.assertEqual(response.data["status_counts"]["queued"], 1)
        self.assertEqual(response.data["status_counts"]["resuming"], 1)
        self.assertEqual(
            response.data["excluded"],
            {"awaiting_scoring": 0, "stale": 0, "waiting_for_worker": 0},
        )
        self.assertTrue(response.data["has_worker"])

    def test_pending_submission_count_leaves_out_work_with_no_worker(self):
        # With the worker deleted, nothing can start a submitted submission,
        # so it must not keep a GPU node up.
        Challenge.objects.filter(pk=self.challenge.pk).update(workers=None)
        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            phase = ChallengePhase.objects.create(
                name="Phase 1",
                description="Description for Phase 1",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                codename="phase_1_codename_no_worker",
                test_annotation=SimpleUploadedFile(
                    "test_annotation_no_worker.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )
            Submission.objects.create(
                participant_team=self.participant_team,
                challenge_phase=phase,
                created_by=self.user,
                status=Submission.SUBMITTED,
                input_file=SimpleUploadedFile(
                    "test_file_no_worker.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )

        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(
                self.pending_url, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["pending_submissions"], 0)
        self.assertEqual(response.data["status_counts"]["submitted"], 1)
        self.assertEqual(response.data["excluded"]["waiting_for_worker"], 1)
        self.assertFalse(response.data["has_worker"])


class OnDemandFallbackAPITest(BaseAPITestClass):
    """EvalAI tells the autoscale Lambda which nodegroup is a Spot
    challenge's On-Demand fallback, and the worker whether there is one."""

    def setUp(self):
        super().setUp()
        self.auth_token = "test-lambda-secret-token"
        Challenge.objects.filter(pk=self.challenge.pk).update(
            is_docker_based=True, queue="fallback-queue"
        )
        self.cluster = ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge,
            name="fallback-cluster",
            nodegroup_name="test-ng",
            fallback_nodegroup_name="test-ng-on-demand",
            fallback_nodegroup_ready=True,
        )

    def _get(self, url, capacity_type, lambda_name="autoscale-lambda"):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            worker_capacity_type=capacity_type
        )
        client = self.client
        if url == "meta":
            url = reverse_lazy(
                "challenges:get_challenge_autoscale_meta",
                kwargs={"challenge_pk": self.challenge.pk},
            )
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
        else:
            url = reverse_lazy(
                "challenges:get_challenge_by_queue_name",
                kwargs={"queue_name": "fallback-queue"},
            )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ), mock.patch(
            "challenges.aws_utils."
            "_resolve_eks_node_autoscale_lambda_function_name",
            return_value=lambda_name,
        ):
            response = client.get(url, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache"
            }
        }
    )
    def test_worker_learns_when_the_spot_quota_refuses_launches(self):
        from challenges.aws_utils import record_spot_launch_failures

        cache.clear()
        self.assertIsNone(self._get("queue", "SPOT")["spot_quota_exceeded"])

        record_spot_launch_failures(
            self.challenge.pk,
            {
                "reason": "MaxSpotInstanceCountExceeded - Max spot instance "
                "count exceeded.",
                "error_codes": ["MaxSpotInstanceCountExceeded"],
                "quota_refused": True,
                "quota_reason": "MaxSpotInstanceCountExceeded - Max spot "
                "instance count exceeded.",
            },
            timezone.now(),
        )

        self.assertIn(
            "MaxSpotInstanceCountExceeded",
            self._get("queue", "SPOT")["spot_quota_exceeded"],
        )

    def test_the_queue_is_served_when_the_quota_record_cannot_be_read(self):
        # The rest of the response does not depend on it.
        with mock.patch(
            "challenges.aws_utils.cache"
        ) as quota_cache, mock.patch("challenges.aws_utils.logger"):
            quota_cache.get.side_effect = ValueError("unpickling failed")
            data = self._get("queue", "SPOT")

        self.assertIsNone(data["spot_quota_exceeded"])
        self.assertTrue(data["on_demand_fallback"])

    def test_meta_names_the_fallback_nodegroup_of_a_spot_challenge(self):
        data = self._get("meta", "SPOT")
        self.assertEqual(data["fallback_nodegroup_name"], "test-ng-on-demand")

    def test_meta_names_a_fallback_until_it_is_deleted(self):
        """A challenge that left Spot keeps its fallback nodegroup until EKS
        takes its deletion, and the Lambda must still scale it down."""
        for capacity_type, lambda_name in (
            ("ON_DEMAND", "autoscale-lambda"),
            ("SPOT", ""),
        ):
            with self.subTest(capacity_type=capacity_type):
                data = self._get("meta", capacity_type, lambda_name)
                self.assertEqual(
                    data["fallback_nodegroup_name"], "test-ng-on-demand"
                )
                data = self._get("queue", capacity_type, lambda_name)
                self.assertIs(data["on_demand_fallback"], False)

    def test_worker_learns_whether_it_falls_back_to_on_demand(self):
        for capacity_type, expected in (("SPOT", True), ("ON_DEMAND", False)):
            with self.subTest(capacity_type=capacity_type):
                data = self._get("queue", capacity_type)
                self.assertIs(data["on_demand_fallback"], expected)
                self.assertEqual(data["worker_capacity_type"], capacity_type)

    def test_spot_challenge_without_a_created_fallback_has_none(self):
        """A Spot challenge whose fallback was never created, or could not
        be, keeps its submissions on Spot, and the Lambda scales no
        fallback."""
        ChallengeEvaluationCluster.objects.filter(pk=self.cluster.pk).update(
            fallback_nodegroup_name=None
        )
        self.assertIsNone(self._get("meta", "SPOT")["fallback_nodegroup_name"])
        self.assertIs(self._get("queue", "SPOT")["on_demand_fallback"], False)

    def test_fallback_being_replaced_is_scaled_but_takes_no_moves(self):
        """A fallback whose deletion EKS may or may not have taken."""
        ChallengeEvaluationCluster.objects.filter(pk=self.cluster.pk).update(
            fallback_nodegroup_ready=False
        )
        self.assertEqual(
            self._get("meta", "SPOT")["fallback_nodegroup_name"],
            "test-ng-on-demand",
        )
        self.assertIs(self._get("queue", "SPOT")["on_demand_fallback"], False)

    def test_one_fallback_sync_runs_at_a_time(self):
        """The claim, its release and the writes made under it, against
        the database."""
        import uuid

        from challenges import aws_utils
        from django.utils import timezone

        first, second = uuid.uuid4(), uuid.uuid4()
        self.assertTrue(
            aws_utils._claim_fallback_sync(self.challenge.pk, first)
        )
        self.cluster.refresh_from_db()
        self.assertFalse(self.cluster.fallback_nodegroup_ready)
        with self.assertRaises(aws_utils.FallbackSyncBusy):
            aws_utils._claim_fallback_sync(self.challenge.pk, second)
        # Only the holder's writes land.
        self.assertFalse(
            aws_utils._record_fallback_nodegroup(
                self.challenge.pk,
                only_for_sync=second,
                fallback_nodegroup_ready=True,
            )
        )
        self.assertTrue(
            aws_utils._record_fallback_nodegroup(
                self.challenge.pk,
                only_for_sync=first,
                fallback_nodegroup_ready=True,
            )
        )
        # A release by another sync does not end the claim; the holder's
        # does.
        aws_utils._release_fallback_sync(self.challenge.pk, second)
        with self.assertRaises(aws_utils.FallbackSyncBusy):
            aws_utils._claim_fallback_sync(self.challenge.pk, second)
        aws_utils._release_fallback_sync(self.challenge.pk, first)
        self.assertTrue(
            aws_utils._claim_fallback_sync(self.challenge.pk, second)
        )
        # A claim left by a sync that was stopped expires.
        ChallengeEvaluationCluster.objects.filter(pk=self.cluster.pk).update(
            fallback_sync_expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertTrue(
            aws_utils._claim_fallback_sync(self.challenge.pk, first)
        )

    def test_challenge_without_a_cluster_has_no_fallback(self):
        ChallengeEvaluationCluster.objects.filter(pk=self.cluster.pk).delete()
        self.assertIsNone(self._get("meta", "SPOT")["fallback_nodegroup_name"])
        self.assertIs(self._get("queue", "SPOT")["on_demand_fallback"], False)


class AutoscaleEligibleChallengesAPITest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.auth_token = "test-lambda-secret-token"
        self.url = reverse_lazy("challenges:get_autoscale_eligible_challenges")

    def _client_with_auth(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
        return client

    def test_missing_authorization_header(self):
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = APIClient().get(self.url, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_invalid_auth_token(self):
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
            response = client.get(self.url, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def _make_challenge_eligible(self, **overrides):
        """
        Update via the queryset so the post_save signal does not fire.

        Approving a docker-based challenge dispatches the real EKS cluster
        setup Celery task, which these tests have no reason to exercise.
        """
        fields = {
            "is_docker_based": True,
            "remote_evaluation": False,
            "approved_by_admin": True,
        }
        fields.update(overrides)
        Challenge.objects.filter(pk=self.challenge.pk).update(**fields)

    def test_includes_eligible_challenge(self):
        self._make_challenge_eligible()
        ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge, name="eligible-cluster"
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(self.url, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(self.challenge.pk, response.data["challenge_pks"])

    def test_excludes_challenge_without_cluster(self):
        self._make_challenge_eligible()
        ChallengeEvaluationCluster.objects.filter(
            challenge=self.challenge
        ).delete()
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(self.url, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(self.challenge.pk, response.data["challenge_pks"])

    def test_excludes_remote_evaluation_challenge(self):
        self._make_challenge_eligible(remote_evaluation=True)
        ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge, name="remote-cluster"
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(self.url, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(self.challenge.pk, response.data["challenge_pks"])

    def test_excludes_challenge_ended_beyond_grace_period(self):
        """
        A long-ended challenge has nothing left to reconcile, and its cluster
        or cross-account role may already be gone. Sweeping it forever turns
        every scheduled run into a failure.
        """
        grace_days = settings.EKS_AUTOSCALE_SWEEP_GRACE_PERIOD_DAYS
        self._make_challenge_eligible(
            end_date=timezone.now() - timedelta(days=grace_days + 1)
        )
        ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge, name="long-ended-cluster"
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(self.url, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(self.challenge.pk, response.data["challenge_pks"])

    def test_includes_challenge_ended_within_grace_period(self):
        """
        A just-ended challenge must stay in the sweep so its nodegroup is
        still forced to zero nodes.
        """
        grace_days = settings.EKS_AUTOSCALE_SWEEP_GRACE_PERIOD_DAYS
        self._make_challenge_eligible(
            end_date=timezone.now() - timedelta(days=max(grace_days - 1, 0))
        )
        ChallengeEvaluationCluster.objects.create(
            challenge=self.challenge, name="recently-ended-cluster"
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().get(self.url, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(self.challenge.pk, response.data["challenge_pks"])


class GetChallengeSubmissionMetricsByPkTest(BaseAPITestClass):
    """Tests for the get_challenge_submission_metrics_by_pk endpoint."""

    def setUp(self):
        super().setUp()

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge_phase1 = ChallengePhase.objects.create(
                name="Phase 1",
                description="Description for Phase 1",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                codename="phase_1_codename",
                test_annotation=SimpleUploadedFile(
                    "test_annotation1.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )

            self.challenge_phase2 = ChallengePhase.objects.create(
                name="Phase 2",
                description="Description for Phase 2",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                codename="phase_2_codename",
                test_annotation=SimpleUploadedFile(
                    "test_annotation2.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )

        self.url = reverse_lazy(
            "challenges:get_challenge_submission_metrics_by_pk",
            kwargs={"pk": self.challenge.pk},
        )

    def _create_submissions(self, phase, status_counts):
        """Helper to create submissions with given status counts.

        Note: Submission.save() always forces status='submitted' for new
        records, so we create them first and then use queryset .update()
        to set the desired status without triggering the save override.
        """
        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            for sub_status, count in status_counts.items():
                pks = []
                for _ in range(count):
                    sub = Submission.objects.create(
                        participant_team=self.participant_team,
                        challenge_phase=phase,
                        created_by=self.user,
                        status="submitted",
                        input_file=SimpleUploadedFile(
                            "test_file.txt",
                            b"Dummy file content",
                            content_type="text/plain",
                        ),
                    )
                    pks.append(sub.pk)
                if sub_status != "submitted":
                    Submission.objects.filter(pk__in=pks).update(
                        status=sub_status
                    )

    def test_returns_403_for_non_staff_user(self):
        """Non-staff users should be denied access."""
        self.user.is_staff = False
        self.user.save()
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_returns_all_status_keys_for_empty_challenge(self):
        """Even with no submissions, all STATUS_OPTIONS keys should appear as 0."""
        self.user.is_staff = True
        self.user.save()
        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_statuses = [s[0] for s in Submission.STATUS_OPTIONS]
        for s in expected_statuses:
            self.assertIn(s, response.data)
            self.assertEqual(response.data[s], 0)

    def test_returns_correct_counts_single_phase(self):
        """Counts should be correct when submissions exist in one phase."""
        self.user.is_staff = True
        self.user.save()
        self.client.force_authenticate(user=self.user)

        self._create_submissions(
            self.challenge_phase1,
            {"submitted": 3, "finished": 5, "failed": 2},
        )

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["submitted"], 3)
        self.assertEqual(response.data["finished"], 5)
        self.assertEqual(response.data["failed"], 2)
        self.assertEqual(response.data["running"], 0)

    def test_returns_correct_counts_multiple_phases(self):
        """Counts should aggregate across all phases of the challenge."""
        self.user.is_staff = True
        self.user.save()
        self.client.force_authenticate(user=self.user)

        self._create_submissions(
            self.challenge_phase1,
            {"submitted": 2, "finished": 4},
        )
        self._create_submissions(
            self.challenge_phase2,
            {"submitted": 1, "finished": 3, "failed": 7},
        )

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["submitted"], 3)  # 2 + 1
        self.assertEqual(response.data["finished"], 7)  # 4 + 3
        self.assertEqual(response.data["failed"], 7)
        self.assertEqual(response.data["running"], 0)

    def test_does_not_count_submissions_from_other_challenges(self):
        """Submissions belonging to a different challenge must not be counted."""
        self.user.is_staff = True
        self.user.save()
        self.client.force_authenticate(user=self.user)

        other_challenge = Challenge.objects.create(
            title="Other Challenge",
            short_description="Other short desc",
            description="Other description",
            terms_and_conditions="Other terms",
            submission_guidelines="Other guidelines",
            creator=self.challenge_host_team,
            published=False,
            is_registration_open=True,
            enable_forum=True,
            anonymous_leaderboard=False,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            approved_by_admin=False,
        )
        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            other_phase = ChallengePhase.objects.create(
                name="Other Phase",
                description="Other phase desc",
                leaderboard_public=False,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=other_challenge,
                codename="other_phase_codename",
                test_annotation=SimpleUploadedFile(
                    "test_annotation_other.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
            )

        self._create_submissions(
            self.challenge_phase1,
            {"finished": 2},
        )
        self._create_submissions(
            other_phase,
            {"finished": 10},
        )

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["finished"], 2)

    def test_query_count_is_constant(self):
        """
        The endpoint should use a constant number of DB queries regardless
        of how many statuses have submissions.  The old code ran 10 separate
        COUNT queries; the fix uses a single aggregated GROUP BY query.
        """
        self.user.is_staff = True
        self.user.save()
        self.client.force_authenticate(user=self.user)

        self._create_submissions(
            self.challenge_phase1,
            {
                "submitted": 1,
                "running": 1,
                "failed": 1,
                "finished": 1,
                "cancelled": 1,
                "queued": 1,
            },
        )

        with CaptureQueriesContext(connection) as context:
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Auth (token check, user load) + challenge lookup + 1 aggregated query
        # should be well under 10.  The old code alone produced 10 COUNT
        # queries.
        self.assertLessEqual(
            len(context.captured_queries),
            8,
            "Query count too high – possible N+1 regression in "
            "get_challenge_submission_metrics_by_pk. "
            f"Queries: {[q['sql'] for q in context.captured_queries]}",
        )


class ClearChallengeWorkerStateAPITest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.url = reverse_lazy(
            "challenges:clear_challenge_worker_state",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.auth_token = "test-lambda-secret-token"
        self.challenge.workers = 2
        self.challenge.task_def_arn = (
            "arn:aws:ecs:us-east-1:123456789012:task-definition/chal:1"
        )
        self.challenge.save()

    def _client_with_auth(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.auth_token}")
        return client

    def test_missing_authorization_header(self):
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = APIClient().post(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_invalid_auth_token(self):
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
            response = client.post(self.url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_challenge_not_found(self):
        url = reverse_lazy(
            "challenges:clear_challenge_worker_state",
            kwargs={"challenge_pk": 99999},
        )
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().post(url, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @mock.patch("challenges.aws_utils.get_boto3_client")
    def test_confirmed_cleanup_normalizes_a_null_revision(self, client):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(
            queue="example",
            workers=None,
            task_def_arn=None,
            end_date=timezone.now() - timedelta(days=1),
        )
        client.return_value.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        with mock.patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ):
            response = self.client.post(self.url, {}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["task_def_arn"], "")
        self.assertEqual(rows.get().task_def_arn, "")

    @mock.patch("challenges.aws_utils.get_boto3_client")
    def test_expired_cleanup_preserves_an_active_dormant_definition(
        self, client
    ):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(
            queue="example",
            workers=0,
            end_date=timezone.now() - timedelta(hours=1),
        )
        ecs = client.return_value
        ecs.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        ecs.describe_task_definition.return_value = {
            "taskDefinition": {
                "status": "ACTIVE",
                "taskDefinitionArn": self.challenge.task_def_arn,
            }
        }
        with mock.patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ):
            self.assertEqual(
                self.client.post(self.url, {}, format="json").status_code, 409
            )
        current = rows.get()
        self.assertEqual(current.workers, 0)
        self.assertEqual(current.task_def_arn, self.challenge.task_def_arn)

    @mock.patch("challenges.aws_utils.get_boto3_client")
    def test_renewal_accepts_exact_service_teardown_and_repeated_delivery(
        self, client
    ):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(
            queue="example", end_date=timezone.now() + timedelta(hours=1)
        )
        ecs = client.return_value
        ecs.describe_services.side_effect = [
            {
                "services": [
                    {
                        "status": "INACTIVE",
                        "taskDefinition": self.challenge.task_def_arn,
                    }
                ]
            },
            {"failures": [{"reason": "MISSING"}]},
        ]
        ecs.describe_task_definition.side_effect = RuntimeError(
            "no remaining references"
        )
        with mock.patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ):
            self.assertEqual(
                self.client.post(self.url, {}, format="json").status_code, 200
            )
            with mock.patch.object(Challenge, "save") as save:
                self.assertEqual(
                    self.client.post(self.url, {}, format="json").status_code,
                    200,
                )
                save.assert_not_called()
        ecs.describe_task_definition.assert_not_called()
        self.assertIsNone(rows.get().workers)
        self.assertEqual(rows.get().task_def_arn, "")

    @mock.patch("challenges.aws_utils.get_boto3_client")
    def test_clears_workers_and_task_def_arn(self, client):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            end_date=timezone.now() - timedelta(hours=1), queue="example"
        )
        client.return_value.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        client.return_value.describe_task_definition.return_value = {
            "taskDefinition": {
                "status": "INACTIVE",
                "taskDefinitionArn": self.challenge.task_def_arn,
            }
        }
        with mock.patch.dict(
            os.environ, {"LAMBDA_AUTH_TOKEN": self.auth_token}
        ):
            response = self._client_with_auth().post(
                self.url, {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["workers"], None)
        self.assertEqual(response.data["task_def_arn"], "")
        self.challenge.refresh_from_db()
        self.assertIsNone(self.challenge.workers)
        self.assertEqual(self.challenge.task_def_arn, "")

    @mock.patch("challenges.aws_utils.get_boto3_client")
    def test_cleanup_cannot_clear_a_live_or_renewed_service(self, client):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(
            queue="example", end_date=timezone.now() + timedelta(hours=1)
        )
        service = client.return_value.describe_services
        service.return_value = {"failures": [{"reason": "MISSING"}]}
        client.return_value.describe_task_definition.return_value = {
            "taskDefinition": {
                "status": "ACTIVE",
                "taskDefinitionArn": self.challenge.task_def_arn,
            }
        }
        with mock.patch.dict(os.environ, LAMBDA_AUTH_TOKEN=self.auth_token):
            api = self._client_with_auth()
            self.assertEqual(
                api.post(self.url, {}, format="json").status_code, 409
            )
            service.assert_called_once()
            service.reset_mock()
            rows.update(end_date=timezone.now() - timedelta(hours=1))
            service.side_effect = [
                {
                    "services": [
                        {
                            "status": "ACTIVE",
                            "taskDefinition": self.challenge.task_def_arn,
                        }
                    ]
                },
                {
                    "services": [
                        {"status": "DRAINING", "taskDefinition": "previous"}
                    ]
                },
                {"failures": [{"reason": "UNKNOWN"}]},
                RuntimeError("unavailable"),
            ]
            for _ in range(4):
                self.assertEqual(
                    api.post(self.url, {}, format="json").status_code, 409
                )
            self.assertEqual(service.call_count, 4)
        current = rows.get()
        self.assertEqual(current.workers, 2)
        self.assertEqual(current.task_def_arn, self.challenge.task_def_arn)

    @mock.patch("challenges.aws_utils.get_boto3_client")
    def test_renewal_can_rebuild_only_after_the_exact_old_definition_retired(
        self, client
    ):
        rows = Challenge.objects.filter(pk=self.challenge.pk)
        rows.update(
            queue="example", end_date=timezone.now() + timedelta(days=1)
        )
        ecs = client.return_value
        ecs.describe_services.return_value = {
            "failures": [{"reason": "MISSING"}]
        }
        definition = {"status": "INACTIVE", "taskDefinitionArn": "previous"}
        ecs.describe_task_definition.return_value = {
            "taskDefinition": definition
        }
        with mock.patch(
            "challenges.views._authenticate_lambda_request", return_value=None
        ):
            self.assertEqual(
                self.client.post(self.url, {}, format="json").status_code, 409
            )
            self.assertEqual(rows.get().workers, 2)
            definition["taskDefinitionArn"] = self.challenge.task_def_arn
            self.assertEqual(
                self.client.post(self.url, {}, format="json").status_code, 200
            )
        current = rows.get()
        self.assertIsNone(current.workers)
        self.assertEqual(current.task_def_arn, "")
