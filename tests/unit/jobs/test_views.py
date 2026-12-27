import collections
import json
import os
import shutil
import tempfile
from datetime import timedelta
from urllib.parse import urlsplit

import boto3
import mock
import requests
from allauth.account.models import EmailAddress
from challenges.models import (
    Challenge,
    ChallengeEvaluationCluster,
    ChallengePhase,
    ChallengePhaseSplit,
    DatasetSplit,
    Leaderboard,
    LeaderboardData,
)
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models.query import QuerySet
from django.test.utils import CaptureQueriesContext
from django.urls import reverse_lazy
from django.utils import timezone
from hosts.models import ChallengeHost, ChallengeHostTeam
from jobs.code_upload_pending import (
    ON_DEMAND_JOB_NAME_SUFFIX,
    UNKNOWN_TIME_LIMIT_MARGIN,
    get_stale_pending_submissions,
)
from jobs.models import Submission
from jobs.scoring_outbox import SCORING_PUBLISH_GRACE, queue_pending_scoring
from jobs.serializers import SubmissionSerializer
from jobs.utils import (
    reorder_submissions_comparator,
    reorder_submissions_comparator_to_key,
)
from moto import mock_s3
from participants.models import Participant, ParticipantTeam
from rest_framework import status
from rest_framework.test import APIClient, APITestCase


class SubmissionAPIFixtures(APITestCase):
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

        self.user1 = User.objects.create(
            username="someuser1",
            email="user1@test.com",
            password="secret_password1",
        )

        EmailAddress.objects.create(
            user=self.user1,
            email="user1@test.com",
            primary=True,
            verified=True,
        )

        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Test Challenge Host Team", created_by=self.user
        )

        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.host_participant_team = ParticipantTeam.objects.create(
            team_name="Host Participant Team for Challenge",
            created_by=self.user,
        )

        self.host_participant = Participant.objects.create(
            user=self.user,
            status=Participant.SELF,
            team=self.host_participant_team,
        )

        self.participant_team = ParticipantTeam.objects.create(
            team_name="Participant Team for Challenge", created_by=self.user1
        )

        self.participant = Participant.objects.create(
            user=self.user1,
            status=Participant.SELF,
            team=self.participant_team,
        )

        self.challenge = Challenge.objects.create(
            title="Test Challenge",
            description="Description for test challenge",
            terms_and_conditions="Terms and conditions for test challenge",
            submission_guidelines="Submission guidelines for test challenge",
            creator=self.challenge_host_team,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            published=False,
            enable_forum=True,
            anonymous_leaderboard=False,
        )

        self.leaderboard_schema = {
            "labels": ["score", "test-score"],
            "default_order_by": "score",
        }
        self.leaderboard = Leaderboard.objects.create(
            schema=self.leaderboard_schema
        )

        self.private_leaderboard = Leaderboard.objects.create(
            schema=self.leaderboard_schema
        )

        self.challenge.participant_teams.add(self.host_participant_team)

        try:
            os.makedirs("/tmp/evalai")
        except OSError:
            pass

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            self.challenge_phase = ChallengePhase.objects.create(
                name="Challenge Phase",
                description="Description for Challenge Phase",
                leaderboard_public=False,
                max_submissions_per_day=10,
                max_submissions_per_month=20,
                max_submissions=100,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                codename="Phase Code name",
                max_concurrent_submissions_allowed=5,
            )

            self.private_challenge_phase = ChallengePhase.objects.create(
                name="Private Challenge Phase",
                description="Description for Private Challenge Phase",
                leaderboard_public=False,
                max_submissions_per_day=10,
                max_submissions=100,
                is_public=False,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                codename="Private Phase Code name",
            )

            self.challenge_phase_restricted_to_one_submission = ChallengePhase.objects.create(
                name="Restrict One Public Submission Challenge Phase",
                description="Description for Restrict One Public Submission Challenge Phase",
                leaderboard_public=False,
                max_submissions_per_day=10,
                max_submissions_per_month=20,
                max_submissions=100,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=self.challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                codename="Restrict One Public Submission Phase Code name",
                max_concurrent_submissions_allowed=5,
                is_restricted_to_select_one_submission=True,
            )

        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.client.force_authenticate(user=self.user1)

        self.input_file = SimpleUploadedFile(
            "dummy_input.txt", b"file_content", content_type="text/plain"
        )

        self.rl_submission_file = SimpleUploadedFile(
            "submission.json", b'{"submitted_image_uri": "evalai-repo.com"}'
        )

    def tearDown(self):
        shutil.rmtree("/tmp/evalai")


class BaseAPITestClass(SubmissionAPIFixtures):
    def test_challenge_submission_when_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.delete()

        expected = {"error": "Challenge does not exist"}

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_challenge_submission_when_challenge_is_not_active(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.end_date = timezone.now() - timedelta(days=1)
        self.challenge.save()

        expected = {"error": "Challenge is not active"}

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_challenge_submission_when_challenge_submissions_are_paused(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.is_submission_paused = True
        self.challenge.save()

        expected = {
            "error": "Submissions are currently paused for this challenge. Please try again later."
        }

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    @mock.patch(
        "jobs.views.download_file_and_publish_submission_message.apply_async"
    )
    @mock.patch("jobs.views.is_url_valid", return_value=True)
    def test_challenge_submission_file_url_not_queued_when_challenge_paused(
        self, mock_is_url_valid, mock_delay
    ):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.is_submission_paused = True
        self.challenge.save()
        expected = {
            "error": "Submissions are currently paused for this challenge. Please try again later."
        }
        response = self.client.post(
            self.url,
            {
                "status": "submitting",
                "file_url": "http://example.com/submission.bin",
                "method_name": "test",
                "method_description": "desc",
                "project_url": "http://project.example.com",
                "publication_url": "http://pub.example.com",
            },
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        mock_delay.assert_not_called()

        self.challenge.is_submission_paused = False
        self.challenge.save()

    def test_challenge_submission_when_phase_submissions_are_paused(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.is_submission_paused = True
        self.challenge_phase.save()

        expected = {
            "error": "Submissions are currently paused for this challenge phase. Please try again later."
        }

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_challenge_submission_inactive_phase_errors_before_challenge_paused(
        self,
    ):
        """Phase activity is checked before submission pause (same as multipart APIs)."""
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )
        self.challenge_phase.end_date = timezone.now() - timedelta(days=1)
        self.challenge_phase.save()
        self.challenge.is_submission_paused = True
        self.challenge.save()
        expected = {
            "error": "Sorry, cannot accept submissions since challenge phase is not active"
        }
        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(response.data, expected)

    def test_challenge_submission_when_phase_submissions_unpaused(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.is_submission_paused = True
        self.challenge_phase.save()
        self.challenge_phase.is_submission_paused = False
        self.challenge_phase.save()

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        # Should not be rejected with 406 for paused submissions
        self.assertNotEqual(
            response.status_code, status.HTTP_406_NOT_ACCEPTABLE
        )

    def test_challenge_submission_when_challenge_phase_does_not_exist(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.delete()

        expected = {"error": "Challenge Phase does not exist"}

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_challenge_submission_when_challenge_phase_is_not_public(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.is_public = False
        self.challenge_phase.save()
        expected = {
            "error": "Sorry, cannot accept submissions since challenge phase is not public"
        }

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_challenge_submission_when_user_does_not_exist_in_allowed_emails(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.allowed_email_ids = ["abc@test.com"]
        self.challenge_phase.save()
        expected = {
            "error": "Sorry, you are not allowed to participate in this challenge phase"
        }
        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_challenge_submission_when_user_exist_in_allowed_emails(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.allowed_email_ids = [
            "abc@test.com",
            "user1@test.com",
        ]
        self.challenge_phase.save()
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_challenge_submission_when_user_does_not_exist_in_allowed_emails_and_is_host(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.allowed_email_ids = ["abc@test.com"]
        self.challenge_phase.save()
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_challenge_submission_when_challenge_phase_is_private_and_user_is_host(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.is_public = False
        self.challenge_phase.save()
        self.client.force_authenticate(user=self.user)

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_challenge_submission_when_challenge_phase_is_private_and_user_is_not_host(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.is_public = False
        self.challenge_phase.save()
        expected = {
            "error": "Sorry, cannot accept submissions since challenge phase is not public"
        }

        self.client.force_authenticate(user=self.user1)

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_challenge_submission_when_participant_team_is_none(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.participant_team.delete()

        expected = {"error": "You haven't participated in the challenge"}

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_challenge_submission_when_participant_team_hasnt_participated_in_challenge(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        # Note that we haven't added the self.participant_team to Challenge
        expected = {"error": "You haven't participated in the challenge"}

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_challenge_submission_when_status_is_not_correct(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()

        expected = {"status": ['"XYZ" is not a valid choice.']}

        response = self.client.post(
            self.url,
            {"status": "XYZ", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_challenge_submission_for_successful_submission(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @mock.patch("jobs.views.ensure_workers_for_submission")
    def test_challenge_submission_calls_ensure_workers_for_participant(
        self, mock_ensure_workers
    ):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_ensure_workers.assert_called_once_with(self.challenge)

    def test_challenge_submission_when_maximum_limit_exceeded(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )
        actual_maxinmum_submissions = self.challenge_phase.max_submissions
        self.challenge_phase.max_submissions = 0
        self.challenge_phase.save()
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.input_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.challenge_phase.max_submissions = actual_maxinmum_submissions
        self.challenge_phase.save()

    def test_challenge_submission_for_docker_based_challenges(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.is_docker_based = True
        self.challenge.save()

        response = self.client.post(
            self.url,
            {"status": "submitting", "input_file": self.rl_submission_file},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_challenge_submission_when_file_url_is_none(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()

        expected = {"error": "The file URL is missing!"}

        response = self.client.post(
            self.url, {"status": "submitting"}, format="multipart"
        )
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @mock.patch(
        "jobs.views.download_file_and_publish_submission_message.apply_async"
    )
    @mock.patch("jobs.views.is_url_valid")
    def test_only_approved_file_urls_enter_the_queue(self, validate, enqueue):
        self.client.force_authenticate(user=self.user1)
        self.challenge.participant_teams.add(self.participant_team)
        url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )
        data = {
            "status": "submitting",
            "file_url": "https://files.example.org/entry.zip",
        }
        validate.return_value = False
        self.assertEqual(self.client.post(url, data).status_code, 400)
        enqueue.assert_not_called()
        validate.return_value = True
        self.assertEqual(self.client.post(url, data).status_code, 200)
        enqueue.assert_called_once()
        kwargs = enqueue.call_args.kwargs
        self.assertEqual(kwargs["args"][0]["file_url"], data["file_url"])
        self.assertNotIn(data["file_url"], kwargs["argsrepr"])


class GetChallengeSubmissionTest(BaseAPITestClass):
    def setUp(self):
        super(GetChallengeSubmissionTest, self).setUp()
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
            is_flagged=True,
        )

    def test_challenge_submission_when_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge.delete()

        expected = {"error": "Challenge does not exist"}

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_challenge_submission_when_challenge_phase_does_not_exist(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.challenge_phase.delete()

        expected = {"error": "Challenge Phase does not exist"}

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_challenge_submission_when_participant_team_is_none(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        self.participant_team.delete()

        expected = {"error": "You haven't participated in the challenge"}

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_challenge_submission_when_participant_team_hasnt_participated_in_challenge(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )

        # Note that we haven't added the self.participant_team to Challenge
        expected = {"error": "You haven't participated in the challenge"}

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_get_challenge_submissions(self):
        self.url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )
        expected = [
            {
                "id": self.submission.id,
                "participant_team": self.submission.participant_team.pk,
                "participant_team_name": self.submission.participant_team.team_name,
                "execution_time": self.submission.execution_time,
                "challenge_phase": self.submission.challenge_phase.pk,
                "created_by": self.submission.created_by.pk,
                "status": self.submission.status,
                "input_file": "http://testserver%s"
                % (self.submission.input_file.url),
                "submission_input_file": None,
                "method_name": self.submission.method_name,
                "method_description": self.submission.method_description,
                "project_url": self.submission.project_url,
                "publication_url": self.submission.publication_url,
                "stdout_file": None,
                "stderr_file": None,
                "submission_result_file": None,
                "started_at": self.submission.started_at,
                "completed_at": self.submission.completed_at,
                "submitted_at": "{0}{1}".format(
                    self.submission.submitted_at.isoformat(), "Z"
                ).replace("+00:00", ""),
                "rerun_resumed_at": self.submission.rerun_resumed_at,
                "is_public": self.submission.is_public,
                "is_flagged": self.submission.is_flagged,
                "ignore_submission": False,
                "when_made_public": self.submission.when_made_public,
                "is_baseline": self.submission.is_baseline,
                "job_name": self.submission.job_name,
                "submission_metadata": None,
                "is_verified_by_host": False,
                "endpoint_url": None,
                "endpoint_model": "",
            }
        ]
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["results"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def _add_submissions(self, count):
        """Add submissions with mixed statuses and distinct times."""
        statuses = ["finished", "submitted", "running", "failed", "queued"]
        Submission.objects.bulk_create(
            Submission(
                participant_team=self.participant_team,
                challenge_phase=self.challenge_phase,
                created_by=self.challenge_host_team.created_by,
                status=statuses[i % len(statuses)],
            )
            for i in range(count)
        )
        start = timezone.now() - timedelta(days=1)
        for i, pk in enumerate(
            Submission.objects.order_by("pk").values_list("pk", flat=True)
        ):
            Submission.objects.filter(pk=pk).update(
                submitted_at=start + timedelta(minutes=(i * 37) % 1000)
            )

    def test_get_challenge_submissions_keeps_the_order_across_pages(self):
        self.challenge.participant_teams.add(self.participant_team)
        page_size = settings.REST_FRAMEWORK["PAGE_SIZE"]
        self._add_submissions(page_size + 5)

        # The order the view produced when it sorted the full rows
        expected = [
            s.pk
            for s in sorted(
                Submission.objects.filter(
                    participant_team=self.participant_team,
                    challenge_phase=self.challenge_phase,
                    ignore_submission=False,
                ).order_by("-submitted_at"),
                key=reorder_submissions_comparator_to_key(
                    reorder_submissions_comparator
                ),
            )
        ]

        page_1 = self.client.get(self.url, {"page": 1})
        page_2 = self.client.get(self.url, {"page": 2})

        self.assertEqual(page_1.status_code, status.HTTP_200_OK)
        self.assertEqual(page_1.data["count"], len(expected))
        received = [s["id"] for s in page_1.data["results"]] + [
            s["id"] for s in page_2.data["results"]
        ]
        self.assertEqual(received, expected)

    def test_get_challenge_submissions_reads_one_page_of_full_rows(self):
        self.challenge.participant_teams.add(self.participant_team)

        def get_with_queries():
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.url, {})
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return [q["sql"] for q in queries]

        page_size = settings.REST_FRAMEWORK["PAGE_SIZE"]
        few = get_with_queries()
        self._add_submissions(page_size + 5)
        many = get_with_queries()

        # The number of queries doesn't grow with the team's submissions
        self.assertEqual(len(many), len(few))
        submission_queries = [
            sql for sql in many if 'FROM "submission"' in sql
        ]
        # The challenge is read once, never joined onto each submission row
        for sql in submission_queries:
            self.assertNotIn('"challenge"."description"', sql)
        # Ranking reads only the columns the comparator uses, for every
        # submission of the team
        (ranking,) = [
            sql
            for sql in submission_queries
            if '"submission"."ignore_submission" = false' in sql
        ]
        columns = ranking[len("SELECT ") : ranking.index(" FROM ")]
        self.assertEqual(
            {column.strip() for column in columns.split(",")},
            {
                '"submission"."id"',
                '"submission"."status"',
                '"submission"."submitted_at"',
            },
        )
        # Full rows are read for one page only
        (full_rows,) = [
            sql
            for sql in submission_queries
            if '"submission"."id" IN (' in sql
        ]
        ids = full_rows.split('"submission"."id" IN (')[1].split(")")[0]
        self.assertEqual(len(ids.split(",")), page_size)

    def test_get_challenge_submissions_shows_the_status_it_ranked_by(self):
        self.challenge.participant_teams.add(self.participant_team)
        newer = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
        )
        # Saving a new submission resets its status, so set it afterwards
        Submission.objects.filter(pk=newer.pk).update(
            status="running",
            submitted_at=self.submission.submitted_at + timedelta(minutes=1),
        )
        # Submissions in progress are listed oldest first
        before = self.client.get(self.url, {})
        self.assertEqual(
            [(s["id"], s["status"]) for s in before.data["results"]],
            [(self.submission.pk, "submitted"), (newer.pk, "running")],
        )

        in_bulk = QuerySet.in_bulk

        def finish_older_then_read(queryset, *args, **kwargs):
            # The worker finishes the older submission between the view's
            # ranking read and its read of the page's full rows.
            Submission.objects.filter(pk=self.submission.pk).update(
                status="finished"
            )
            return in_bulk(queryset, *args, **kwargs)

        with mock.patch.object(
            QuerySet,
            "in_bulk",
            autospec=True,
            side_effect=finish_older_then_read,
        ):
            response = self.client.get(self.url, {})

        # Listed by the status it was ranked by; the next request shows
        # the finished status, in the place that status gives it.
        self.assertEqual(
            [(s["id"], s["status"]) for s in response.data["results"]],
            [(self.submission.pk, "submitted"), (newer.pk, "running")],
        )


class GetRemainingSubmissionTest(BaseAPITestClass):
    def setUp(self):
        super(GetRemainingSubmissionTest, self).setUp()
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={
                "challenge_phase_id": self.challenge_phase.pk,
                "challenge_id": self.challenge.pk,
            },
        )

        self.submission1 = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
        )

        self.submission2 = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
        )

        self.submission3 = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
        )

    def test_get_remaining_submission_when_challenge_does_not_exist(self):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk + 1},
        )
        expected = {
            "detail": "Challenge {} does not exist".format(
                self.challenge.pk + 1
            )
        }

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_remaining_submission_when_participant_team_hasnt_participated_in_challenge(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        expected = {"error": "You haven't participated in the challenge"}

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_get_remaining_submission_when_submission_made_three_days_back(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.submission3.status = "cancelled"
        self.submission3.save()
        self.submission2.status = "failed"
        self.submission2.save()
        self.submission1.submitted_at = timezone.now() - timedelta(days=3)
        self.submission1.save()
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()

        monthly_count = (
            0
            if self.submission1.submitted_at.month != timezone.now().month
            else 1
        )
        remaining_monthly_submissions = (
            self.challenge_phase.max_submissions_per_month - monthly_count
        )

        expected = {
            "remaining_submissions_today_count": 10,
            "remaining_submissions_this_month_count": remaining_monthly_submissions,
            "remaining_submissions_count": 99,
        }

        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_remaining_submission_when_submission_made_one_month_back(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "remaining_submissions_today_count": 10,
            "remaining_submissions_this_month_count": 20,
            "remaining_submissions_count": 99,
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        self.submission1.submitted_at = timezone.now() - timedelta(days=32)
        self.submission1.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_remaining_submission_when_submission_is_done(self):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()
        expected = {
            "remaining_submissions_today_count": 9,
            "remaining_submissions_this_month_count": 19,
            "remaining_submissions_count": 99,
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def get_remaining_submission_time_when_max_limit_is_exhausted(self):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions", 1)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "message": "You have exhausted maximum submission limit!",
            "submission_limit_exceeded": True,
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def get_remaining_submission_time_when_monthly_limit_is_exhausted(self):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_month", 1)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "message": "You have exhausted this month's submission limit!"
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(
            response.data["phases"][0]["limits"]["message"],
            expected["message"],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def get_remaining_submission_time_when_both_monthly_and_daily_limit_is_exhausted(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_month", 1)
        setattr(self.challenge_phase, "max_submissions_per_day", 1)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "message": "Both daily and monthly submission limits are exhausted!"
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(
            response.data["phases"][0]["limits"]["message"],
            expected["message"],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_remaining_submission_time_when_daily_limit_is_exhausted(self):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_day", 1)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {"message": "You have exhausted today's submission limit!"}

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(
            response.data["phases"][0]["limits"]["message"],
            expected["message"],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_remaining_submissions_when_todays_is_greater_than_monthly_and_total(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_day", 20)
        setattr(self.challenge_phase, "max_submissions_per_month", 10)
        setattr(self.challenge_phase, "max_submissions", 15)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "remaining_submissions_today_count": 9,
            "remaining_submissions_this_month_count": 9,
            "remaining_submissions_count": 14,
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_remaining_submissions_when_total_less_than_monthly(self):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_day", 5)
        setattr(self.challenge_phase, "max_submissions_per_month", 20)
        setattr(self.challenge_phase, "max_submissions", 15)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "remaining_submissions_today_count": 4,
            "remaining_submissions_this_month_count": 14,
            "remaining_submissions_count": 14,
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_remaining_submission_when_total_less_than_monthly_and_monthly_equal_daily(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_day", 20)
        setattr(self.challenge_phase, "max_submissions_per_month", 20)
        setattr(self.challenge_phase, "max_submissions", 15)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "remaining_submissions_today_count": 14,
            "remaining_submissions_this_month_count": 14,
            "remaining_submissions_count": 14,
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_remaining_submission_when_total_less_than_monthly_and_monthly_less_than_daily(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_day", 30)
        setattr(self.challenge_phase, "max_submissions_per_month", 20)
        setattr(self.challenge_phase, "max_submissions", 15)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "remaining_submissions_today_count": 14,
            "remaining_submissions_this_month_count": 14,
            "remaining_submissions_count": 14,
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_remaining_submissions_when_monthly_remaining_less_than_todays(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_day", 15)
        setattr(self.challenge_phase, "max_submissions_per_month", 13)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        expected = {
            "remaining_submissions_today_count": 12,
            "remaining_submissions_this_month_count": 12,
            "remaining_submissions_count": 99,
        }

        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_submissions_from_other_challenge_not_counted(self):
        """
        Submissions made to a different challenge's phase must not affect
        remaining-submission counts for the current challenge.

        This is the key correctness guard for the optimised submission_filter
        that no longer includes submissions__challenge_phase__challenge. The
        LEFT JOIN on submission.challenge_phase_id already scopes rows to the
        phases of the queried challenge; this test confirms that isolation.
        """
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()

        with self.settings(MEDIA_ROOT="/tmp/evalai"):
            other_challenge = Challenge.objects.create(
                title="Other Challenge",
                description="Another challenge",
                terms_and_conditions="Terms",
                submission_guidelines="Guidelines",
                creator=self.challenge_host_team,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                published=False,
                enable_forum=True,
                anonymous_leaderboard=False,
            )
            other_phase = ChallengePhase.objects.create(
                name="Other Phase",
                description="Phase in other challenge",
                leaderboard_public=False,
                max_submissions_per_day=10,
                max_submissions_per_month=20,
                max_submissions=100,
                is_public=True,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=1),
                challenge=other_challenge,
                test_annotation=SimpleUploadedFile(
                    "test_sample_file.txt",
                    b"Dummy file content",
                    content_type="text/plain",
                ),
                codename="Other Phase Codename",
            )

        other_challenge.participant_teams.add(self.participant_team)
        other_challenge.save()
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()

        Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=other_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=other_phase.test_annotation,
            method_name="Other Challenge Submission",
            method_description="Should not affect counts for self.challenge",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
        )

        # Only submission1 (status=submitted) counts for self.challenge_phase.
        # The submission above belongs to other_phase and must not be counted.
        expected = {
            "remaining_submissions_today_count": 9,
            "remaining_submissions_this_month_count": 19,
            "remaining_submissions_count": 99,
        }

        response = self.client.get(self.url, {})
        self.assertEqual(response.data["phases"][0]["limits"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_all_phases_remaining(self):
        self.maxDiff = None
        self.url = reverse_lazy(
            "jobs:get_remaining_submissions",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        setattr(self.challenge_phase, "max_submissions_per_day", 15)
        setattr(self.challenge_phase, "max_submissions_per_month", 13)
        self.challenge_phase.save()
        self.submission3.status = "cancelled"
        self.submission2.status = "failed"
        self.submission3.save()
        self.submission2.save()
        expected = {
            "participant_team": self.participant_team.team_name,
            "participant_team_id": self.participant_team.id,
            "phases": [
                {
                    "id": self.challenge_phase.id,
                    "name": self.challenge_phase.name,
                    "slug": self.challenge_phase.slug,
                    "start_date": "{0}{1}".format(
                        self.challenge_phase.start_date.isoformat(), "Z"
                    ).replace("+00:00", ""),
                    "end_date": "{0}{1}".format(
                        self.challenge_phase.end_date.isoformat(), "Z"
                    ).replace("+00:00", ""),
                    "limits": {
                        "remaining_submissions_today_count": 12,
                        "remaining_submissions_this_month_count": 12,
                        "remaining_submissions_count": 99,
                    },
                },
                {
                    "id": self.challenge_phase_restricted_to_one_submission.id,
                    "name": self.challenge_phase_restricted_to_one_submission.name,
                    "slug": self.challenge_phase_restricted_to_one_submission.slug,
                    "start_date": "{0}{1}".format(
                        self.challenge_phase_restricted_to_one_submission.start_date.isoformat(),
                        "Z",
                    ).replace("+00:00", ""),
                    "end_date": "{0}{1}".format(
                        self.challenge_phase_restricted_to_one_submission.end_date.isoformat(),
                        "Z",
                    ).replace("+00:00", ""),
                    "limits": {
                        "remaining_submissions_today_count": 10,
                        "remaining_submissions_this_month_count": 20,
                        "remaining_submissions_count": 100,
                    },
                },
            ],
        }
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.save()
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class ChangeSubmissionDataAndVisibilityTest(BaseAPITestClass):
    def setUp(self):
        super(ChangeSubmissionDataAndVisibilityTest, self).setUp()

        self.submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
            is_flagged=True,
            when_made_public=timezone.now(),
        )

        self.private_submission = Submission.objects.create(
            participant_team=self.host_participant_team,
            challenge_phase=self.private_challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
            is_flagged=True,
            when_made_public=timezone.now(),
        )

        self.host_participant_team_submission = Submission.objects.create(
            participant_team=self.host_participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
            is_flagged=True,
            when_made_public=timezone.now(),
        )

        self.submission_restricted_to_one_for_leaderboard = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase_restricted_to_one_submission,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
            is_flagged=True,
            when_made_public=timezone.now(),
        )

        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )

    def test_change_submission_data_and_visibility_when_challenge_does_not_exist(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk + 10,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )

        expected = {
            "detail": "Challenge {} does not exist".format(
                self.challenge.pk + 10
            )
        }

        response = self.client.patch(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_change_submission_data_and_visibility_when_challenge_phase_does_not_exist(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk + 10,
                "submission_pk": self.submission.pk,
            },
        )

        expected = {
            "detail": "ChallengePhase {} does not exist".format(
                self.challenge_phase.pk + 10
            )
        }

        response = self.client.patch(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_change_submission_data_and_visibility_when_challenge_is_not_active(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )
        self.data = {"method_name": "Updated Method Name"}
        self.challenge.end_date = timezone.now() - timedelta(days=1)
        self.challenge.save()

        expected = {"error": "Challenge is not active"}
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_change_submission_data_and_visibility_when_challenge_is_not_public(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )

        self.challenge_phase.is_public = False
        self.challenge_phase.save()
        self.data = {"method_name": "Updated Method Name"}

        expected = {
            "error": "Sorry, cannot accept submissions since challenge phase is not public"
        }

        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_change_submission_data_and_visibility_when_participant_team_is_none(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )

        self.participant_team.delete()

        expected = {"error": "You haven't participated in the challenge"}
        self.data = {"method_name": "Updated Method Name"}

        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_change_submission_data_and_visibility_when_participant_team_hasnt_participated_in_challenge(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )

        # Note that we haven't added the self.participant_team to Challenge
        expected = {"error": "You haven't participated in the challenge"}
        self.data = {"method_name": "Updated Method Name"}

        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_change_submission_data_and_visibility_when_submission_exist(self):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )
        self.data = {"method_name": "Updated Method Name"}
        expected = {
            "id": self.submission.id,
            "participant_team": self.submission.participant_team.pk,
            "participant_team_name": self.submission.participant_team.team_name,
            "execution_time": self.submission.execution_time,
            "challenge_phase": self.submission.challenge_phase.pk,
            "created_by": self.submission.created_by.pk,
            "status": self.submission.status,
            "input_file": "http://testserver%s"
            % (self.submission.input_file.url),
            "submission_input_file": None,
            "method_name": self.data["method_name"],
            "method_description": self.submission.method_description,
            "project_url": self.submission.project_url,
            "publication_url": self.submission.publication_url,
            "stdout_file": None,
            "stderr_file": None,
            "submission_result_file": None,
            "started_at": self.submission.started_at,
            "completed_at": self.submission.completed_at,
            "submitted_at": "{0}{1}".format(
                self.submission.submitted_at.isoformat(), "Z"
            ).replace("+00:00", ""),
            "rerun_resumed_at": self.submission.rerun_resumed_at,
            "is_public": self.submission.is_public,
            "is_flagged": self.submission.is_flagged,
            "ignore_submission": False,
            "when_made_public": "{0}{1}".format(
                self.submission.when_made_public.isoformat(), "Z"
            ).replace("+00:00", ""),
            "is_baseline": self.submission.is_baseline,
            "job_name": self.submission.job_name,
            "submission_metadata": None,
            "is_verified_by_host": False,
            "endpoint_url": None,
            "endpoint_model": "",
        }
        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_change_submission_data_and_visibility_when_challenge_phase_is_private_and_user_is_host(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.private_challenge_phase.pk,
                "submission_pk": self.private_submission.pk,
            },
        )
        self.data = {"method_name": "Updated Method Name"}

        expected = {
            "id": self.private_submission.id,
            "participant_team": self.private_submission.participant_team.pk,
            "participant_team_name": self.private_submission.participant_team.team_name,
            "execution_time": self.private_submission.execution_time,
            "challenge_phase": self.private_submission.challenge_phase.pk,
            "created_by": self.private_submission.created_by.pk,
            "status": self.private_submission.status,
            "input_file": "http://testserver%s"
            % (self.private_submission.input_file.url),
            "submission_input_file": None,
            "method_name": self.data["method_name"],
            "method_description": self.private_submission.method_description,
            "project_url": self.private_submission.project_url,
            "publication_url": self.private_submission.publication_url,
            "stdout_file": None,
            "stderr_file": None,
            "environment_log_file": None,
            "submission_result_file": None,
            "started_at": self.submission.started_at,
            "completed_at": self.submission.completed_at,
            "submitted_at": "{0}{1}".format(
                self.private_submission.submitted_at.isoformat(), "Z"
            ).replace("+00:00", ""),
            "rerun_resumed_at": self.private_submission.rerun_resumed_at,
            "is_public": self.private_submission.is_public,
            "is_flagged": self.private_submission.is_flagged,
            "ignore_submission": False,
            "when_made_public": "{0}{1}".format(
                self.private_submission.when_made_public.isoformat(), "Z"
            ).replace("+00:00", ""),
            "is_baseline": self.submission.is_baseline,
            "job_name": self.submission.job_name,
            "submission_metadata": None,
            "is_verified_by_host": False,
            "endpoint_url": None,
            "endpoint_model": "",
        }

        self.client.force_authenticate(user=self.user)

        self.challenge.participant_teams.add(self.host_participant_team)
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_change_submission_data_and_visibility_when_is_public_is_true(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )
        self.data = {"is_public": True}
        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_change_submission_data_and_visibility_when_is_public_is_false(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )
        self.data = {"is_public": False}
        expected = {
            "id": self.submission.id,
            "participant_team": self.submission.participant_team.pk,
            "participant_team_name": self.submission.participant_team.team_name,
            "execution_time": self.submission.execution_time,
            "challenge_phase": self.submission.challenge_phase.pk,
            "created_by": self.submission.created_by.pk,
            "status": self.submission.status,
            "input_file": "http://testserver%s"
            % (self.submission.input_file.url),
            "submission_input_file": None,
            "method_name": self.submission.method_name,
            "method_description": self.submission.method_description,
            "project_url": self.submission.project_url,
            "publication_url": self.submission.publication_url,
            "stdout_file": None,
            "stderr_file": None,
            "submission_result_file": None,
            "started_at": self.submission.started_at,
            "completed_at": self.submission.completed_at,
            "submitted_at": "{0}{1}".format(
                self.submission.submitted_at.isoformat(), "Z"
            ).replace("+00:00", ""),
            "rerun_resumed_at": self.submission.rerun_resumed_at,
            "is_public": self.data["is_public"],
            "is_flagged": self.submission.is_flagged,
            "ignore_submission": False,
            "when_made_public": "{0}{1}".format(
                self.submission.when_made_public.isoformat(), "Z"
            ).replace("+00:00", ""),
            "is_baseline": self.submission.is_baseline,
            "job_name": self.submission.job_name,
            "submission_metadata": None,
            "is_verified_by_host": False,
            "endpoint_url": None,
            "endpoint_model": "",
        }
        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_change_submission_data_and_visibility_when_is_restricted_to_select_one_submission_true(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase_restricted_to_one_submission.pk,
                "submission_pk": self.submission_restricted_to_one_for_leaderboard.pk,
            },
        )
        self.data = {"is_public": True}
        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def other_candidate(self, *, public=False, team=None):
        return Submission.objects.create(
            participant_team=team or self.participant_team,
            challenge_phase=self.challenge_phase_restricted_to_one_submission,
            created_by=self.user1,
            input_file=self.challenge_phase.test_annotation,
            is_public=public,
        )

    def metadata_url(self, submission):
        return reverse_lazy(
            "jobs:update_submission_meta",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "submission_pk": submission.pk,
            },
        )

    def test_inactive_team_members_cannot_edit_or_publish(self):
        self.challenge.participant_teams.add(self.participant_team)
        candidate = self.other_candidate()
        for membership in (Participant.PENDING, Participant.DENIED):
            self.participant.status = membership
            self.participant.save(update_fields=["status"])
            response = self.edit_candidate(candidate, {"is_public": True})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                self.client.patch(
                    self.metadata_url(candidate), {"method_name": "new"}
                ).status_code,
                404,
            )
        candidate.refresh_from_db()
        self.assertFalse(candidate.is_public)
        self.assertNotEqual(candidate.method_name, "new")

    def test_restricted_async_submissions_start_private(self):
        serializer = SubmissionSerializer(
            data={
                "input_file": SimpleUploadedFile("input.txt", b"test"),
                "status": Submission.SUBMITTED,
                "is_baseline": True,
                "is_verified_by_host": True,
            },
            context={
                "participant_team": self.participant_team,
                "challenge_phase": self.challenge_phase_restricted_to_one_submission,
                "request": mock.Mock(method="POST", user=self.user1),
            },
        )
        serializer.is_valid(raise_exception=True)
        candidate = serializer.save()
        self.assertFalse(candidate.is_public)
        self.assertFalse(candidate.is_baseline)
        self.assertFalse(candidate.is_verified_by_host)

    def test_metadata_actions_do_not_replace_the_selection(self):
        self.challenge.participant_teams.add(self.participant_team)
        candidate = self.other_candidate()
        url = self.metadata_url(candidate)
        for data in (
            {"is_public": True},
            {"status": Submission.FINISHED},
            {"is_baseline": True},
            {"is_verified_by_host": True},
        ):
            with self.subTest(fields=list(data)):
                self.assertEqual(self.client.patch(url, data).status_code, 400)
        self.assertEqual(
            self.client.patch(url, {"method_name": "new"}).status_code, 200
        )
        self.assertEqual(
            self.client.patch(
                url, {"status": Submission.CANCELLED}
            ).status_code,
            200,
        )
        candidate.refresh_from_db()
        self.assertFalse(candidate.is_public)
        self.assertFalse(candidate.is_baseline)
        self.assertFalse(candidate.is_verified_by_host)
        self.assertEqual(candidate.method_name, "new")
        self.assertEqual(candidate.status, Submission.CANCELLED)
        self.client.force_authenticate(user=self.challenge_host.user)
        self.assertEqual(
            self.client.patch(url, {"is_public": True}).status_code, 400
        )
        self.assertEqual(
            self.client.patch(url, {"is_verified_by_host": True}).status_code,
            200,
        )
        candidate.refresh_from_db()
        self.assertTrue(candidate.is_verified_by_host)
        self.assertFalse(candidate.is_public)

    def test_metadata_cannot_cross_team_or_challenge_boundaries(self):
        self.challenge.participant_teams.add(self.participant_team)
        other = self.host_participant_team_submission
        self.assertEqual(
            self.client.patch(
                self.metadata_url(other), {"status": Submission.CANCELLED}
            ).status_code,
            404,
        )
        self.client.force_authenticate(user=self.challenge_host.user)
        another = Challenge.objects.get(pk=self.challenge.pk)
        another.pk = None
        another.title = "Separate challenge"
        another.queue = "separate-queue"
        another.save()
        url = reverse_lazy(
            "jobs:update_submission_meta",
            kwargs={"challenge_pk": another.pk, "submission_pk": other.pk},
        )
        self.assertEqual(
            self.client.patch(url, {"is_verified_by_host": True}).status_code,
            404,
        )
        other.refresh_from_db()
        self.assertFalse(other.is_verified_by_host)
        self.assertEqual(other.status, Submission.SUBMITTED)

    def test_delete_only_ignores_the_submission(self):
        candidate = self.other_candidate()
        url = reverse_lazy(
            "jobs:get_submission_by_pk", kwargs={"submission_id": candidate.pk}
        )
        response = self.client.delete(url, {"is_public": True}, format="json")
        self.assertEqual(response.status_code, 200)
        candidate.refresh_from_db()
        self.assertTrue(candidate.ignore_submission)
        self.assertFalse(candidate.is_public)

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    def test_restricted_multipart_input_waits_for_explicit_selection(
        self, presign, workers
    ):
        self.challenge.participant_teams.add(self.participant_team)
        self.client.force_authenticate(user=self.challenge_host.user)
        phase = self.challenge_phase_restricted_to_one_submission
        phase.leaderboard_public = True
        phase.save(update_fields=["leaderboard_public"])
        presign.return_value = {"upload_id": "pending", "presigned_urls": []}
        url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": phase.pk},
        )
        response = self.client.post(
            url,
            {
                "file_name": "ready.txt",
                "num_file_chunks": 1,
                "is_public": "true",
                "status": "submitting",
            },
        )
        self.assertEqual(response.status_code, 201)
        submission = Submission.objects.get(pk=response.data["submission_pk"])
        self.assertFalse(submission.is_public)
        self.assertFalse(response.data["is_public"])
        self.assertIn("private", response.data["visibility_message"])
        self.assertIn(
            "before the challenge closes", response.data["visibility_message"]
        )
        self.assertNotIn(
            "After evaluation", response.data["visibility_message"]
        )
        self.assertIsNone(submission.when_made_public)

    def edit_candidate(self, candidate, data, form="json"):
        self.challenge.participant_teams.add(self.participant_team)
        url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": candidate.challenge_phase_id,
                "submission_pk": candidate.pk,
            },
        )
        return self.client.patch(url, data, format=form)

    def test_rejected_selection_preserves_the_existing_public_submission(self):
        original = self.submission_restricted_to_one_for_leaderboard
        candidate = self.other_candidate()
        response = self.edit_candidate(
            candidate, {"is_public": True, "project_url": "x" * 1001}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("project_url", response.data)
        original.refresh_from_db()
        candidate.refresh_from_db()
        self.assertTrue(original.is_public)
        self.assertFalse(candidate.is_public)
        self.assertIsNone(candidate.when_made_public)

    def test_selection_normalizes_booleans_and_repairs_duplicate_selections(
        self,
    ):
        old = self.other_candidate(public=True)
        unrelated = self.other_candidate(
            public=True, team=self.host_participant_team
        )
        candidate = self.other_candidate()
        response = self.edit_candidate(
            candidate, {"is_public": "true"}, "multipart"
        )
        self.assertEqual(response.status_code, 200)
        candidate.refresh_from_db()
        self.assertTrue(candidate.is_public)
        self.assertIsNotNone(candidate.when_made_public)
        for previous in (
            old,
            self.submission_restricted_to_one_for_leaderboard,
        ):
            previous.refresh_from_db()
            self.assertFalse(previous.is_public)
        for other in (unrelated, self.submission):
            other.refresh_from_db()
            self.assertTrue(other.is_public)

        selected_at = candidate.when_made_public
        again = self.edit_candidate(candidate, {"is_public": True})
        self.assertEqual(again.status_code, 200)
        candidate.refresh_from_db()
        self.assertEqual(candidate.when_made_public, selected_at)

    def test_metadata_and_private_updates_leave_the_public_selection_alone(
        self,
    ):
        candidate = self.other_candidate()
        for data in ({"method_name": "revised"}, {"is_public": "false"}):
            self.assertEqual(
                self.edit_candidate(candidate, data).status_code, 200
            )
        candidate.refresh_from_db()
        self.assertEqual(candidate.method_name, "revised")
        self.assertFalse(candidate.is_public)
        self.assertIsNone(candidate.when_made_public)
        original = self.submission_restricted_to_one_for_leaderboard
        original.refresh_from_db()
        self.assertTrue(original.is_public)

    def test_selection_cannot_edit_server_owned_fields_or_clear_a_baseline(
        self,
    ):
        candidate = self.other_candidate()
        for data in (
            {"when_made_public": "2020-01-01T00:00:00Z"},
            {"is_baseline": False},
            {"participant_team": self.host_participant_team.pk},
        ):
            response = self.edit_candidate(
                candidate, {"is_public": True, **data}
            )
            self.assertEqual(response.status_code, 400)
        candidate.refresh_from_db()
        self.assertFalse(candidate.is_public)
        self.assertEqual(
            candidate.participant_team_id, self.participant_team.pk
        )

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.sender.get_or_create_sqs_queue")
    def test_new_upload_always_starts_on_the_initial_attempt(
        self, queue, ensure
    ):
        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.post(
            reverse_lazy(
                "jobs:challenge_submission",
                kwargs={
                    "challenge_id": self.challenge.pk,
                    "challenge_phase_id": self.challenge_phase.pk,
                },
            ),
            {
                "status": "submitting",
                "input_file": SimpleUploadedFile("file.txt", b"data"),
                "rerun_resumed_at": timezone.now().isoformat(),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        sent = queue.return_value.send_message
        sent.assert_called_once()
        message = json.loads(sent.call_args.kwargs["MessageBody"])
        saved = Submission.objects.get(pk=message["submission_pk"])
        self.assertIsNone(saved.rerun_resumed_at)
        self.assertEqual(saved.evaluation_attempt, 0)
        self.assertEqual(
            message["evaluation_attempt"], saved.evaluation_attempt
        )

    @mock.patch("jobs.views.publish_submission_message")
    @mock.patch("jobs.views.ensure_workers_for_submission")
    def test_restricted_upload_needs_an_explicit_selection(
        self, ensure, publish
    ):
        phase = self.challenge_phase_restricted_to_one_submission
        phase.leaderboard_public = True
        phase.is_submission_public = True
        phase.save()
        self.challenge.participant_teams.add(self.participant_team)
        original = self.submission_restricted_to_one_for_leaderboard
        response = self.client.post(
            reverse_lazy(
                "jobs:challenge_submission",
                kwargs={
                    "challenge_id": self.challenge.pk,
                    "challenge_phase_id": phase.pk,
                },
            ),
            {
                "status": "submitting",
                "input_file": SimpleUploadedFile("file.txt", b"data"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.data["is_public"])
        self.assertIsNone(response.data["when_made_public"])
        original.refresh_from_db()
        self.assertTrue(original.is_public)
        publish.assert_called_once()

    @mock.patch("jobs.sender.send_slack_notification")
    @mock.patch("jobs.sender.get_or_create_sqs_queue")
    @mock.patch("jobs.views.ensure_workers_for_submission")
    def test_direct_selection_is_visible_before_notification(
        self, ensure, queue, notify
    ):
        phase = self.challenge_phase_restricted_to_one_submission
        phase.leaderboard_public = True
        phase.save()
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge.slack_webhook_url = "https://notify.example.invalid/"
        self.challenge.save(update_fields=["slack_webhook_url"])
        url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": phase.pk,
            },
        )
        previous = self.submission_restricted_to_one_for_leaderboard
        seen = []

        def record(_, payload):
            queue.return_value.send_message.assert_called_once()
            previous.refresh_from_db()
            seen.append(previous.is_public)

        notify.side_effect = record
        response = self.client.post(
            url,
            {
                "status": "submitting",
                "is_public": "true",
                "input_file": SimpleUploadedFile("data.txt", b"data"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(seen, [False])
        self.assertTrue(response.data["is_public"])

    @mock.patch("jobs.views.publish_submission_message")
    @mock.patch("jobs.views.ensure_workers_for_submission")
    def test_worker_progress_recovers_a_choice_after_interrupted_dispatch(
        self, ensure, publish
    ):
        from jobs.tasks import queue_pending_scoring_messages

        phase = self.challenge_phase_restricted_to_one_submission
        phase.leaderboard_public = True
        phase.save()
        self.challenge.participant_teams.add(self.participant_team)
        original = self.submission_restricted_to_one_for_leaderboard
        url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": phase.pk,
            },
        )
        publish.side_effect = RuntimeError("interrupted after send")
        with self.assertRaisesRegex(RuntimeError, "interrupted after send"):
            self.client.post(
                url,
                {
                    "status": "submitting",
                    "is_public": "true",
                    "input_file": SimpleUploadedFile("choice.txt", b"data"),
                },
                format="multipart",
            )
        queued = Submission.objects.get(
            pk=publish.call_args[0][0]["submission_pk"]
        )
        queue_pending_scoring_messages()
        original.refresh_from_db()
        queued.refresh_from_db()
        self.assertTrue(original.is_public)
        self.assertFalse(queued.is_public)
        Submission.objects.filter(pk=queued.pk).update(
            status=Submission.RUNNING
        )
        queue_pending_scoring_messages()
        original.refresh_from_db()
        queued.refresh_from_db()
        self.assertFalse(original.is_public)
        self.assertTrue(queued.is_public)
        self.assertIsNotNone(queued.when_made_public)
        queue_pending_scoring_messages()
        self.assertEqual(
            Submission.objects.get(pk=queued.pk).when_made_public,
            queued.when_made_public,
        )

    @mock.patch("jobs.views.publish_submission_message")
    @mock.patch("jobs.views.ensure_workers_for_submission")
    def test_direct_upload_waits_for_dispatch_before_replacing_a_selection(
        self, ensure, publish
    ):
        phase = self.challenge_phase_restricted_to_one_submission
        phase.leaderboard_public = True
        phase.save()
        self.challenge.participant_teams.add(self.participant_team)
        original = self.submission_restricted_to_one_for_leaderboard
        url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": phase.pk,
            },
        )
        publish.side_effect = RuntimeError("queue unavailable")
        with self.assertRaisesRegex(RuntimeError, "queue unavailable"):
            self.client.post(
                url,
                {
                    "status": "submitting",
                    "is_public": "true",
                    "input_file": SimpleUploadedFile("file.txt", b"data"),
                },
                format="multipart",
            )
        original.refresh_from_db()
        self.assertTrue(original.is_public)
        self.assertEqual(
            list(
                Submission.objects.filter(
                    challenge_phase=phase,
                    participant_team=self.participant_team,
                    is_public=True,
                ).values_list("pk", flat=True)
            ),
            [original.pk],
        )

    @mock.patch("jobs.views.publish_submission_message")
    @mock.patch("jobs.views.ensure_workers_for_submission")
    def test_restricted_upload_only_replaces_the_selection_on_success(
        self, ensure, publish
    ):
        phase = self.challenge_phase_restricted_to_one_submission
        phase.leaderboard_public = True
        phase.save()
        self.challenge.participant_teams.add(self.participant_team)
        original = self.submission_restricted_to_one_for_leaderboard
        url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": phase.pk,
            },
        )
        for public, method, expected in (
            ("true", "x" * 1001, 406),
            ("invalid", "test", 406),
            ("true", "test", 201),
        ):
            response = self.client.post(
                url,
                {
                    "status": "submitting",
                    "input_file": SimpleUploadedFile("file.txt", b"data"),
                    "is_public": public,
                    "method_name": method,
                },
                format="multipart",
            )
            self.assertEqual(
                response.status_code, expected, list(response.data)
            )
            original.refresh_from_db()
            self.assertEqual(original.is_public, expected != 201)
        publish.assert_called_once()
        self.assertTrue(response.data["is_public"])
        self.assertIsNotNone(response.data["when_made_public"])

    def test_toggle_baseline_when_user_is_not_a_host(self):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )
        self.data = {"is_baseline": True}
        self.challenge.save()
        self.client.force_authenticate(user=self.user1)
        expected = {
            "error": "Sorry, you are not authorized to make this request"
        }
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_toggle_baseline_when_user_is_host(self):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.host_participant_team_submission.pk,
            },
        )
        self.data = {"is_baseline": True}
        self.challenge.save()
        self.client.force_authenticate(user=self.user)
        expected = {
            "id": self.host_participant_team_submission.id,
            "participant_team": self.host_participant_team_submission.participant_team.pk,
            "participant_team_name": self.host_participant_team_submission.participant_team.team_name,
            "execution_time": self.host_participant_team_submission.execution_time,
            "challenge_phase": self.host_participant_team_submission.challenge_phase.pk,
            "created_by": self.host_participant_team_submission.created_by.pk,
            "status": self.host_participant_team_submission.status,
            "input_file": "http://testserver%s"
            % (self.host_participant_team_submission.input_file.url),
            "submission_input_file": None,
            "method_name": self.host_participant_team_submission.method_name,
            "method_description": self.host_participant_team_submission.method_description,
            "project_url": self.host_participant_team_submission.project_url,
            "publication_url": self.host_participant_team_submission.publication_url,
            "stdout_file": None,
            "stderr_file": None,
            "environment_log_file": None,
            "submission_result_file": None,
            "started_at": self.host_participant_team_submission.started_at,
            "completed_at": self.host_participant_team_submission.completed_at,
            "submitted_at": "{0}{1}".format(
                self.host_participant_team_submission.submitted_at.isoformat(),
                "Z",
            ).replace("+00:00", ""),
            "rerun_resumed_at": self.host_participant_team_submission.rerun_resumed_at,
            "is_public": self.host_participant_team_submission.is_public,
            "is_flagged": self.host_participant_team_submission.is_flagged,
            "ignore_submission": False,
            "when_made_public": "{0}{1}".format(
                self.host_participant_team_submission.when_made_public.isoformat(),
                "Z",
            ).replace("+00:00", ""),
            "is_baseline": True,
            "job_name": self.host_participant_team_submission.job_name,
            "submission_metadata": None,
            "is_verified_by_host": False,
            "endpoint_url": None,
            "endpoint_model": "",
        }
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_change_submission_data_and_visibility_when_submission_doesnt_exist(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:change_submission_data_and_visibility",
            kwargs={
                "challenge_pk": self.challenge.pk,
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            },
        )

        expected = {"error": "Submission does not exist"}
        self.data = {"method_name": "Updated Method Name"}
        self.submission.delete()
        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_get_submission_by_pk_when_submission_doesnt_exist(self):
        self.url = reverse_lazy(
            "jobs:get_submission_by_pk",
            kwargs={"submission_id": self.submission.id + 5},
        )

        expected = {
            "error": "Submission {} does not exist".format(
                self.submission.id + 5
            )
        }

        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.get(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_submission_by_pk_when_user_created_the_submission(self):
        self.url = reverse_lazy(
            "jobs:get_submission_by_pk",
            kwargs={"submission_id": self.submission.id},
        )
        expected = {
            "id": self.submission.id,
            "participant_team": self.submission.participant_team.pk,
            "participant_team_name": self.submission.participant_team.team_name,
            "execution_time": self.submission.execution_time,
            "challenge_phase": self.submission.challenge_phase.pk,
            "created_by": self.submission.created_by.pk,
            "status": self.submission.status,
            "input_file": "http://testserver%s"
            % (self.submission.input_file.url),
            "submission_input_file": None,
            "method_name": self.submission.method_name,
            "method_description": self.submission.method_description,
            "project_url": self.submission.project_url,
            "publication_url": self.submission.publication_url,
            "stdout_file": None,
            "stderr_file": None,
            "environment_log_file": None,
            "submission_result_file": None,
            "started_at": self.submission.started_at,
            "completed_at": self.submission.completed_at,
            "submitted_at": "{0}{1}".format(
                self.submission.submitted_at.isoformat(), "Z"
            ).replace("+00:00", ""),
            "rerun_resumed_at": self.submission.rerun_resumed_at,
            "is_public": self.submission.is_public,
            "is_flagged": self.submission.is_flagged,
            "ignore_submission": False,
            "when_made_public": "{0}{1}".format(
                self.submission.when_made_public.isoformat(), "Z"
            ).replace("+00:00", ""),
            "is_baseline": self.submission.is_baseline,
            "job_name": self.submission.job_name,
            "submission_metadata": None,
            "is_verified_by_host": False,
            "endpoint_url": None,
            "endpoint_model": "",
        }

        self.client.force_authenticate(user=self.submission.created_by)

        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.get(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_submission_by_pk_when_user_is_challenge_host(self):
        self.url = reverse_lazy(
            "jobs:get_submission_by_pk",
            kwargs={"submission_id": self.submission.id},
        )
        expected = {
            "id": self.submission.id,
            "participant_team": self.submission.participant_team.pk,
            "participant_team_name": self.submission.participant_team.team_name,
            "execution_time": self.submission.execution_time,
            "challenge_phase": self.submission.challenge_phase.pk,
            "created_by": self.submission.created_by.pk,
            "status": self.submission.status,
            "input_file": "http://testserver%s"
            % (self.submission.input_file.url),
            "submission_input_file": None,
            "method_name": self.submission.method_name,
            "method_description": self.submission.method_description,
            "project_url": self.submission.project_url,
            "publication_url": self.submission.publication_url,
            "stdout_file": None,
            "stderr_file": None,
            "environment_log_file": None,
            "submission_result_file": None,
            "started_at": self.submission.started_at,
            "completed_at": self.submission.completed_at,
            "submitted_at": "{0}{1}".format(
                self.submission.submitted_at.isoformat(), "Z"
            ).replace("+00:00", ""),
            "rerun_resumed_at": self.submission.rerun_resumed_at,
            "is_public": self.submission.is_public,
            "is_flagged": self.submission.is_flagged,
            "ignore_submission": False,
            "when_made_public": "{0}{1}".format(
                self.submission.when_made_public.isoformat(), "Z"
            ).replace("+00:00", ""),
            "is_baseline": self.submission.is_baseline,
            "job_name": self.submission.job_name,
            "submission_metadata": None,
            "is_verified_by_host": False,
            "endpoint_url": None,
            "endpoint_model": "",
        }

        self.client.force_authenticate(user=self.user)

        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.get(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_inactive_host_cannot_read_or_ignore_another_users_submission(
        self,
    ):
        member = ChallengeHost.objects.create(
            user=self.user1,
            team_name=self.challenge_host_team,
            status=ChallengeHost.DENIED,
            permissions=ChallengeHost.ADMIN,
        )
        url = reverse_lazy(
            "jobs:get_submission_by_pk",
            kwargs={"submission_id": self.submission.pk},
        )
        self.client.force_authenticate(user=member.user)
        for method in (self.client.get, self.client.delete):
            with self.subTest(method=method.__name__):
                response = method(url)
                self.assertEqual(
                    response.status_code, status.HTTP_401_UNAUTHORIZED
                )
        self.submission.refresh_from_db()
        self.assertFalse(self.submission.ignore_submission)

    def test_inactive_host_can_read_own_submission_without_host_logs(self):
        self.challenge_host.status = ChallengeHost.PENDING
        self.challenge_host.save()
        self.client.force_authenticate(user=self.submission.created_by)
        url = reverse_lazy(
            "jobs:get_submission_by_pk",
            kwargs={"submission_id": self.submission.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("environment_log_file", response.data)

    def test_get_submission_by_pk_when_user_is_neither_challenge_host_nor_submission_owner(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:get_submission_by_pk",
            kwargs={"submission_id": self.submission.id},
        )

        expected = {
            "error": "Sorry, you are not authorized to access this submission."
        }

        self.challenge.participant_teams.add(self.participant_team)
        response = self.client.get(self.url)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class SubmissionDownloadTest(SubmissionAPIFixtures):
    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        settings_override = self.settings(MEDIA_ROOT=media.name)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        super().setUp()
        self.download_url = reverse_lazy(
            "jobs:get_signed_url_for_submission_related_file"
        )
        for name in ("example.txt", "metadata.json"):
            default_storage.save(
                f"submission_files/{name}", SimpleUploadedFile(name, b"{}")
            )
        self.submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.user1,
            status=Submission.FINISHED,
            input_file="submission_files/example.txt",
            environment_log_file="submission_files/environment.txt",
            stdout_file="submission_files/out.txt",
            submission_metadata_file="submission_files/metadata.json",
            is_public=True,
        )
        self.url = reverse_lazy(
            "jobs:get_submission_by_pk",
            kwargs={"submission_id": self.submission.pk},
        )

    def test_worker_metadata_does_not_contain_download_grants(self):
        data = SubmissionSerializer(self.submission).data
        self.assertIsNone(data["input_file"])
        self.assertIsNone(data["stdout_file"])
        self.assertNotIn("environment_log_file", data)
        self.assertEqual(data["id"], self.submission.pk)

    def test_remote_worker_opts_in_to_private_files_after_upgrade(self):
        self.challenge.remote_evaluation = True
        self.challenge.save()
        self.client.force_authenticate(user=self.user)
        old = self.client.get(self.url)
        self.assertEqual(old.status_code, 200)
        self.assertIsNone(old.data["input_file"])
        self.assertIsNone(old.data["stdout_file"])
        current = self.client.get(self.url, HTTP_X_EVALAI_WORKER_FILES="1")
        self.assertEqual(current.status_code, 200)
        self.assertEqual(current.data["evaluation_attempt"], 0)
        self.assertNotIn("evaluation_attempt", old.data)
        self.assertTrue(current.data["input_file"].endswith("example.txt"))
        self.assertEqual(current["Cache-Control"], "private, no-store")
        self.client.force_authenticate(user=self.user1)
        self.assertTrue(self.client.get(self.url).data["input_file"])

    @mock.patch("jobs.views.get_or_create_sqs_queue")
    def test_legacy_remote_worker_cannot_take_a_job(self, queue):
        self.challenge.remote_evaluation = True
        self.challenge.queue = "private-files-test"
        self.challenge.save()
        self.client.force_authenticate(user=self.user)
        url = reverse_lazy(
            "jobs:get_submission_message_from_queue",
            kwargs={"queue_name": self.challenge.queue},
        )
        self.assertEqual(self.client.get(url).status_code, 409)
        queue.assert_not_called()
        queue.return_value.receive_messages.return_value = []
        self.assertEqual(
            self.client.get(url, HTTP_X_EVALAI_WORKER_FILES="1").status_code,
            200,
        )
        queue.return_value.receive_messages.assert_called_once()

    @mock.patch("jobs.views.get_or_create_sqs_queue")
    def test_remote_code_upload_polls_without_download_grants(self, queue):
        self.challenge.remote_evaluation = True
        self.challenge.queue = "code-upload"
        self.challenge.save()
        url = reverse_lazy(
            "jobs:get_submission_message_from_queue",
            kwargs={"queue_name": self.challenge.queue},
        )
        headers = {"HTTP_X_EVALAI_WORKER": "code-upload"}
        self.client.force_authenticate(user=self.user)
        self.assertEqual(self.client.get(url, **headers).status_code, 409)
        self.challenge.is_docker_based = True
        self.challenge.is_static_dataset_code_upload = True
        self.challenge.save()
        self.client.force_authenticate(user=self.user1)
        self.assertEqual(self.client.get(url, **headers).status_code, 401)
        queue.assert_not_called()
        self.client.force_authenticate(user=self.user)
        queue.return_value.receive_messages.return_value = []
        self.assertEqual(self.client.get(url, **headers).status_code, 200)
        queue.return_value.receive_messages.assert_called_once()
        before = self.client.get(self.url, **headers)
        self.assertFalse(before.data["awaiting_scoring"])
        self.submission.submission_input_file = "example.txt"
        self.submission.status = Submission.RUNNING
        self.submission.save()
        after = self.client.get(self.url, **headers)
        self.assertTrue(after.data["awaiting_scoring"])
        self.assertIsNone(after.data["submission_input_file"])
        self.assertIsNone(after.data["input_file"])
        self.assertNotIn("evaluation_attempt", after.data)
        self.client.force_authenticate(user=self.user1)
        self.assertNotIn(
            "awaiting_scoring", self.client.get(self.url, **headers).data
        )

    def test_legacy_diagnostic_clients_must_request_filtered_delivery(self):
        self.client.force_authenticate(user=self.user1)
        self.submission.stdout_file.save(
            "out.txt", SimpleUploadedFile("out.txt", b"result")
        )
        query = {
            "bucket": "test-bucket",
            "key": "media/" + self.submission.stdout_file.name,
        }
        with self.settings(AWS_STORAGE_BUCKET_NAME="test-bucket"):
            legacy = self.client.get(self.download_url, query)
            self.assertEqual(legacy.status_code, 406)
            self.assertNotIn("signed_url", legacy.data)
            filtered = self.client.get(
                self.download_url, {**query, "delivery": "filtered"}
            )
            self.assertEqual(filtered.status_code, 200)
            self.assertEqual(filtered.data["log"], "result")
            self.assertNotIn("signed_url", filtered.data)

    def test_invalid_or_unreadable_logs_never_return_raw_data(self):
        self.client.force_authenticate(user=self.user)
        for raw in (b"\x00", b"\xff", b"a" * (1024 * 1024 + 1)):
            self.submission.stdout_file.save(
                "out.txt", SimpleUploadedFile("out.txt", raw)
            )
            link = self.client.get(self.url).data["stdout_file"]
            response = self.client.get(link)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(raw, response.content)

    def test_log_download_rechecks_verified_email_and_account_status(self):
        self.submission.stdout_file.save(
            "out.txt", SimpleUploadedFile("out.txt", b"Output")
        )
        self.client.force_authenticate(user=self.user1)
        link = self.client.get(self.url).data["stdout_file"]
        email = EmailAddress.objects.filter(user=self.user1)
        email.update(verified=False)
        self.assertEqual(self.client.get(link).status_code, 403)
        email.update(verified=True)
        self.user1.is_active = False
        self.user1.save()
        self.assertEqual(self.client.get(link).status_code, 404)

    def test_user_sees_filtered_log_after_membership_and_file_checks(self):
        raw = b"Example output\nEXAMPLE_SETTING=oldvalue\n"
        self.submission.stdout_file.save(
            "out.txt", SimpleUploadedFile("out.txt", raw)
        )
        self.client.force_authenticate(user=self.user1)
        data = self.client.get(self.url).data
        self.assertNotIn("environment_log_file", data)
        self.assertTrue(data["input_file"].endswith("example.txt"))
        link = data["stdout_file"]
        self.assertNotIn(self.submission.stdout_file.name, link)
        self.assertNotIn("ticket", link)
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(link).status_code, 401)
        self.client.force_authenticate(user=self.user1)
        response = self.client.get(link)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content, b"Example output\n[REDACTED]\n")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        with self.submission.stdout_file.open("rb") as original:
            self.assertEqual(original.read(), raw)
        self.challenge_phase.disable_logs = True
        self.challenge_phase.save()
        self.assertEqual(
            self.client.get(link).status_code, status.HTTP_404_NOT_FOUND
        )
        self.client.force_authenticate(user=self.user1)
        self.assertIsNone(self.client.get(self.url).data["stdout_file"])

    def test_host_log_authorization_ends_when_host_leaves(self):
        self.submission.environment_log_file.save(
            "env.txt", SimpleUploadedFile("env.txt", b"Output")
        )
        self.client.force_authenticate(user=self.user)
        link = self.client.get(self.url).data["environment_log_file"]
        self.assertEqual(urlsplit(link).netloc, "testserver")
        self.assertEqual(self.client.get(link).content, b"Output")
        self.challenge_host.delete()
        self.assertEqual(
            self.client.get(link).status_code, status.HTTP_404_NOT_FOUND
        )

    def test_browser_gets_only_the_filtered_text_and_no_download_grant(self):
        self.client.force_authenticate(user=self.user)
        self.submission.stdout_file.save(
            "out.txt",
            SimpleUploadedFile("out.txt", b"Message\nEXAMPLE=private\n"),
        )
        data = self.client.get(
            self.download_url,
            {
                "submission": self.submission.pk,
                "field": "stdout_file",
            },
        )
        self.assertEqual(data.data["log"], "Message\n[REDACTED]\n")
        self.assertNotIn("signed_url", data.data)
        self.assertIn("no-store", data["Cache-Control"])

    def test_public_scores_do_not_grant_file_access(self):
        self.client.force_authenticate(user=self.user)
        metadata = self.client.get(
            self.download_url,
            {
                "submission": self.submission.pk,
                "field": "submission_metadata_file",
            },
        )
        self.assertEqual(metadata.status_code, 200)
        self.assertTrue(metadata.data["signed_url"].endswith("metadata.json"))
        self.challenge_host.status = ChallengeHost.PENDING
        self.challenge_host.save()
        self.client.force_authenticate(user=self.user)
        query = {"submission": self.submission.pk, "field": "input_file"}
        self.assertEqual(
            self.client.get(self.download_url, query).status_code, 404
        )
        teammate = Participant.objects.create(
            user=self.user,
            team=self.participant_team,
            status=Participant.PENDING,
        )
        self.assertEqual(
            self.client.get(self.download_url, query).status_code, 404
        )
        teammate.status = Participant.ACCEPTED
        teammate.save()
        response = self.client.get(self.download_url, query)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertTrue(response.data["signed_url"].endswith("example.txt"))
        for field in (
            "environment_log_file",
            "submission_metadata_file",
            "status",
        ):
            query["field"] = field
            self.assertEqual(
                self.client.get(self.download_url, query).status_code, 404
            )

    def test_deleted_files_are_reported_instead_of_linked(self):
        self.client.force_authenticate(user=self.user1)
        self.submission.input_file.storage.delete(
            "submission_files/example.txt"
        )
        # setUp never stored the log that this submission refers to.
        for field in ("input_file", "stdout_file"):
            with self.subTest(field=field):
                response = self.client.get(
                    self.download_url,
                    {"submission": self.submission.pk, "field": field},
                )
                self.assertEqual(response.status_code, status.HTTP_410_GONE)
                self.assertEqual(
                    response.data,
                    {"error": "This file is no longer available."},
                )
                self.assertIn("no-store", response["Cache-Control"])

    def test_only_people_with_access_learn_that_a_file_was_deleted(self):
        self.submission.input_file.storage.delete(
            "submission_files/example.txt"
        )
        self.challenge_host.delete()
        self.client.force_authenticate(user=self.user)
        response = self.client.get(
            self.download_url,
            {"submission": self.submission.pk, "field": "input_file"},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_legacy_download_references_must_match_a_stored_file(self):
        self.client.force_authenticate(user=self.user1)
        self.submission.input_file.save(
            "in.txt", SimpleUploadedFile("in.txt", b"Input")
        )
        key = "media/" + self.submission.input_file.name
        with self.settings(AWS_STORAGE_BUCKET_NAME="test-bucket"):
            for bucket, name, expected in (
                ("test-bucket", key, 200),
                ("test-bucket", key + ".old", 404),
                ("other-bucket", key, 404),
            ):
                response = self.client.get(
                    self.download_url, {"bucket": bucket, "key": name}
                )
                self.assertEqual(response.status_code, expected)


class ChallengeLeaderboardTest(BaseAPITestClass):
    def setUp(self):
        super(ChallengeLeaderboardTest, self).setUp()

        self.dataset_split = DatasetSplit.objects.create(
            name="Split 1", codename="split1"
        )

        self.challenge_phase_split = ChallengePhaseSplit.objects.create(
            challenge_phase=self.challenge_phase,
            dataset_split=self.dataset_split,
            leaderboard=self.leaderboard,
            visibility=ChallengePhaseSplit.PUBLIC,
        )

        self.private_challenge_phase_split = (
            ChallengePhaseSplit.objects.create(
                challenge_phase=self.private_challenge_phase,
                dataset_split=self.dataset_split,
                leaderboard=self.private_leaderboard,
                visibility=ChallengePhaseSplit.HOST,
            )
        )

        self.submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.user1,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
        )

        self.submission_2 = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.user1,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=False,
        )

        self.private_submission = Submission.objects.create(
            participant_team=self.host_participant_team,
            challenge_phase=self.private_challenge_phase,
            created_by=self.user1,
            status="submitted",
            input_file=self.private_challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
        )

        self.host_participant_team_submission = Submission.objects.create(
            participant_team=self.host_participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
            when_made_public=timezone.now(),
        )

        self.host_participant_team_submission_2 = Submission.objects.create(
            participant_team=self.host_participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
            when_made_public=timezone.now(),
        )

        self.submission.is_public = True
        self.submission.status = Submission.FINISHED
        self.submission.save()

        self.submission_2.is_public = False
        self.submission_2.status = Submission.FINISHED
        self.submission_2.save()

        self.private_submission.is_public = False
        self.private_submission.status = Submission.FINISHED
        self.private_submission.save()

        self.host_participant_team_submission.is_public = True
        self.host_participant_team_submission.status = Submission.FINISHED
        self.host_participant_team_submission.save()

        self.host_participant_team_submission_2.is_public = True
        self.host_participant_team_submission_2.status = Submission.FINISHED
        self.host_participant_team_submission_2.save()

        self.result_json = {"score": 50.0, "test-score": 75.0}

        self.result_json_2 = {"score": 10.0, "test-score": 20.0}

        self.result_json_host_participant_team = {
            "score": 52.0,
            "test-score": 80.0,
        }

        self.result_json_host_participant_team_2 = {
            "score": 20.0,
            "test-score": 60.0,
        }

        self.expected_results = [
            self.result_json["score"],
            self.result_json["test-score"],
        ]

        self.expected_results_host_participant_team = [
            self.result_json_host_participant_team["score"],
            self.result_json_host_participant_team["test-score"],
        ]

        self.expected_results_host_participant_team_2 = [
            self.result_json_host_participant_team_2["score"],
            self.result_json_host_participant_team_2["test-score"],
        ]

        self.filtering_score = self.result_json[
            self.leaderboard.schema["default_order_by"]
        ]

        self.filtering_score_host_participant_team = (
            self.result_json_host_participant_team[
                self.leaderboard.schema["default_order_by"]
            ]
        )

        self.filtering_score_host_participant_team_2 = (
            self.result_json_host_participant_team_2[
                self.leaderboard.schema["default_order_by"]
            ]
        )

        self.leaderboard_data = LeaderboardData.objects.create(
            challenge_phase_split=self.challenge_phase_split,
            submission=self.submission,
            leaderboard=self.leaderboard,
            result=self.result_json,
        )

        self.leaderboard_data_2 = LeaderboardData.objects.create(
            challenge_phase_split=self.challenge_phase_split,
            submission=self.submission,
            leaderboard=self.leaderboard,
            result=self.result_json_2,
        )

        self.private_leaderboard_data = LeaderboardData.objects.create(
            challenge_phase_split=self.private_challenge_phase_split,
            submission=self.private_submission,
            leaderboard=self.leaderboard,
            result=self.result_json,
        )

        self.host_participant_leaderboard_data = (
            LeaderboardData.objects.create(
                challenge_phase_split=self.challenge_phase_split,
                submission=self.host_participant_team_submission,
                leaderboard=self.leaderboard,
                result=self.result_json_host_participant_team,
            )
        )

        self.host_participant_leaderboard_data_2 = (
            LeaderboardData.objects.create(
                challenge_phase_split=self.challenge_phase_split,
                submission=self.host_participant_team_submission_2,
                leaderboard=self.leaderboard,
                result=self.result_json_host_participant_team_2,
            )
        )

    def test_get_leaderboard(self):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )

        expected = {
            "count": 1,
            "next": None,
            "previous": None,
            "results": [
                {
                    "id": self.leaderboard_data.id,
                    "submission__participant_team": self.submission.participant_team.id,
                    "submission__participant_team__team_name": self.submission.participant_team.team_name,
                    "submission__participant_team__team_url": self.submission.participant_team.team_url,
                    "challenge_phase_split": self.challenge_phase_split.id,
                    "error": None,
                    "filtering_error": 0,
                    "result": self.expected_results,
                    "filtering_score": self.filtering_score,
                    "leaderboard__schema": {
                        "default_order_by": "score",
                        "labels": ["score", "test-score"],
                    },
                    "submission__submitted_at": self.submission.submitted_at,
                    "submission__is_baseline": False,
                    "submission__method_name": self.submission.method_name,
                    "submission__is_public": self.submission.is_public,
                    "submission__id": self.submission.id,
                    "submission__submission_metadata": self.submission.submission_metadata,
                    "submission__is_verified_by_host": False,
                }
            ],
        }
        expected = collections.OrderedDict(expected)

        response = self.client.get(self.url, {})
        self.assertEqual(response.data["count"], expected["count"])
        self.assertEqual(response.data["next"], expected["next"])
        self.assertEqual(response.data["previous"], expected["previous"])
        self.assertEqual(response.data["results"], expected["results"])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_a_score_that_is_not_a_number_counts_as_no_score(self):
        """A host's script can write any JSON as the score: an object, a
        list, true or text. Such an entry ranks as one without that score,
        instead of failing the whole leaderboard."""
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )
        for score in ({"value": 50.0}, [50.0, 1.0], True, "N/A"):
            with self.subTest(score=score):
                self.leaderboard_data.result = {
                    "score": score,
                    "test-score": 75.0,
                }
                self.leaderboard_data.save()

                response = self.client.get(self.url, {})

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                # The team's other entry, scoring 10, now ranks first.
                entry = response.data["results"][0]
                self.assertEqual(entry["id"], self.leaderboard_data_2.id)
                self.assertEqual(entry["filtering_score"], 10.0)

    def test_a_score_written_as_text_still_ranks_by_its_value(self):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )
        self.leaderboard_data_2.result = {"score": "60.5", "test-score": 20.0}
        self.leaderboard_data_2.save()

        response = self.client.get(self.url, {})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        entry = response.data["results"][0]
        self.assertEqual(entry["id"], self.leaderboard_data_2.id)
        self.assertEqual(entry["filtering_score"], 60.5)

    def test_an_error_without_a_value_for_each_label_is_still_served(self):
        """A host's script writes the errors as it likes: they can leave
        out a label, or not be an object of a value per label at all."""
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )
        cases = [
            ({"error_score": 0.5}, [0.5, None]),
            ([0.5, 0.25], None),
            ("0.5", None),
        ]
        for error, shown in cases:
            with self.subTest(error=error):
                self.leaderboard_data.error = error
                self.leaderboard_data.save()

                response = self.client.get(self.url, {})

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                entry = response.data["results"][0]
                self.assertEqual(entry["id"], self.leaderboard_data.id)
                self.assertEqual(entry["error"], shown)

    def test_a_result_that_is_not_an_object_has_no_scores(self):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )
        for data in (self.leaderboard_data, self.leaderboard_data_2):
            data.result = [50.0, 75.0]
            data.save()

        response = self.client.get(self.url, {})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"][0]["result"], ["#", "#"])

    def test_get_leaderboard_with_baseline_entry(self):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )
        self.maxDiff = None
        self.host_participant_team_submission.is_baseline = True
        self.host_participant_team_submission.save()

        expected = {
            "count": 2,
            "next": None,
            "previous": None,
            "results": [
                {
                    "id": self.host_participant_leaderboard_data.id,
                    "submission__participant_team": self.host_participant_team_submission.participant_team.id,
                    "submission__participant_team__team_name": self.host_participant_team_submission.participant_team.team_name,
                    "submission__participant_team__team_url": self.host_participant_team_submission.participant_team.team_url,
                    "challenge_phase_split": self.challenge_phase_split.id,
                    "result": self.expected_results_host_participant_team,
                    "filtering_score": self.filtering_score_host_participant_team,
                    "leaderboard__schema": {
                        "default_order_by": "score",
                        "labels": ["score", "test-score"],
                    },
                    "error": None,
                    "filtering_error": 0,
                    "submission__submitted_at": self.host_participant_team_submission.submitted_at,
                    "submission__is_baseline": True,
                    "submission__method_name": self.host_participant_team_submission.method_name,
                    "submission__is_public": self.submission.is_public,
                    "submission__id": self.host_participant_team_submission.id,
                    "submission__submission_metadata": self.host_participant_team_submission.submission_metadata,
                    "submission__is_verified_by_host": False,
                },
                {
                    "id": self.leaderboard_data.id,
                    "submission__participant_team": self.submission.participant_team.id,
                    "submission__participant_team__team_name": self.submission.participant_team.team_name,
                    "submission__participant_team__team_url": self.submission.participant_team.team_url,
                    "challenge_phase_split": self.challenge_phase_split.id,
                    "result": self.expected_results,
                    "filtering_score": self.filtering_score,
                    "leaderboard__schema": {
                        "default_order_by": "score",
                        "labels": ["score", "test-score"],
                    },
                    "error": None,
                    "filtering_error": 0,
                    "submission__submitted_at": self.submission.submitted_at,
                    "submission__is_baseline": False,
                    "submission__method_name": self.submission.method_name,
                    "submission__is_public": self.submission.is_public,
                    "submission__id": self.submission.id,
                    "submission__submission_metadata": self.submission.submission_metadata,
                    "submission__is_verified_by_host": False,
                },
            ],
        }
        expected = collections.OrderedDict(expected)
        response = self.client.get(self.url, {})

        # Teardown
        self.host_participant_team_submission.is_baseline = False
        self.host_participant_team_submission.save()

        self.assertEqual(response.data["count"], expected["count"])
        self.assertEqual(response.data["next"], expected["next"])
        self.assertEqual(response.data["previous"], expected["previous"])
        self.assertEqual(response.data["results"], expected["results"])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_leaderboard_with_multiple_baseline_entries(self):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )
        self.maxDiff = None
        self.host_participant_team_submission.is_baseline = True
        self.host_participant_team_submission.save()

        self.host_participant_team_submission_2.is_baseline = True
        self.host_participant_team_submission_2.save()

        expected = {
            "count": 3,
            "next": None,
            "previous": None,
            "results": [
                {
                    "id": self.host_participant_leaderboard_data.id,
                    "submission__participant_team": self.host_participant_team_submission.participant_team.id,
                    "submission__participant_team__team_name": self.host_participant_team_submission.participant_team.team_name,
                    "submission__participant_team__team_url": self.host_participant_team_submission.participant_team.team_url,
                    "challenge_phase_split": self.challenge_phase_split.id,
                    "result": self.expected_results_host_participant_team,
                    "filtering_score": self.filtering_score_host_participant_team,
                    "leaderboard__schema": {
                        "default_order_by": "score",
                        "labels": ["score", "test-score"],
                    },
                    "error": None,
                    "filtering_error": 0,
                    "submission__submitted_at": self.host_participant_team_submission.submitted_at,
                    "submission__is_baseline": True,
                    "submission__method_name": self.host_participant_team_submission.method_name,
                    "submission__is_public": self.submission.is_public,
                    "submission__id": self.host_participant_team_submission.id,
                    "submission__submission_metadata": self.host_participant_team_submission.submission_metadata,
                    "submission__is_verified_by_host": False,
                },
                {
                    "id": self.leaderboard_data.id,
                    "submission__participant_team": self.submission.participant_team.id,
                    "submission__participant_team__team_name": self.submission.participant_team.team_name,
                    "submission__participant_team__team_url": self.submission.participant_team.team_url,
                    "challenge_phase_split": self.challenge_phase_split.id,
                    "result": self.expected_results,
                    "filtering_score": self.filtering_score,
                    "leaderboard__schema": {
                        "default_order_by": "score",
                        "labels": ["score", "test-score"],
                    },
                    "error": None,
                    "filtering_error": 0,
                    "submission__submitted_at": self.submission.submitted_at,
                    "submission__is_baseline": False,
                    "submission__method_name": self.submission.method_name,
                    "submission__is_public": self.submission.is_public,
                    "submission__id": self.submission.id,
                    "submission__submission_metadata": self.submission.submission_metadata,
                    "submission__is_verified_by_host": False,
                },
                {
                    "id": self.host_participant_leaderboard_data_2.id,
                    "submission__participant_team": self.host_participant_team_submission_2.participant_team.id,
                    "submission__participant_team__team_name": self.host_participant_team_submission_2.participant_team.team_name,
                    "submission__participant_team__team_url": self.host_participant_team_submission_2.participant_team.team_url,
                    "challenge_phase_split": self.challenge_phase_split.id,
                    "result": self.expected_results_host_participant_team_2,
                    "filtering_score": self.filtering_score_host_participant_team_2,
                    "leaderboard__schema": {
                        "default_order_by": "score",
                        "labels": ["score", "test-score"],
                    },
                    "error": None,
                    "filtering_error": 0,
                    "submission__submitted_at": self.host_participant_team_submission_2.submitted_at,
                    "submission__is_baseline": True,
                    "submission__method_name": self.host_participant_team_submission_2.method_name,
                    "submission__is_public": self.submission.is_public,
                    "submission__id": self.host_participant_team_submission_2.id,
                    "submission__submission_metadata": self.host_participant_team_submission_2.submission_metadata,
                    "submission__is_verified_by_host": False,
                },
            ],
        }
        expected = collections.OrderedDict(expected)
        response = self.client.get(self.url, {})
        # Teardown
        self.host_participant_team_submission.is_baseline = False
        self.host_participant_team_submission.save()
        self.host_participant_team_submission_2.is_baseline = False
        self.host_participant_team_submission_2.save()

        self.assertEqual(response.data["count"], expected["count"])
        self.assertEqual(response.data["next"], expected["next"])
        self.assertEqual(response.data["previous"], expected["previous"])
        self.assertEqual(response.data["results"], expected["results"])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_leaderboard_with_invalid_challenge_phase_split_id(self):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={
                "challenge_phase_split_id": self.challenge_phase_split.id + 2
            },
        )

        expected = {
            "detail": "ChallengePhaseSplit {} does not exist".format(
                self.challenge_phase_split.id + 2
            )
        }

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_leaderboard_with_default_order_by_key_missing(self):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )

        expected = {
            "error": "Sorry, default_order_by key is missing in leaderboard schema!"
        }

        leaderboard_schema = {"labels": ["score", "test-score"]}
        self.leaderboard.schema = leaderboard_schema
        self.leaderboard.save()

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_get_leaderboard_for_host_submissions_on_private_challenge_phase(
        self,
    ):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={
                "challenge_phase_split_id": self.private_challenge_phase_split.id
            },
        )

        expected = {
            "count": 1,
            "next": None,
            "previous": None,
            "results": [
                {
                    "id": self.private_leaderboard_data.id,
                    "submission__participant_team": self.private_submission.participant_team.id,
                    "submission__participant_team__team_name": self.private_submission.participant_team.team_name,
                    "submission__participant_team__team_url": self.private_submission.participant_team.team_url,
                    "challenge_phase_split": self.private_challenge_phase_split.id,
                    "result": self.expected_results,
                    "error": None,
                    "filtering_error": 0,
                    "filtering_score": self.filtering_score,
                    "leaderboard__schema": {
                        "default_order_by": "score",
                        "labels": ["score", "test-score"],
                    },
                    "submission__submitted_at": self.private_submission.submitted_at,
                    "submission__is_baseline": False,
                    "submission__method_name": self.private_submission.method_name,
                    "submission__is_public": self.private_submission.is_public,
                    "submission__id": self.private_submission.id,
                    "submission__submission_metadata": self.private_submission.submission_metadata,
                    "submission__is_verified_by_host": False,
                }
            ],
        }

        self.client.force_authenticate(user=self.user)

        response = self.client.get(self.url, {})
        self.assertEqual(response.data["count"], expected["count"])
        self.assertEqual(response.data["next"], expected["next"])
        self.assertEqual(response.data["previous"], expected["previous"])
        self.assertEqual(response.data["results"], expected["results"])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_private_leaderboard_when_user_is_participant(self):
        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={
                "challenge_phase_split_id": self.private_challenge_phase_split.id
            },
        )

        expected = {"error": "Sorry, the leaderboard is not public!"}

        self.client.force_authenticate(user=self.user1)

        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_get_leaderboard_hides_scores_when_show_scores_on_leaderboard_false(
        self,
    ):
        """Test that leaderboard API does not return scores when flag is False."""
        self.challenge_phase_split.show_scores_on_leaderboard = False
        self.challenge_phase_split.save()

        self.url = reverse_lazy(
            "jobs:leaderboard",
            kwargs={"challenge_phase_split_id": self.challenge_phase_split.id},
        )
        response = self.client.get(self.url, {})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreater(len(response.data["results"]), 0)
        for entry in response.data["results"]:
            self.assertEqual(entry["result"], [])
            self.assertIsNone(entry["error"])
            self.assertNotIn("filtering_score", entry)
            self.assertNotIn("filtering_error", entry)
            self.assertIn("submission__participant_team__team_name", entry)


class UpdateSubmissionTest(BaseAPITestClass):
    def setUp(self):
        super(UpdateSubmissionTest, self).setUp()

        self.submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host_team.created_by,
            status="submitted",
            input_file=self.challenge_phase.test_annotation,
            method_name="Test Method",
            method_description="Test Description",
            project_url="http://testserver/",
            publication_url="http://testserver/",
            is_public=True,
            when_made_public=timezone.now(),
        )
        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )
        self.datasetSplit = DatasetSplit.objects.create(
            name="Test", codename="Test"
        )
        self.leaderboard = Leaderboard.objects.create(
            schema={"labels": ["metric1", "metric2"]}
        )
        self.challengephasesplit = ChallengePhaseSplit.objects.create(
            challenge_phase=self.challenge_phase,
            dataset_split=self.datasetSplit,
            leaderboard=self.leaderboard,
            visibility=3,
        )

    def test_update_submission_data_when_user_is_not_a_host(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        expected = {
            "error": "Sorry, you are not authorized to make this request!"
        }
        self.client.force_authenticate(user=self.user1)
        response = self.client.put(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def report_job_status(self, submission_status, **extra):
        """PATCH a status as the worker does; return the time window."""
        self.client.force_authenticate(user=self.challenge_host.user)
        before = timezone.now()
        response = self.client.patch(
            reverse_lazy(
                "jobs:update_submission",
                kwargs={"challenge_pk": self.challenge.pk},
            ),
            {
                "submission": self.submission.id,
                "submission_status": submission_status,
                "job_name": "submission-{}".format(self.submission.id),
                **extra,
            },
        )
        after = timezone.now()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, submission_status)
        return before, after

    def assert_job_deadline(self, window, time_limit, until):
        """The Job's recorded limit, and a deadline ``until`` after the
        report."""
        before, after = window
        self.assertEqual(self.submission.job_time_limit, time_limit)
        self.assertGreaterEqual(
            self.submission.job_deadline_at, before + until
        )
        self.assertLessEqual(self.submission.job_deadline_at, after + until)

    def set_challenge_time_limit(self, seconds):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            submission_time_limit=seconds
        )

    def make_fallback_ready(self, ready=True):
        """Put the challenge on Spot, with an On-Demand fallback nodegroup
        that is ready or not, and the autoscale Lambda configured."""
        Challenge.objects.filter(pk=self.challenge.pk).update(
            worker_capacity_type="SPOT"
        )
        ChallengeEvaluationCluster.objects.update_or_create(
            challenge=self.challenge,
            defaults={
                "name": "fallback-cluster",
                "nodegroup_name": "ng",
                "fallback_nodegroup_name": "ng-on-demand",
                "fallback_nodegroup_ready": ready,
            },
        )
        patcher = mock.patch(
            "challenges.aws_utils."
            "_resolve_eks_node_autoscale_lambda_function_name",
            return_value="autoscale-lambda",
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def request_move(self, job_name):
        self.client.force_authenticate(user=self.challenge_host.user)
        return self.client.patch(
            reverse_lazy(
                "jobs:update_submission",
                kwargs={"challenge_pk": self.challenge.pk},
            ),
            {
                "submission": self.submission.id,
                "submission_status": "queued",
                "job_name": job_name,
            },
        )

    def assert_move_refused(self, response, mock_autoscale, spot_job, status_):
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, status_)
        self.assertEqual(self.submission.job_name, [spot_job])
        mock_autoscale.assert_not_called()

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_a_status_report_for_another_challenge_is_refused(
        self, mock_autoscale
    ):
        """The host is authorized for the URL's challenge: it must not
        change, or move to On-Demand, another challenge's submission."""
        self.make_fallback_ready()
        spot_job = "submission-{}".format(self.submission.id)
        self.report_job_status("running", job_name=spot_job)
        other_challenge = Challenge.objects.create(
            title="Other Challenge",
            description="Description for other challenge",
            terms_and_conditions="Terms and conditions",
            submission_guidelines="Submission guidelines",
            creator=self.challenge_host_team,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )
        mock_autoscale.reset_mock()

        self.client.force_authenticate(user=self.challenge_host.user)
        for job_name in (spot_job, spot_job + "-on-demand"):
            with self.subTest(job_name=job_name):
                response = self.client.patch(
                    reverse_lazy(
                        "jobs:update_submission",
                        kwargs={"challenge_pk": other_challenge.pk},
                    ),
                    {
                        "submission": self.submission.id,
                        "submission_status": "queued",
                        "job_name": job_name,
                    },
                )

                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST
                )
                self.submission.refresh_from_db()
                self.assertEqual(self.submission.status, Submission.RUNNING)
                self.assertEqual(self.submission.job_name, [spot_job])
                mock_autoscale.assert_not_called()

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_a_move_to_on_demand_triggers_autoscaling(self, mock_autoscale):
        """The submission stays pending, which a status change would not
        report, but its new Job needs a node in the On-Demand fallback
        nodegroup."""
        self.make_fallback_ready()
        spot_job = "submission-{}".format(self.submission.id)
        on_demand_job = spot_job + "-on-demand"
        self.report_job_status("queued", job_name=spot_job)
        self.report_job_status("running", job_name=spot_job)
        self.report_job_status("queued", job_name=on_demand_job)
        self.report_job_status("running", job_name=on_demand_job)

        self.assertEqual(
            [
                call.kwargs["trigger_source"]
                for call in mock_autoscale.call_args_list
            ],
            [
                "submission_status_changed",
                "submission_status_changed",
                "submission_moved_to_on_demand",
                "submission_status_changed",
            ],
        )
        self.assertEqual(
            self.submission.job_name,
            [spot_job, spot_job, on_demand_job, on_demand_job],
        )

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_a_move_of_a_submission_that_moved_on_is_refused(
        self, mock_autoscale
    ):
        """A host's rerun cancels the original after the worker decided to
        move it: the move must not make it queued again."""
        self.make_fallback_ready()
        spot_job = "submission-{}".format(self.submission.id)
        self.report_job_status("running", job_name=spot_job)
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.CANCELLED
        )
        mock_autoscale.reset_mock()

        response = self.request_move(spot_job + "-on-demand")

        self.assert_move_refused(
            response, mock_autoscale, spot_job, Submission.CANCELLED
        )

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_a_move_reads_the_submission_again_under_its_lock(
        self, mock_autoscale
    ):
        """The handler first reads the submission before the rerun's
        cancellation commits: the locked read sees it."""
        self.make_fallback_ready()
        spot_job = "submission-{}".format(self.submission.id)
        self.report_job_status("running", job_name=spot_job)
        stale = Submission.objects.get(pk=self.submission.pk)
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.CANCELLED
        )
        mock_autoscale.reset_mock()

        with mock.patch("jobs.views.get_submission_model", return_value=stale):
            response = self.request_move(spot_job + "-on-demand")

        self.assertEqual(stale.status, Submission.RUNNING)
        self.assert_move_refused(
            response, mock_autoscale, spot_job, Submission.CANCELLED
        )

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_a_move_to_a_fallback_that_is_not_ready_is_refused(
        self, mock_autoscale
    ):
        """The worker's copy of the challenge can be minutes old: a sync may
        have started deleting the fallback since."""
        spot_job = "submission-{}".format(self.submission.id)
        for ready, capacity_type in ((False, "SPOT"), (True, "ON_DEMAND")):
            with self.subTest(ready=ready, capacity_type=capacity_type):
                self.make_fallback_ready(ready)
                Challenge.objects.filter(pk=self.challenge.pk).update(
                    worker_capacity_type=capacity_type
                )
                Submission.objects.filter(pk=self.submission.pk).update(
                    status=Submission.RUNNING, job_name=[spot_job]
                )
                mock_autoscale.reset_mock()

                response = self.request_move(spot_job + "-on-demand")

                self.assert_move_refused(
                    response, mock_autoscale, spot_job, Submission.RUNNING
                )

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_status_report_preserves_concurrent_publication(self, _autoscale):
        submission = Submission.objects.filter(pk=self.submission.pk)
        submission.update(is_public=False, when_made_public=None)
        published_at = timezone.now()

        def confirm_upload(*args):
            submission.update(is_public=True, when_made_public=published_at)
            return None, None

        with mock.patch(
            "jobs.views.get_code_upload_job_timing", side_effect=confirm_upload
        ):
            self.report_job_status("running")
        self.assertEqual(self.submission.status, Submission.RUNNING)
        self.assertTrue(self.submission.is_public)
        self.assertEqual(self.submission.when_made_public, published_at)

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_reporting_queued_or_running_records_the_job_deadline(
        self, _mock_autoscale
    ):
        self.set_challenge_time_limit(3600)
        wait = timedelta(hours=48)

        # The worker's own limit wins over the challenge's.
        window = self.report_job_status("queued", submission_time_limit=7200)
        self.assert_job_deadline(window, 7200, timedelta(seconds=7200) + wait)

        # Running without a limit reuses the one reported for the same Job.
        window = self.report_job_status("running")
        self.assert_job_deadline(window, 7200, timedelta(seconds=7200))

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_an_older_workers_unknown_limit_is_padded(self, _mock_autoscale):
        """The host lowered the limit to 1 hour after an older worker started
        with 24: its reports send no limit, and its Job must not be judged
        stuck at 1 hour."""
        self.set_challenge_time_limit(3600)
        pad = UNKNOWN_TIME_LIMIT_MARGIN
        wait = timedelta(hours=48)

        window = self.report_job_status("queued")
        self.assert_job_deadline(
            window, None, timedelta(seconds=3600) + pad + wait
        )
        queued_deadline = self.submission.job_deadline_at
        self.assertFalse(
            get_stale_pending_submissions(
                self.challenge, now=timezone.now() + timedelta(hours=3)
            )
            .filter(pk=self.submission.pk)
            .exists()
        )

        # Lowered again before the Job runs: the deadline does not move
        # earlier than the one recorded at queued.
        self.set_challenge_time_limit(60)
        self.report_job_status("running")
        self.assertIsNone(self.submission.job_time_limit)
        self.assertEqual(self.submission.job_deadline_at, queued_deadline)

    def set_job(self, submission_status, time_limit, deadline):
        Submission.objects.filter(pk=self.submission.pk).update(
            status=submission_status,
            job_time_limit=time_limit,
            job_deadline_at=deadline,
        )
        self.submission.refresh_from_db()

    def report_pod_started(self, user=None):
        """PATCH update_started_at as a Job's init container does."""
        self.client.force_authenticate(user=user or self.challenge_host.user)
        before = timezone.now()
        response = self.client.patch(
            reverse_lazy(
                "jobs:update_submission_started_at",
                kwargs={"submission_pk": self.submission.pk},
            )
        )
        after = timezone.now()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.submission.refresh_from_db()
        self.assertGreaterEqual(self.submission.started_at, before)
        self.assertLessEqual(self.submission.started_at, after)
        return before, after

    def test_a_running_jobs_new_pod_moves_its_deadline(self):
        """The Job replaced a Pod that Kubernetes ended: the new Pod has the
        whole time limit from its start."""
        self.set_job(
            Submission.RUNNING, 7200, timezone.now() - timedelta(hours=1)
        )

        window = self.report_pod_started()

        self.assertEqual(self.submission.status, Submission.RUNNING)
        self.assert_job_deadline(window, 7200, timedelta(seconds=7200))
        self.assertGreaterEqual(self.submission.modified_at, window[0])

    def test_the_first_pod_leaves_the_queued_deadline(self):
        deadline = timezone.now() + timedelta(hours=50)
        self.set_job(Submission.QUEUED, 7200, deadline)

        self.report_pod_started()

        self.assertEqual(self.submission.status, Submission.QUEUED)
        self.assertEqual(self.submission.job_deadline_at, deadline)

    def test_non_hosts_cannot_update_the_start_or_deadline(self):
        self.client.force_authenticate(user=self.user1)
        url = reverse_lazy(
            "jobs:update_submission_started_at",
            kwargs={"submission_pk": self.submission.pk},
        )
        for deadline in (None, timezone.now() - timedelta(hours=1)):
            with self.subTest(has_deadline=deadline is not None):
                self.set_job(Submission.RUNNING, 7200, deadline)
                started = self.submission.started_at
                modified = self.submission.modified_at
                response = self.client.patch(url)
                self.assertEqual(
                    response.status_code, status.HTTP_403_FORBIDDEN
                )
                self.submission.refresh_from_db()
                self.assertEqual(self.submission.started_at, started)
                self.assertEqual(self.submission.modified_at, modified)
                self.assertEqual(self.submission.job_deadline_at, deadline)

    def test_staff_can_report_a_pod_start(self):
        self.user1.is_staff = True
        self.user1.save(update_fields=["is_staff"])
        self.set_job(Submission.RUNNING, 7200, None)
        self.report_pod_started(user=self.user1)

    def test_an_unknown_limit_never_moves_the_deadline_earlier(self):
        self.set_challenge_time_limit(3600)
        deadline = timezone.now() + timedelta(hours=100)
        self.set_job(Submission.RUNNING, None, deadline)

        self.report_pod_started()

        self.assertIsNone(self.submission.job_time_limit)
        self.assertEqual(self.submission.job_deadline_at, deadline)

    def test_a_submission_without_a_deadline_gets_none(self):
        self.set_job(Submission.RUNNING, None, None)

        self.report_pod_started()

        self.assertIsNone(self.submission.job_deadline_at)

    def test_a_cancellation_meanwhile_is_not_written_over(self):
        """The host cancels after the endpoint read the submission."""
        deadline = timezone.now() - timedelta(hours=1)
        self.set_job(Submission.RUNNING, 7200, deadline)
        stale = Submission.objects.get(pk=self.submission.pk)
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.CANCELLED
        )

        with mock.patch.object(Submission.objects, "get", return_value=stale):
            self.report_pod_started()

        self.assertEqual(self.submission.status, Submission.CANCELLED)
        self.assertEqual(self.submission.job_deadline_at, deadline)

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    @mock.patch("jobs.views.enqueue_submission_artifact_retention_tagging")
    @mock.patch("jobs.scoring_outbox.publish_submission_message")
    def test_only_the_first_upload_of_a_static_run_is_scored(
        self, mock_publish, _mock_tagging, _mock_autoscale
    ):
        """A replacement Pod, or a retried upload, sends the predictions
        again."""
        Challenge.objects.filter(pk=self.challenge.pk).update(
            is_static_dataset_code_upload=True
        )
        self.client.force_authenticate(user=self.challenge_host.user)
        url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )

        def upload(content):
            response = self.client.patch(
                url,
                {
                    "submission": self.submission.id,
                    "submission_input_file": SimpleUploadedFile(
                        "predictions.json",
                        content,
                        content_type="application/json",
                    ),
                },
                format="multipart",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.submission.refresh_from_db()

        upload(b"[1]")
        first = self.submission.submission_input_file.name
        self.assertTrue(first)
        mock_publish.assert_called_once()

        upload(b"[2]")
        self.assertEqual(self.submission.submission_input_file.name, first)
        mock_publish.assert_called_once()

    def test_the_start_and_deadline_are_written_in_one_update(self):
        """The stale-submission task cannot fail the submission between
        the two."""
        self.set_job(
            Submission.RUNNING, 7200, timezone.now() - timedelta(hours=2)
        )

        with CaptureQueriesContext(connection) as queries:
            window = self.report_pod_started()

        updates = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith('UPDATE "submission" ')
        ]
        self.assertEqual(len(updates), 1)
        self.assert_job_deadline(window, 7200, timedelta(seconds=7200))

    def make_static(self):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            is_static_dataset_code_upload=True
        )

    def upload_predictions(self, content=b"[1]"):
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.patch(
            reverse_lazy(
                "jobs:update_submission",
                kwargs={"challenge_pk": self.challenge.pk},
            ),
            {
                "submission": self.submission.id,
                "submission_input_file": SimpleUploadedFile(
                    "predictions.json",
                    content,
                    content_type="application/json",
                ),
            },
            format="multipart",
        )
        self.submission.refresh_from_db()
        return response

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    @mock.patch("jobs.views.enqueue_submission_artifact_retention_tagging")
    @mock.patch("jobs.scoring_outbox.publish_submission_message")
    def test_an_upload_is_queued_for_scoring(
        self, mock_publish, _mock_tagging, _mock_autoscale
    ):
        self.make_static()

        response = self.upload_predictions()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(self.submission.submission_input_file)
        self.assertIsNone(self.submission.scoring_publish_pending_since)
        mock_publish.assert_called_once_with(
            {
                "challenge_pk": self.challenge.pk,
                "phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
                "is_static_dataset_code_upload_submission": False,
            }
        )

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    @mock.patch("jobs.views.enqueue_submission_artifact_retention_tagging")
    @mock.patch("jobs.scoring_outbox.publish_submission_message")
    def test_an_upload_whose_message_was_lost_is_queued_later(
        self, mock_publish, _mock_tagging, _mock_autoscale
    ):
        """The predictions are accepted, a retried upload is still
        ignored, and the outbox queues them."""
        self.make_static()
        mock_publish.side_effect = [Exception("SQS unavailable"), None]

        with mock.patch("jobs.views.logger"):
            response = self.upload_predictions()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        first = self.submission.submission_input_file.name
        self.assertTrue(first)
        self.assertIsNotNone(self.submission.scoring_publish_pending_since)

        response = self.upload_predictions(b"[2]")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.submission.submission_input_file.name, first)
        self.assertEqual(mock_publish.call_count, 1)

        later = timezone.now() + SCORING_PUBLISH_GRACE
        self.assertEqual(
            queue_pending_scoring(now=later), [self.submission.pk]
        )
        self.assertEqual(mock_publish.call_count, 2)
        self.submission.refresh_from_db()
        self.assertIsNone(self.submission.scoring_publish_pending_since)

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    @mock.patch("jobs.views.enqueue_submission_artifact_retention_tagging")
    @mock.patch("jobs.scoring_outbox.publish_submission_message")
    def test_a_job_failure_reported_while_the_message_is_lost_is_ignored(
        self, mock_publish, _mock_tagging, _mock_autoscale
    ):
        """The worker deletes the Job, so no retry can come from it: the
        outbox still queues the predictions."""
        self.make_static()
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.RUNNING
        )
        mock_publish.side_effect = [Exception("SQS unavailable"), None]
        with mock.patch("jobs.views.logger"):
            self.upload_predictions()

        self.report_job_failure(job_failure="true")

        self.assertEqual(self.submission.status, Submission.RUNNING)
        later = timezone.now() + SCORING_PUBLISH_GRACE
        self.assertEqual(
            queue_pending_scoring(now=later), [self.submission.pk]
        )

    @mock.patch("jobs.scoring_outbox.publish_submission_message")
    def test_predictions_are_saved_only_on_the_urls_challenge(
        self, mock_publish
    ):
        """The host of another challenge cannot have them scored."""
        self.make_static()
        other_team = ChallengeHostTeam.objects.create(
            team_name="Other Host Team", created_by=self.user1
        )
        other = Challenge.objects.get(pk=self.challenge.pk)
        other.pk = None
        other.title = "Other Challenge"
        other.creator = other_team
        other.save()
        ChallengeHost.objects.create(
            user=self.user1,
            team_name=other_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )
        self.client.force_authenticate(user=self.user1)

        response = self.client.patch(
            reverse_lazy(
                "jobs:update_submission", kwargs={"challenge_pk": other.pk}
            ),
            {
                "submission": self.submission.id,
                "submission_input_file": SimpleUploadedFile(
                    "predictions.json", b"[1]", content_type="application/json"
                ),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.submission.refresh_from_db()
        self.assertFalse(self.submission.submission_input_file)
        mock_publish.assert_not_called()

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    @mock.patch("jobs.views.enqueue_submission_artifact_retention_tagging")
    @mock.patch("jobs.scoring_outbox.publish_submission_message")
    def test_an_upload_changes_nothing_but_the_predictions(
        self, mock_publish, _mock_tagging, _mock_autoscale
    ):
        """Another challenge's phase in the upload would route its scoring
        to that challenge's queue."""
        self.make_static()
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.RUNNING
        )
        other_team = ChallengeHostTeam.objects.create(
            team_name="Other Host Team", created_by=self.user1
        )
        other = Challenge.objects.get(pk=self.challenge.pk)
        other.pk = None
        other.title = "Other Challenge"
        other.creator = other_team
        other.save()
        other_phase = ChallengePhase.objects.get(pk=self.challenge_phase.pk)
        other_phase.pk = None
        other_phase.challenge = other
        other_phase.save()
        self.client.force_authenticate(user=self.challenge_host.user)

        response = self.client.patch(
            reverse_lazy(
                "jobs:update_submission",
                kwargs={"challenge_pk": self.challenge.pk},
            ),
            {
                "submission": self.submission.id,
                "challenge_phase": other_phase.pk,
                "status": Submission.FINISHED,
                "submission_input_file": SimpleUploadedFile(
                    "predictions.json", b"[1]", content_type="application/json"
                ),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.submission.refresh_from_db()
        self.assertTrue(self.submission.submission_input_file)
        self.assertEqual(
            self.submission.challenge_phase_id, self.challenge_phase.pk
        )
        self.assertEqual(self.submission.status, Submission.RUNNING)
        ((message,), _) = mock_publish.call_args
        self.assertEqual(message["challenge_pk"], self.challenge.pk)
        self.assertEqual(message["phase_pk"], self.challenge_phase.pk)

    def report_job_failure(self, expected_status=status.HTTP_200_OK, **extra):
        """PUT FAILED as the code-upload worker does when a Job failed."""
        self.client.force_authenticate(user=self.challenge_host.user)
        with mock.patch("jobs.views.trigger_eks_node_autoscale"), mock.patch(
            "jobs.views.enqueue_submission_artifact_retention_tagging"
        ):
            response = self.client.put(
                reverse_lazy(
                    "jobs:update_submission",
                    kwargs={"challenge_pk": self.challenge.pk},
                ),
                {
                    "challenge_phase": self.challenge_phase.pk,
                    "submission": self.submission.pk,
                    "stdout": "",
                    "stderr": "Submission Job Failed.",
                    "environment_log": "",
                    "submission_status": "FAILED",
                    "result": "[]",
                    "metadata": "",
                    **extra,
                },
            )
        self.assertEqual(response.status_code, expected_status)
        self.submission.refresh_from_db()
        return response

    def set_predictions(self, status_):
        Submission.objects.filter(pk=self.submission.pk).update(
            status=status_, submission_input_file="predictions.json"
        )

    def test_a_jobs_failure_fails_a_submission_that_has_not_moved_on(self):
        for status_ in (Submission.RUNNING, Submission.FAILED):
            with self.subTest(status=status_):
                Submission.objects.filter(pk=self.submission.pk).update(
                    status=status_, stderr_file=""
                )

                self.report_job_failure(job_failure="true")

                self.assertEqual(self.submission.status, Submission.FAILED)
                self.assertTrue(self.submission.stderr_file)

    def test_a_jobs_failure_leaves_a_handoff_or_an_outcome(self):
        """The worker read the submission before it moved on."""
        self.make_static()
        cases = (
            (Submission.RUNNING, True),
            (Submission.FAILED, True),
            (Submission.FINISHED, False),
            (Submission.CANCELLED, False),
        )
        for status_, handed_off in cases:
            with self.subTest(status=status_, handed_off=handed_off):
                if handed_off:
                    self.set_predictions(status_)
                else:
                    Submission.objects.filter(pk=self.submission.pk).update(
                        status=status_, submission_input_file=None
                    )

                self.report_job_failure(job_failure="true")

                self.assertEqual(self.submission.status, status_)
                self.assertFalse(self.submission.stderr_file)

    def test_a_jobs_failure_is_refused_once_the_submission_runs_as_another(
        self,
    ):
        """A worker read the submission on its Spot Job, another worker then
        moved it to On-Demand and deleted the Spot Job, and the first worker
        found that Job gone."""
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.QUEUED,
            job_name=["submission-1", "submission-1-on-demand"],
            stderr_file="",
        )

        response = self.report_job_failure(
            expected_status=status.HTTP_409_CONFLICT,
            job_failure="true",
            job_name="submission-1",
        )

        self.assertIn("submission-1-on-demand", response.data["error"])
        self.assertEqual(self.submission.status, Submission.QUEUED)
        self.assertFalse(self.submission.stderr_file)

    def test_a_failure_of_the_submissions_latest_job_is_applied(self):
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.RUNNING,
            job_name=["submission-1", "submission-1-on-demand"],
        )

        self.report_job_failure(
            job_failure="true", job_name="submission-1-on-demand"
        )

        self.assertEqual(self.submission.status, Submission.FAILED)

    def test_a_stale_jobs_failure_is_refused_whatever_the_outcome(self):
        """The submission's On-Demand Job decided its outcome, or is
        deciding it, as by handing predictions over for scoring. A report
        about its old Spot Job is refused, not ignored: the worker would
        otherwise clean up as if the Spot Job were the latest, and delete
        the On-Demand Job beside it. It leaves both to the next poll."""
        self.make_static()
        for status_, predictions in (
            (Submission.FINISHED, None),
            (Submission.RUNNING, "predictions.json"),
        ):
            with self.subTest(status=status_):
                Submission.objects.filter(pk=self.submission.pk).update(
                    status=status_,
                    submission_input_file=predictions,
                    job_name=["submission-1", "submission-1-on-demand"],
                    stderr_file="",
                )

                self.report_job_failure(
                    expected_status=status.HTTP_409_CONFLICT,
                    job_failure="true",
                    job_name="submission-1",
                )

                self.assertEqual(self.submission.status, status_)
                self.assertFalse(self.submission.stderr_file)

    def test_an_outcome_wins_over_its_latest_jobs_failure(self):
        """The failure is ignored, not refused, so the worker can let go of
        the message."""
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.FINISHED,
            job_name=["submission-1", "submission-1-on-demand"],
        )

        self.report_job_failure(
            job_failure="true", job_name="submission-1-on-demand"
        )

        self.assertEqual(self.submission.status, Submission.FINISHED)

    def test_a_failure_report_for_another_challenge_is_refused(self):
        """The host is authorized for the URL's challenge only: it must not
        change another challenge's submission, or learn its Jobs."""
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.RUNNING,
            job_name=["submission-1", "submission-1-on-demand"],
        )
        other_challenge = Challenge.objects.create(
            title="Other Challenge",
            description="Description for other challenge",
            terms_and_conditions="Terms and conditions",
            submission_guidelines="Submission guidelines",
            creator=self.challenge_host_team,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
        )
        self.client.force_authenticate(user=self.challenge_host.user)
        for job_name in ("submission-1", "submission-1-on-demand"):
            with self.subTest(job_name=job_name):
                response = self.client.put(
                    reverse_lazy(
                        "jobs:update_submission",
                        kwargs={"challenge_pk": other_challenge.pk},
                    ),
                    {
                        "challenge_phase": self.challenge_phase.pk,
                        "submission": self.submission.pk,
                        "stdout": "",
                        "stderr": "Submission Job Failed.",
                        "environment_log": "",
                        "submission_status": "FAILED",
                        "result": "[]",
                        "metadata": "",
                        "job_failure": "true",
                        "job_name": job_name,
                    },
                )

                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST
                )
                self.assertNotIn("on-demand", str(response.data))
                self.submission.refresh_from_db()
                self.assertEqual(self.submission.status, Submission.RUNNING)

    def test_other_failure_reports_are_applied_as_before(self):
        """The scoring worker fails a submission whose predictions it was
        handed."""
        self.make_static()
        self.set_predictions(Submission.RUNNING)

        self.report_job_failure()

        self.assertEqual(self.submission.status, Submission.FAILED)
        self.assertTrue(self.submission.stderr_file)

    def test_update_submission_for_invalid_submission_status(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "submission_status": "XYZ",
            "stdout": "qwerty",
            "stderr": "qwerty",
            "result": json.dumps(
                [
                    {
                        "split": self.datasetSplit.codename,
                        "show_to_participant": True,
                        "accuracies": {"metric1": 60, "metric2": 30},
                    }
                ]
            ),
        }

        expected = {"error": "Sorry, submission status is invalid"}
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_submission_for_False_submission_status(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "submission_status": "CANCELLED",
            "stdout": "qwerty",
            "stderr": "qwerty",
            "environment_log": "aeiou",
            "result": json.dumps(
                [
                    {
                        "split": self.datasetSplit.codename,
                        "show_to_participant": True,
                        "accuracies": {"metric1": 60, "metric2": 30},
                    }
                ]
            ),
        }

        expected = {
            "success": "Submission result has been successfully updated"
        }
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_update_submission_for_submission_status_not_provided(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "stdout": "qwerty",
            "stderr": "qwerty",
            "result": json.dumps(
                [
                    {
                        "split": self.datasetSplit.codename,
                        "show_to_participant": True,
                        "accuracies": {"metric1": 60, "metric2": 30},
                    }
                ]
            ),
        }

        expected = {"error": "Sorry, submission status is invalid"}
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @mock.patch("jobs.views.trigger_eks_node_autoscale")
    def test_resumed_remote_evaluation_rejects_earlier_reports(self, _scale):
        self.client.force_authenticate(user=self.challenge_host.user)
        self.challenge.remote_evaluation = True
        self.challenge.save()
        self.submission.status = Submission.RESUMING
        self.submission.rerun_resumed_at = timezone.now()
        self.submission.save()
        attempt = self.submission.evaluation_attempt
        self.assertGreater(attempt, 0)
        data = {
            "challenge_phase": self.challenge_phase.pk,
            "submission": self.submission.pk,
            "submission_status": "finished",
            "result": json.dumps(
                [
                    {
                        "split": self.datasetSplit.codename,
                        "accuracies": {"metric1": 60, "metric2": 30},
                    }
                ]
            ),
        }
        for endpoint in (
            "update_partially_evaluated_submission",
            "update_submission",
        ):
            url = reverse_lazy(
                "jobs:" + endpoint, kwargs={"challenge_pk": self.challenge.pk}
            )
            for previous in (
                {},
                {"evaluation_attempt": 0},
                {"evaluation_attempt": attempt - 1},
            ):
                with self.subTest(endpoint=endpoint, previous=previous):
                    patch = self.client.patch(
                        url,
                        {**data, **previous, "submission_status": "running"},
                    )
                    self.assertEqual(
                        patch.status_code, status.HTTP_409_CONFLICT
                    )
                    result = self.client.put(url, {**data, **previous})
                    self.assertEqual(
                        result.status_code, status.HTTP_409_CONFLICT
                    )
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.RESUMING)
        scores = LeaderboardData.objects.filter(submission=self.submission)
        self.assertFalse(scores.exists())
        data["evaluation_attempt"] = attempt
        current = self.client.patch(
            url, {**data, "submission_status": "running"}
        )
        self.assertEqual(current.status_code, status.HTTP_200_OK)
        result = self.client.put(url, data)
        self.assertEqual(result.status_code, status.HTTP_200_OK)
        self.assertTrue(scores.exists())

    def test_update_submission_for_successful_submission(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "submission_status": "FINISHED",
            "stdout": "qwerty",
            "stderr": "qwerty",
            "environment_log": "aeiou",
            "result": json.dumps(
                [
                    {
                        "split": self.datasetSplit.codename,
                        "show_to_participant": True,
                        "accuracies": {"metric1": 60, "metric2": 30},
                    }
                ]
            ),
        }
        expected = {
            "success": "Submission result has been successfully updated"
        }
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def _report_a_finished_submission(self, url_name):
        self.client.force_authenticate(user=self.challenge_host.user)
        data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "submission_status": "FINISHED",
            "stdout": "the output",
            "stderr": "the errors",
            "environment_log": "the environment",
            "result": json.dumps(
                [
                    {
                        "split": self.datasetSplit.codename,
                        "show_to_participant": True,
                        "accuracies": {"metric1": 60, "metric2": 30},
                    }
                ]
            ),
        }
        url = reverse_lazy(
            url_name, kwargs={"challenge_pk": self.challenge.pk}
        )
        with CaptureQueriesContext(connection) as queries:
            response = self.client.put(url, data)
        updates = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith('UPDATE "submission" ')
        ]
        self.submission.refresh_from_db()
        return response, updates

    def test_worker_log_artifacts_are_filtered_on_upload(self):
        self.client.force_authenticate(user=self.challenge_host.user)
        self.challenge.aws_secret_access_key = "fake-host-value"
        self.challenge.save()
        for endpoint in (
            "update_submission",
            "update_partially_evaluated_submission",
        ):
            with self.subTest(endpoint=endpoint):
                response = self.client.put(
                    reverse_lazy(
                        f"jobs:{endpoint}",
                        kwargs={"challenge_pk": self.challenge.pk},
                    ),
                    {
                        "challenge_phase": self.challenge_phase.id,
                        "submission": self.submission.id,
                        "submission_status": "FAILED",
                        "stdout": f"{endpoint}\nAWS_SECRET_ACCESS_KEY=old-value",
                        "stderr": f"{endpoint} failed with fake-host-value",
                        "environment_log": "ran with fake-worker-value",
                    },
                    HTTP_AUTHORIZATION="Bearer fake-worker-value",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.submission.refresh_from_db()
                self.assertEqual(
                    self.submission.stdout_file.read(),
                    f"{endpoint}\n[REDACTED]".encode(),
                )
                self.assertEqual(
                    self.submission.stderr_file.read(),
                    f"{endpoint} failed with [REDACTED]".encode(),
                )
                if endpoint == "update_submission":
                    self.assertEqual(
                        self.submission.environment_log_file.read(),
                        b"ran with [REDACTED]",
                    )

    def test_a_result_is_written_to_the_submission_in_one_update(self):
        """Its files are saved along with the row, not each on its own."""
        response, updates = self._report_a_finished_submission(
            "jobs:update_submission"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(updates), 1)
        self.assertEqual(self.submission.status, Submission.FINISHED)
        files = {
            "stdout_file": b"the output",
            "stderr_file": b"the errors",
            "environment_log_file": b"the environment",
        }
        for field, content in files.items():
            with self.subTest(field=field):
                stored = getattr(self.submission, field)
                stored.open("rb")
                self.assertEqual(stored.read(), content)
                stored.close()
        self.assertTrue(self.submission.submission_result_file.name)
        self.assertTrue(self.submission.submission_metadata_file.name)

    def test_a_result_keeps_a_job_the_submission_moved_to_meanwhile(self):
        """The worker can move the submission to an On-Demand Job while its
        result is reported: the result's locked read sees the move, and its
        save keeps it."""
        spot_job = "submission-{}".format(self.submission.id)
        on_demand_job = spot_job + ON_DEMAND_JOB_NAME_SUFFIX
        self.submission.job_name = [spot_job]
        self.submission.save()
        stale = Submission.objects.get(pk=self.submission.pk)
        Submission.objects.filter(pk=self.submission.pk).update(
            job_name=[spot_job, on_demand_job]
        )

        with mock.patch("jobs.views.get_submission_model", return_value=stale):
            response, _ = self._report_a_finished_submission(
                "jobs:update_submission"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.submission.status, Submission.FINISHED)
        self.assertEqual(self.submission.job_name, [spot_job, on_demand_job])

    def test_partial_evaluation_preserves_a_later_team_selection(self):
        endpoint = "jobs:update_partially_evaluated_submission"
        url = reverse_lazy(
            endpoint, kwargs={"challenge_pk": self.challenge.pk}
        )
        self.client.force_authenticate(user=self.challenge_host.user)
        for method, state in (
            ("PATCH", Submission.RUNNING),
            ("PUT", Submission.FINISHED),
            ("PATCH", Submission.PARTIALLY_EVALUATED),
            ("PATCH", Submission.FINISHED),
        ):
            with self.subTest(method=method, state=state):
                Submission.objects.filter(pk=self.submission.pk).update(
                    is_public=False, when_made_public=None
                )
                stale = Submission.objects.get(pk=self.submission.pk)
                selected_at = timezone.now()
                Submission.objects.filter(pk=stale.pk).update(
                    is_public=True, when_made_public=selected_at
                )
                with mock.patch(
                    "jobs.views.get_submission_model", return_value=stale
                ):
                    if method == "PUT":
                        response, _ = self._report_a_finished_submission(
                            endpoint
                        )
                    else:
                        response = self.client.patch(
                            url,
                            {
                                "submission": stale.pk,
                                "submission_status": state,
                                "job_name": "partial-stage",
                                "result": json.dumps([]),
                            },
                        )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.submission.refresh_from_db()
                self.assertEqual(self.submission.status, state)
                self.assertTrue(self.submission.is_public)
                self.assertEqual(self.submission.when_made_public, selected_at)

    def test_a_partial_result_is_written_to_the_submission_in_one_update(
        self,
    ):
        response, updates = self._report_a_finished_submission(
            "jobs:update_partially_evaluated_submission"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(updates), 1)
        self.assertEqual(self.submission.status, Submission.FINISHED)
        self.submission.stdout_file.open("rb")
        self.assertEqual(self.submission.stdout_file.read(), b"the output")
        self.submission.stdout_file.close()

    def test_update_submission_for_invalid_data_in_result_key(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "submission_status": "FINISHED",
            "stdout": "qwerty",
            "stderr": "qwerty",
            "result": [
                {
                    "split": "split1",
                    "accuracies": {"score": 100},
                    "show_to_participant": True,
                }
            ],
        }

        # expected = {
        #     "error": "`result` key contains invalid data with error "
        #     "the JSON object must be str, bytes or bytearray, not list."
        #     "Please try again with correct format."
        # }
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.put(self.url, self.data)
        # Fix the travis build by un-commenting this line.
        # self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_submission_when_challenge_phase_split_not_exist(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "submission_status": "FINISHED",
            "stdout": "qwerty",
            "stderr": "qwerty",
            "result": json.dumps(
                [
                    {
                        "split": "split1-codename",
                        "show_to_participant": True,
                        "accuracies": {"metric1": 60, "metric2": 30},
                    }
                ]
            ),
        }
        expected = {
            "error": "Challenge Phase Split does not exist with phase_id: {} and"
            "split codename: split1-codename".format(self.challenge_phase.pk)
        }
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_submission_for_missing_metrics(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "submission_status": "FINISHED",
            "stdout": "qwerty",
            "stderr": "qwerty",
            "result": json.dumps(
                [
                    {
                        "split": self.datasetSplit.codename,
                        "show_to_participant": True,
                        "accuracies": {"metric": 60, "metric1": 30},
                    }
                ]
            ),
        }
        expected = {
            "error": "Following metrics are missing in the"
            "leaderboard data: ['metric']"
        }
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_submission_for_malformed_metrics(self):
        self.url = reverse_lazy(
            "jobs:update_submission",
            kwargs={"challenge_pk": self.challenge.pk},
        )
        self.data = {
            "challenge_phase": self.challenge_phase.id,
            "submission": self.submission.id,
            "submission_status": "FINISHED",
            "stdout": "qwerty",
            "stderr": "qwerty",
            "result": json.dumps(
                [
                    {
                        "split": self.datasetSplit.codename,
                        "show_to_participant": True,
                        "accuracies": {"metric1": "60", "metric2": 30},
                    }
                ]
            ),
        }
        malformed_metrics = []
        malformed_metrics.append(("metric1", type("60")))
        expected = {
            "error": "Values for following metrics are not of"
            "float/int: {}".format(malformed_metrics)
        }
        self.client.force_authenticate(user=self.challenge_host.user)
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@mock_s3
class PresignedURLSubmissionTest(BaseAPITestClass):
    def setUp(self):
        super(PresignedURLSubmissionTest, self).setUp()

    def prepare_multipart(self):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            approved_by_admin=True, published=True
        )
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge_phase.is_public = True
        self.challenge_phase.save()
        return reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    def test_multipart_preserves_validated_files_and_uses_the_signing_time(
        self, presign, ensure
    ):
        start = self.prepare_multipart()
        uploads = {
            "submission_input_file": SimpleUploadedFile(
                "extra.txt", b"secondary"
            )
        }
        signed = []

        def issue(*args, **kwargs):
            signed.append(timezone.now())
            return {"upload_id": "new-upload", "presigned_urls": []}

        presign.side_effect = issue
        result = self.client.post(
            start,
            {"file_name": "input.txt", "status": "submitting", **uploads},
            format="multipart",
        )
        self.assertEqual(result.status_code, 201)
        row = Submission.objects.get(pk=result.data["submission_pk"])
        with row.submission_input_file.open("rb") as saved:
            self.assertEqual(saved.read(), b"secondary")
        self.assertGreaterEqual(
            row.multipart_expires_at,
            signed[0] + timedelta(seconds=settings.PRESIGNED_URL_EXPIRY_TIME),
        )

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    def test_cancelled_reservation_does_not_return_part_urls(
        self, presign, ensure
    ):
        rows = Submission.objects.filter(challenge_phase=self.challenge_phase)

        def cancel(*args, **kwargs):
            self.assertEqual(
                rows.filter(status=Submission.SUBMITTING).update(
                    status=Submission.CANCELLED
                ),
                1,
            )
            return {"upload_id": "new-upload", "presigned_urls": ["unused"]}

        presign.side_effect = cancel
        result = self.client.post(
            self.prepare_multipart(),
            {"file_name": "input.txt", "status": "submitting"},
        )
        self.assertEqual(result.status_code, 406)
        self.assertNotIn("presigned_urls", result.data)
        self.assertIsNone(rows.get().multipart_upload_marker)

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    def test_multipart_reservations_cannot_supply_worker_output(
        self, presign, ensure
    ):
        start = self.prepare_multipart()
        for field in (
            "stdout_file",
            "stderr_file",
            "environment_log_file",
            "submission_result_file",
        ):
            with self.subTest(field=field):
                response = self.client.post(
                    start,
                    {
                        "file_name": "input.txt",
                        "status": "submitting",
                        field: SimpleUploadedFile("output.txt", b"output"),
                    },
                    format="multipart",
                )
                self.assertEqual(response.status_code, 400)
        presign.assert_not_called()
        self.assertFalse(
            Submission.objects.filter(
                challenge_phase=self.challenge_phase
            ).exists()
        )

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    @mock.patch(
        "jobs.scoring_outbox.publish_submission_message",
        side_effect=RuntimeError,
    )
    def test_multipart_keeps_an_accepted_submission_on_publication_failure(
        self, send, presign, ensure
    ):
        presign.return_value = {
            "upload_id": "new-upload",
            "presigned_urls": [],
        }
        result = self.client.post(
            self.prepare_multipart(),
            {"status": "submitting", "file_name": "input.txt"},
        )
        self.assertEqual(result.status_code, 201)
        pk = result.data["submission_pk"]
        rows = Submission.objects.filter(pk=pk)
        rows.update(multipart_completed_at=timezone.now())
        url = reverse_lazy(
            "jobs:send_submission_message",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": pk,
            },
        )
        self.assertEqual(self.client.post(url, {}).status_code, 202)
        self.assertEqual(rows.get().status, Submission.SUBMITTED)
        self.assertIsNotNone(rows.get().scoring_publish_pending_since)
        self.assertEqual(self.client.post(url, {}).status_code, 202)
        send.assert_called_once()

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch(
        "challenges.utils.get_aws_credentials_for_challenge",
        return_value={"AWS_STORAGE_BUCKET_NAME": "example-bucket"},
    )
    @mock.patch("challenges.utils.get_boto3_client")
    def test_multipart_retry_requires_the_original_completed_upload(
        self, client, config, ensure
    ):
        from botocore.exceptions import ClientError

        provider = client.return_value
        provider.create_multipart_upload.return_value = {"UploadId": "upload"}
        provider.generate_presigned_url.return_value = "part"
        response = self.client.post(
            self.prepare_multipart(),
            {"status": "submitting", "file_name": "input.txt"},
        )
        self.assertEqual(response.status_code, 201)
        pk = response.data["submission_pk"]
        rows = Submission.objects.filter(pk=pk)
        url = reverse_lazy(
            "jobs:finish_submission_file_upload",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": pk,
            },
        )
        data = {
            "parts": json.dumps([{"ETag": "first", "PartNumber": 1}]),
            "upload_id": response.data["upload_id"],
        }
        missing = ClientError(
            {"Error": {"Code": "NoSuchUpload"}}, "CompleteMultipartUpload"
        )
        provider.complete_multipart_upload.side_effect = [
            ClientError(
                {"Error": {"Code": "InvalidPart"}}, "CompleteMultipartUpload"
            ),
            TimeoutError(),
            missing,
            missing,
            missing,
            missing,
            missing,
        ]
        rejected = {
            **data,
            "parts": json.dumps([{"ETag": "rejected", "PartNumber": 1}]),
        }
        self.assertEqual(self.client.post(url, rejected).status_code, 400)
        self.assertIsNone(rows.get().multipart_manifest)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertIsNone(rows.get().multipart_completed_at)
        self.assertTrue(rows.get().multipart_manifest)
        # A timeout can mean S3 committed but the acknowledgement was lost.
        # Expiry can release the workers while the owner retains the retry.
        from jobs.challenge_updates import process_update
        from jobs.models import PendingChallengeUpdate

        challenges = Challenge.objects.filter(pk=self.challenge.pk)
        past = timezone.now() - timedelta(days=1)
        challenges.update(end_date=past, workers=0)
        rows.update(multipart_expires_at=past)
        pending = PendingChallengeUpdate.objects.create(
            challenge=self.challenge, operation="end_date"
        )
        with mock.patch(
            "challenges.aws_utils.delete_workers",
            return_value={"count": 1, "failures": []},
        ) as cleanup:
            process_update(pending.pk)
        cleanup.assert_called_once()
        self.assertEqual(rows.get().status, Submission.SUBMITTING)
        self.assertIsNone(rows.get().multipart_completed_at)
        challenges.update(end_date=self.challenge.end_date)
        cancel = reverse_lazy(
            "jobs:update_submission_meta",
            kwargs={"challenge_pk": self.challenge.pk, "submission_pk": pk},
        )
        provider.head_object.side_effect = [
            ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject"),
            ClientError({"Error": {"Code": "404"}}, "HeadObject"),
        ]
        uncertain = self.client.post(url, data)
        self.assertEqual(uncertain.status_code, 400)
        self.assertNotIn("cancel_url", uncertain.data)
        absent = self.client.post(url, data)
        self.assertEqual(absent.status_code, 400)
        self.assertEqual(absent.data.get("cancel_url"), cancel)
        self.assertEqual(rows.get().status, Submission.SUBMITTING)
        provider.head_object.side_effect = None
        provider.head_object.return_value = {
            "ContentLength": 12,
            "Metadata": {},
        }
        self.assertEqual(
            self.client.post(url, data).data.get("cancel_url"), cancel
        )
        self.assertIsNone(rows.get().multipart_completed_at)
        provider.head_object.return_value = {
            "ContentLength": 12,
            "Metadata": {"evalai-upload": "another"},
        }
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertIsNone(rows.get().multipart_completed_at)
        created = provider.create_multipart_upload.call_args.kwargs
        marker = created["Metadata"]
        self.assertTrue(marker.get("evalai-upload"))
        provider.head_object.return_value = {
            "ContentLength": 12,
            "Metadata": marker,
        }
        different = {
            **data,
            "parts": json.dumps([{"ETag": "other", "PartNumber": 1}]),
        }
        self.assertEqual(self.client.post(url, different).status_code, 400)
        self.assertIsNone(rows.get().multipart_completed_at)
        self.assertEqual(self.client.post(url, data).status_code, 201)
        provider.head_object.assert_called_with(
            Bucket=created["Bucket"], Key=created["Key"]
        )
        self.assertIsNotNone(rows.get().multipart_completed_at)
        self.assertEqual(self.client.post(url, data).status_code, 201)
        self.assertEqual(provider.complete_multipart_upload.call_count, 7)
        rows.update(status=Submission.SUBMITTED)
        self.assertEqual(self.client.post(url, different).status_code, 400)
        self.assertEqual(self.client.post(url, data).status_code, 201)
        self.assertEqual(provider.complete_multipart_upload.call_count, 7)

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    def test_deadline_closing_during_validation_prevents_a_reservation(
        self, presign, ensure
    ):
        from django.utils import timezone
        from jobs.serializers import SubmissionSerializer

        start = self.prepare_multipart()
        presign.return_value = {
            "upload_id": "new-upload",
            "presigned_urls": [],
        }
        validate = SubmissionSerializer.is_valid

        def close(serializer, *args, **kwargs):
            ok = validate(serializer, *args, **kwargs)
            Challenge.objects.filter(pk=self.challenge.pk).update(
                end_date=timezone.now()
            )
            return ok

        with mock.patch.object(SubmissionSerializer, "is_valid", close):
            result = self.client.post(
                start, {"status": "submitting", "file_name": "input.txt"}
            )
        self.assertEqual(result.status_code, 406)
        presign.assert_not_called()
        self.assertFalse(
            Submission.objects.filter(
                challenge_phase=self.challenge_phase
            ).exists()
        )

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    @mock.patch("jobs.scoring_outbox.publish_submission_message")
    @mock.patch(
        "jobs.views.complete_s3_multipart_file_upload", return_value={}
    )
    def test_multipart_reservation_is_pending_only_until_handoff(
        self, complete, send, presign, ensure
    ):
        start = self.prepare_multipart()
        presign.return_value = {
            "upload_id": "new-upload",
            "presigned_urls": [],
        }
        result = self.client.post(
            start, {"status": "submitted", "file_name": "input.txt"}
        )
        self.assertEqual(result.status_code, 201)
        row = Submission.objects.get(pk=result.data["submission_pk"])
        self.assertEqual(row.status, Submission.SUBMITTING)
        url = reverse_lazy(
            "jobs:send_submission_message",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": row.pk,
            },
        )
        self.assertEqual(self.client.post(url, {}).status_code, 406)
        send.assert_not_called()
        finish = reverse_lazy(
            "jobs:finish_submission_file_upload",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": row.pk,
            },
        )
        response = self.client.post(
            finish, {"parts": "[]", "upload_id": result.data["upload_id"]}
        )
        self.assertEqual(response.status_code, 201)
        complete.assert_called_once()

        def publish(message):
            row.refresh_from_db()
            self.assertEqual(row.status, Submission.SUBMITTED)
            self.assertIsNotNone(row.scoring_publish_pending_since)
            return True

        send.side_effect = publish
        self.assertEqual(self.client.post(url, {}).status_code, 200)
        send.assert_called_once()
        row.refresh_from_db()
        self.assertIsNone(row.scoring_publish_pending_since)
        self.assertEqual(self.client.post(url, {}).status_code, 200)
        send.assert_called_once()
        Submission.objects.filter(pk=row.pk).update(
            status=Submission.CANCELLED
        )
        self.assertEqual(self.client.post(url, {}).status_code, 406)
        send.assert_called_once()

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    def test_failed_multipart_setup_releases_the_reservation(
        self, presign, ensure
    ):
        start = self.prepare_multipart()
        presign.return_value = {"error": "unavailable"}
        result = self.client.post(
            start, {"status": "submitting", "file_name": "input.txt"}
        )
        self.assertEqual(result.status_code, 400)
        row = Submission.objects.get(challenge_phase=self.challenge_phase)
        self.assertEqual(row.status, Submission.CANCELLED)

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("jobs.views.generate_presigned_url_for_multipart_upload")
    @mock.patch("jobs.views.complete_s3_multipart_file_upload")
    def test_replace_outdated_upload_with_one_available_slot(
        self, complete, presign, ensure_workers
    ):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            approved_by_admin=True, published=True
        )
        self.challenge.participant_teams.add(self.participant_team)
        self.challenge_phase.max_concurrent_submissions_allowed = 1
        self.challenge_phase.is_public = True
        self.challenge_phase.save()
        presign.return_value = {
            "upload_id": "new-upload",
            "presigned_urls": [],
        }
        start = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )
        data = {
            "status": "submitting",
            "num_file_chunks": 1,
            "file_name": "input.txt",
        }
        initial = self.client.post(start, data)
        self.assertEqual(initial.status_code, 201)
        pk = initial.data["submission_pk"]
        finish = reverse_lazy(
            "jobs:finish_submission_file_upload",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": pk,
            },
        )
        response = self.client.post(
            finish, {"parts": "[]", "upload_id": "previous-upload"}
        )
        self.assertEqual(response.status_code, 400)
        complete.assert_not_called()
        self.assertEqual(self.client.post(start, data).status_code, 406)
        cancel = self.client.patch(
            response.data["cancel_url"], {"status": "cancelled"}
        )
        self.assertEqual(cancel.status_code, 200)
        self.assertEqual(
            Submission.objects.get(pk=pk).status, Submission.CANCELLED
        )
        replacement = self.client.post(start, data)
        self.assertEqual(replacement.status_code, 201)
        self.assertNotEqual(replacement.data["submission_pk"], pk)

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_get_submission_presigned_url(
        self, mock_get_aws_creds, mock_ensure_workers
    ):
        self.url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )

        expected = {
            "presigned_urls": [
                {
                    "partNumber": 1,
                    "url": "https://test-bucket.s3.amazonaws.com/media/submission_files/",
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
                "status": "submitting",
                "num_file_chunks": num_file_chunks,
                "file_name": "media/submissions/dummy.txt",
            },
        )
        mock_ensure_workers.assert_called_once()
        self.assertEqual(
            len(response.data["presigned_urls"]),
            len(expected["presigned_urls"]),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_finish_submission_file_upload(
        self, mock_get_aws_creds, mock_ensure_workers
    ):
        # Create a submission using multipart upload
        self.url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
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
                "status": "submitting",
                "num_file_chunks": num_file_chunks,
                "file_name": "media/submissions/dummy.txt",
            },
        )

        expected = {
            "upload_id": response.data["upload_id"],
            "submission_pk": response.data["submission_pk"],
        }

        # Upload submission in parts to mocked S3 bucket
        submission = Submission.objects.get(pk=expected["submission_pk"])
        parts = []

        presigned_url_object = response.data["presigned_urls"][0]
        part = presigned_url_object["partNumber"]
        url = presigned_url_object["url"]
        file_data = submission.input_file.read()

        response = requests.put(url, data=file_data)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        etag = response.headers["ETag"]
        parts.append({"ETag": etag, "PartNumber": part})

        # Finish multipart upload
        self.url = reverse_lazy(
            "jobs:finish_submission_file_upload",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": expected["submission_pk"],
            },
        )

        for old_id in ("previous-upload", expected["upload_id"] + "-changed"):
            with mock.patch(
                "jobs.views.complete_s3_multipart_file_upload", return_value={}
            ) as complete:
                invalid = self.client.post(
                    self.url,
                    data={"parts": json.dumps(parts), "upload_id": old_id},
                )
                self.assertEqual(
                    invalid.status_code, status.HTTP_400_BAD_REQUEST
                )
                complete.assert_not_called()

        response = self.client.post(
            self.url,
            data={
                "parts": json.dumps(parts),
                "upload_id": expected["upload_id"],
            },
        )

        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_get_submission_presigned_url_rejected_when_challenge_paused(
        self, mock_get_aws_creds, mock_ensure_workers
    ):
        self.challenge.is_submission_paused = True
        self.challenge.save()
        url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )
        expected = {
            "error": "Submissions are currently paused for this challenge. Please try again later."
        }
        self.client.force_authenticate(user=self.challenge_host.user)
        mock_get_aws_creds.return_value = {
            "AWS_ACCESS_KEY_ID": "dummy-key",
            "AWS_SECRET_ACCESS_KEY": "dummy-access-key",
            "AWS_STORAGE_BUCKET_NAME": "test-bucket",
            "AWS_REGION": "us-east-1",
        }
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        response = self.client.post(
            url,
            data={
                "status": "submitting",
                "num_file_chunks": 1,
                "file_name": "media/submissions/dummy.txt",
            },
        )
        mock_ensure_workers.assert_not_called()
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(response.data, expected)
        self.challenge.is_submission_paused = False
        self.challenge.save()

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_get_submission_presigned_url_rejected_when_phase_paused(
        self, mock_get_aws_creds, mock_ensure_workers
    ):
        self.challenge_phase.is_submission_paused = True
        self.challenge_phase.save()
        url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )
        expected = {
            "error": "Submissions are currently paused for this challenge phase. Please try again later."
        }
        self.client.force_authenticate(user=self.challenge_host.user)
        mock_get_aws_creds.return_value = {
            "AWS_ACCESS_KEY_ID": "dummy-key",
            "AWS_SECRET_ACCESS_KEY": "dummy-access-key",
            "AWS_STORAGE_BUCKET_NAME": "test-bucket",
            "AWS_REGION": "us-east-1",
        }
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        response = self.client.post(
            url,
            data={
                "status": "submitting",
                "num_file_chunks": 1,
                "file_name": "media/submissions/dummy.txt",
            },
        )
        mock_ensure_workers.assert_not_called()
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(response.data, expected)
        self.challenge_phase.is_submission_paused = False
        self.challenge_phase.save()

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_finish_submission_file_upload_rejected_when_challenge_paused_after_presign(
        self, mock_get_aws_creds, mock_ensure_workers
    ):
        self.url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )
        self.client.force_authenticate(user=self.challenge_host.user)
        mock_get_aws_creds.return_value = {
            "AWS_ACCESS_KEY_ID": "dummy-key",
            "AWS_SECRET_ACCESS_KEY": "dummy-access-key",
            "AWS_STORAGE_BUCKET_NAME": "test-bucket",
            "AWS_REGION": "us-east-1",
        }
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        response = self.client.post(
            self.url,
            data={
                "status": "submitting",
                "num_file_chunks": 1,
                "file_name": "media/submissions/dummy.txt",
            },
        )
        submission_pk = response.data["submission_pk"]
        upload_id = response.data["upload_id"]
        submission = Submission.objects.get(pk=submission_pk)
        presigned_url_object = response.data["presigned_urls"][0]
        file_data = submission.input_file.read()
        put_resp = requests.put(presigned_url_object["url"], data=file_data)
        self.assertEqual(put_resp.status_code, status.HTTP_200_OK)
        parts = [
            {
                "ETag": put_resp.headers["ETag"],
                "PartNumber": presigned_url_object["partNumber"],
            }
        ]

        self.challenge.is_submission_paused = True
        self.challenge.save()

        finish_url = reverse_lazy(
            "jobs:finish_submission_file_upload",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": submission_pk,
            },
        )
        expected = {
            "error": "Submissions are currently paused for this challenge. Please try again later."
        }
        response = self.client.post(
            finish_url,
            data={
                "parts": json.dumps(parts),
                "upload_id": upload_id,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(response.data, expected)

        self.challenge.is_submission_paused = False
        self.challenge.save()

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_send_submission_message_rejected_when_challenge_paused(
        self, mock_get_aws_creds, mock_ensure_workers
    ):
        self.url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )
        self.client.force_authenticate(user=self.challenge_host.user)
        mock_get_aws_creds.return_value = {
            "AWS_ACCESS_KEY_ID": "dummy-key",
            "AWS_SECRET_ACCESS_KEY": "dummy-access-key",
            "AWS_STORAGE_BUCKET_NAME": "test-bucket",
            "AWS_REGION": "us-east-1",
        }
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        response = self.client.post(
            self.url,
            data={
                "status": "submitting",
                "num_file_chunks": 1,
                "file_name": "media/submissions/dummy.txt",
            },
        )
        submission_pk = response.data["submission_pk"]
        upload_id = response.data["upload_id"]
        submission = Submission.objects.get(pk=submission_pk)
        presigned_url_object = response.data["presigned_urls"][0]
        put_resp = requests.put(
            presigned_url_object["url"],
            data=submission.input_file.read(),
        )
        self.assertEqual(put_resp.status_code, status.HTTP_200_OK)
        parts = [
            {
                "ETag": put_resp.headers["ETag"],
                "PartNumber": presigned_url_object["partNumber"],
            }
        ]
        finish_url = reverse_lazy(
            "jobs:finish_submission_file_upload",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": submission_pk,
            },
        )
        finish_resp = self.client.post(
            finish_url,
            data={
                "parts": json.dumps(parts),
                "upload_id": upload_id,
            },
        )
        self.assertEqual(finish_resp.status_code, status.HTTP_201_CREATED)

        self.challenge.is_submission_paused = True
        self.challenge.save()

        send_url = reverse_lazy(
            "jobs:send_submission_message",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": submission_pk,
            },
        )
        expected = {
            "error": "Submissions are currently paused for this challenge. Please try again later."
        }
        response = self.client.post(send_url, data={})
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(response.data, expected)

        self.challenge.is_submission_paused = False
        self.challenge.save()

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_finish_submission_file_upload_rejected_when_phase_paused_after_presign(
        self, mock_get_aws_creds, mock_ensure_workers
    ):
        self.url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )
        self.client.force_authenticate(user=self.challenge_host.user)
        mock_get_aws_creds.return_value = {
            "AWS_ACCESS_KEY_ID": "dummy-key",
            "AWS_SECRET_ACCESS_KEY": "dummy-access-key",
            "AWS_STORAGE_BUCKET_NAME": "test-bucket",
            "AWS_REGION": "us-east-1",
        }
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        response = self.client.post(
            self.url,
            data={
                "status": "submitting",
                "num_file_chunks": 1,
                "file_name": "media/submissions/dummy.txt",
            },
        )
        submission_pk = response.data["submission_pk"]
        upload_id = response.data["upload_id"]
        submission = Submission.objects.get(pk=submission_pk)
        presigned_url_object = response.data["presigned_urls"][0]
        put_resp = requests.put(
            presigned_url_object["url"],
            data=submission.input_file.read(),
        )
        self.assertEqual(put_resp.status_code, status.HTTP_200_OK)
        parts = [
            {
                "ETag": put_resp.headers["ETag"],
                "PartNumber": presigned_url_object["partNumber"],
            }
        ]

        self.challenge_phase.is_submission_paused = True
        self.challenge_phase.save()

        finish_url = reverse_lazy(
            "jobs:finish_submission_file_upload",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": submission_pk,
            },
        )
        expected = {
            "error": "Submissions are currently paused for this challenge phase. Please try again later."
        }
        response = self.client.post(
            finish_url,
            data={
                "parts": json.dumps(parts),
                "upload_id": upload_id,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(response.data, expected)

        self.challenge_phase.is_submission_paused = False
        self.challenge_phase.save()

    @mock.patch("jobs.views.ensure_workers_for_submission")
    @mock.patch("challenges.utils.get_aws_credentials_for_challenge")
    def test_send_submission_message_rejected_when_phase_paused(
        self, mock_get_aws_creds, mock_ensure_workers
    ):
        self.url = reverse_lazy(
            "jobs:get_submission_file_presigned_url",
            kwargs={"challenge_phase_pk": self.challenge_phase.pk},
        )
        self.client.force_authenticate(user=self.challenge_host.user)
        mock_get_aws_creds.return_value = {
            "AWS_ACCESS_KEY_ID": "dummy-key",
            "AWS_SECRET_ACCESS_KEY": "dummy-access-key",
            "AWS_STORAGE_BUCKET_NAME": "test-bucket",
            "AWS_REGION": "us-east-1",
        }
        boto3.client("s3").create_bucket(Bucket="test-bucket")
        response = self.client.post(
            self.url,
            data={
                "status": "submitting",
                "num_file_chunks": 1,
                "file_name": "media/submissions/dummy.txt",
            },
        )
        submission_pk = response.data["submission_pk"]
        upload_id = response.data["upload_id"]
        submission = Submission.objects.get(pk=submission_pk)
        presigned_url_object = response.data["presigned_urls"][0]
        put_resp = requests.put(
            presigned_url_object["url"],
            data=submission.input_file.read(),
        )
        self.assertEqual(put_resp.status_code, status.HTTP_200_OK)
        parts = [
            {
                "ETag": put_resp.headers["ETag"],
                "PartNumber": presigned_url_object["partNumber"],
            }
        ]
        finish_url = reverse_lazy(
            "jobs:finish_submission_file_upload",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": submission_pk,
            },
        )
        finish_resp = self.client.post(
            finish_url,
            data={
                "parts": json.dumps(parts),
                "upload_id": upload_id,
            },
        )
        self.assertEqual(finish_resp.status_code, status.HTTP_201_CREATED)

        self.challenge_phase.is_submission_paused = True
        self.challenge_phase.save()

        send_url = reverse_lazy(
            "jobs:send_submission_message",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": submission_pk,
            },
        )
        expected = {
            "error": "Submissions are currently paused for this challenge phase. Please try again later."
        }
        response = self.client.post(send_url, data={})
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        self.assertEqual(response.data, expected)

        self.challenge_phase.is_submission_paused = False
        self.challenge_phase.save()

    @mock.patch("jobs.views.publish_submission_message")
    @mock.patch("jobs.views.ensure_workers_for_submission")
    def test_send_submission_message_rejects_other_teams_submission(
        self, mock_ensure_workers, mock_publish
    ):
        """Participants must not enqueue another team's submission_pk.

        Without ownership checks, any challenge participant could publish an
        arbitrary submission onto this phase's queue; the worker would then
        evaluate/mutate that foreign submission under this phase.
        """
        self.challenge.approved_by_admin = True
        self.challenge.published = True
        self.challenge.save()
        self.challenge.participant_teams.add(self.participant_team)

        foreign_submission = Submission.objects.create(
            participant_team=self.host_participant_team,
            challenge_phase=self.challenge_phase,
            created_by=self.challenge_host.user,
            status=Submission.SUBMITTED,
            input_file=SimpleUploadedFile(
                "foreign.txt", b"x", content_type="text/plain"
            ),
        )

        send_url = reverse_lazy(
            "jobs:send_submission_message",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": foreign_submission.pk,
            },
        )
        self.client.force_authenticate(user=self.user1)
        response = self.client.post(send_url, data={})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.data,
            {"error": "Submission does not belong to your participant team"},
        )
        mock_publish.assert_not_called()

    @mock.patch("jobs.views.publish_submission_message")
    @mock.patch("jobs.views.ensure_workers_for_submission")
    def test_send_submission_message_rejects_wrong_phase_submission(
        self, mock_ensure_workers, mock_publish
    ):
        """submission_pk must belong to the challenge_phase in the URL."""
        self.challenge.approved_by_admin = True
        self.challenge.published = True
        self.challenge.save()
        self.challenge.participant_teams.add(self.participant_team)

        other_phase_submission = Submission.objects.create(
            participant_team=self.participant_team,
            challenge_phase=self.challenge_phase_restricted_to_one_submission,
            created_by=self.user1,
            status=Submission.SUBMITTED,
            input_file=SimpleUploadedFile(
                "other_phase.txt", b"x", content_type="text/plain"
            ),
        )

        send_url = reverse_lazy(
            "jobs:send_submission_message",
            kwargs={
                "challenge_phase_pk": self.challenge_phase.pk,
                "submission_pk": other_phase_submission.pk,
            },
        )
        self.client.force_authenticate(user=self.user1)
        response = self.client.post(send_url, data={})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.data,
            {"error": "Submission does not belong to this challenge phase"},
        )
        mock_publish.assert_not_called()

    @mock.patch("jobs.views.publish_submission_message")
    @mock.patch("jobs.views.store_endpoint_credential", return_value=None)
    @mock.patch("jobs.views.resolve_endpoint_target")
    @mock.patch("jobs.views.prepare_submission_dispatch")
    def test_endpoint_submission_cancels_when_credential_store_returns_none(
        self,
        mock_dispatch,
        mock_resolve,
        mock_store,
        mock_publish,
    ):
        mock_dispatch.return_value = {}
        self.challenge.approved_by_admin = True
        self.challenge.published = True
        self.challenge.is_endpoint_evaluation = True
        self.challenge.endpoint_eval_config = {
            "protocol": "openai_chat_completions",
            "require_api_key": True,
        }
        self.challenge.save()
        self.challenge.participant_teams.add(self.participant_team)

        url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )
        self.client.force_authenticate(user=self.user1)
        response = self.client.post(
            url,
            data={
                "endpoint_url": "https://api.example.com/v1",
                "endpoint_model": "gpt-4o-mini",
                "api_key": "sk-secret-test",
                "status": "submitted",
            },
        )
        self.assertEqual(
            response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
        )
        mock_store.assert_called_once()
        mock_publish.assert_not_called()
        sub = Submission.objects.filter(
            challenge_phase=self.challenge_phase,
            participant_team=self.participant_team,
        ).latest("id")
        self.assertEqual(sub.status, Submission.CANCELLED)

    @mock.patch("jobs.views.publish_submission_message")
    def test_legacy_upload_rejects_endpoint_fields_on_non_endpoint_challenge(
        self, mock_publish
    ):
        self.challenge.approved_by_admin = True
        self.challenge.published = True
        self.challenge.is_endpoint_evaluation = False
        self.challenge.save()
        self.challenge.participant_teams.add(self.participant_team)

        url = reverse_lazy(
            "jobs:challenge_submission",
            kwargs={
                "challenge_id": self.challenge.pk,
                "challenge_phase_id": self.challenge_phase.pk,
            },
        )
        self.client.force_authenticate(user=self.user1)
        response = self.client.post(
            url,
            data={
                "input_file": SimpleUploadedFile(
                    "pred.json", b"{}", content_type="application/json"
                ),
                "endpoint_url": "https://attacker.example.com/v1",
                "endpoint_model": "spoofed-model",
                "status": "submitted",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
        mock_publish.assert_not_called()
        self.assertFalse(
            Submission.objects.filter(
                challenge_phase=self.challenge_phase,
                participant_team=self.participant_team,
                endpoint_url="https://attacker.example.com/v1",
            ).exists()
        )
