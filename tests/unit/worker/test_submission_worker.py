import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import zipfile
from datetime import timedelta
from io import BytesIO
from os.path import join
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs

import boto3
import mock
import responses
from challenges.models import (
    Challenge,
    ChallengePhase,
    ChallengePhaseSplit,
    DatasetSplit,
    Leaderboard,
    LeaderboardData,
)
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from hosts.models import ChallengeHostTeam
from jobs.models import Submission
from jobs.utils import get_leaderboard_data_model
from moto import mock_sqs
from participants.models import ParticipantTeam
from rest_framework.test import APITestCase
from storages.backends.s3boto3 import S3Boto3Storage

from scripts.workers.submission_worker import (
    HOST_SECRETS,
    PHASE_ANNOTATION_FILE_NAME_MAP,
    SUBMISSION_DATA_DIR,
    ExecutionTimeLimitExceeded,
    GracefulKiller,
    MultiOut,
    alarm_handler,
    build_challenge_pip_constraint_lines,
    configure_challenge_pip_environment,
    create_dir,
    create_dir_as_python_package,
    delete_old_temp_directories,
    delete_zip_file,
    download_and_extract_file,
    download_and_extract_zip_file,
    extract_challenge_data,
    extract_submission_data,
    extract_zip_file,
    get_or_create_sqs_queue,
    load_challenge_and_return_max_submissions,
    main,
    process_add_challenge_message,
    process_submission_message,
    read_challenge_constraint_overrides,
    return_file_url_per_environment,
    run_submission,
    serialize_submission_artifact,
)
from settings.common import SQS_RETENTION_PERIOD

REPO_ROOT = Path(__file__).resolve().parents[3]


class BaseAPITestClass(APITestCase):
    def setUp(self):
        self.BASE_TEMP_DIR = tempfile.mkdtemp()

        self.SUBMISSION_DATA_DIR = join(
            self.BASE_TEMP_DIR,
            "compute/submission_files/submission_{submission_id}",
        )

        self.temp_directory = join(self.BASE_TEMP_DIR, "temp_dir")

        self.testserver = (
            f"http://{settings.DJANGO_SERVER}:{settings.DJANGO_SERVER_PORT}"
        )
        self.url = "/test/url"

        self.input_file = open(
            join(self.BASE_TEMP_DIR, "dummy_input.txt"), "w+"
        )
        self.input_file.write("file_content")
        self.input_file.close()

        self.sqs_client = boto3.client(
            "sqs",
            endpoint_url=os.environ.get("AWS_SQS_ENDPOINT", "http://sqs:9324"),
            region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY"),
            aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID"),
        )
        self.user = User.objects.create(
            username="someuser",
            email="user@test.com",
            password="secret_password",
        )
        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Test Challenge Host Team", created_by=self.user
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
            max_concurrent_submission_evaluation=100,
            evaluation_script=SimpleUploadedFile(
                "test_sample_file.txt",
                b"Dummy file content",
                content_type="text/plain",
            ),
        )

        self.challenge2 = Challenge.objects.create(
            title="Test Challenge 2",
            description="Description for test challenge 2",
            terms_and_conditions="Terms and conditions for test challenge 2",
            submission_guidelines="Submission guidelines for test challenge 2",
            creator=self.challenge_host_team,
            start_date=timezone.now() - timedelta(days=2),
            end_date=timezone.now() + timedelta(days=1),
            published=False,
            enable_forum=True,
            anonymous_leaderboard=False,
            max_concurrent_submission_evaluation=100,
            evaluation_script=SimpleUploadedFile(
                "test_sample_file.txt",
                b"Dummy file content",
                content_type="text/plain",
            ),
            use_host_sqs=True,
            aws_region=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY"),
            aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID"),
        )

        self.participant_team = ParticipantTeam.objects.create(
            team_name="Some Participant Team", created_by=self.user
        )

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
            max_submissions_per_day=100,
            max_submissions_per_month=500,
            max_submissions=1000,
            codename="Phase Code Name",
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
            method_name="Test Method",
            method_description="Test Description",
            project_url=self.testserver,
            publication_url=self.testserver,
            is_public=True,
            is_flagged=True,
        )

        self.WORKER_LOGS_PREFIX = "WORKER_LOG"
        self.SUBMISSION_LOGS_PREFIX = "SUBMISSION_LOG"

    def get_submission_input_file_path(self, submission_id, input_file):
        """Helper Method: Takes `submission_id` and `input_file` as input and
        returns corresponding path to submitted input file"""

        input_file_name = os.path.basename(input_file.name)
        return join(self.SUBMISSION_DATA_DIR, "{input_file}").format(
            submission_id=submission_id, input_file=input_file_name
        )

    def test_create_dir(self):
        create_dir(self.temp_directory)
        self.assertTrue(os.path.isdir(self.temp_directory))
        shutil.rmtree(self.temp_directory)

    def test_create_dir_as_python_package(self):
        create_dir_as_python_package(self.temp_directory)
        self.assertTrue(
            os.path.isfile(join(self.temp_directory, "__init__.py"))
        )
        shutil.rmtree(self.temp_directory)

    def test_return_file_url_per_environment(self):
        returned_url = return_file_url_per_environment(self.url)
        self.assertEqual(
            returned_url, "{0}{1}".format(self.testserver, self.url)
        )

    @mock.patch(
        "scripts.workers.submission_worker.create_dir_as_python_package"
    )
    @mock.patch("scripts.workers.submission_worker.download_and_extract_file")
    def test_extract_submission_data_success(
        self, mock_download_and_extract_file, mock_create_dir_as_python_package
    ):
        submission_input_file_path = join(
            self.SUBMISSION_DATA_DIR, "{input_file}"
        )
        mock_submission_data_dir = mock.patch(
            "scripts.workers.submission_worker.SUBMISSION_DATA_DIR",
            self.SUBMISSION_DATA_DIR,
        )
        mock_submission_input_file_path = mock.patch(
            "scripts.workers.submission_worker.SUBMISSION_INPUT_FILE_PATH",
            submission_input_file_path,
        )
        mock_submission_data_dir.start()
        mock_submission_input_file_path.start()

        submission = extract_submission_data(self.submission.pk)

        expected_submission_data_dir = self.SUBMISSION_DATA_DIR.format(
            submission_id=self.submission.pk
        )
        mock_create_dir_as_python_package.assert_called_with(
            expected_submission_data_dir
        )

        expected_submission_input_file = "{0}{1}".format(
            self.testserver, self.submission.input_file.url
        )
        expected_submission_input_file_path = (
            self.get_submission_input_file_path(
                self.submission.pk, self.submission.input_file
            )
        )
        mock_download_and_extract_file.assert_called_with(
            expected_submission_input_file, expected_submission_input_file_path
        )

        self.assertEqual(submission, self.submission)

        mock_submission_data_dir.stop()
        mock_submission_input_file_path.stop()

    @mock.patch("scripts.workers.submission_worker.logger.critical")
    def test_extract_submission_data_when_submission_does_not_exist(
        self, mock_logger
    ):
        non_existing_submission_pk = self.submission.pk + 1
        value = extract_submission_data(non_existing_submission_pk)
        mock_logger.assert_called_with(
            "{} Submission {} does not exist".format(
                self.SUBMISSION_LOGS_PREFIX, non_existing_submission_pk
            )
        )
        self.assertEqual(value, None)

    @mock.patch("scripts.workers.submission_worker.run_submission")
    @mock.patch("scripts.workers.submission_worker.extract_submission_data")
    @mock.patch("scripts.workers.submission_worker.logger.error")
    def test_process_submission_message_skips_mismatched_phase(
        self, mock_logger_error, mock_extract, mock_run_submission
    ):
        """Reject SQS bodies whose phase/challenge disagree with the Submission.

        A forged message could otherwise evaluate another team's submission
        under the wrong annotation script and mutate its status/leaderboard.
        """
        mock_extract.return_value = self.submission
        forged_phase_pk = self.challenge_phase.pk + 999
        process_submission_message(
            {
                "challenge_pk": self.challenge.pk,
                "phase_pk": forged_phase_pk,
                "submission_pk": self.submission.pk,
            }
        )
        mock_run_submission.assert_not_called()
        self.assertTrue(mock_logger_error.called)

    @mock.patch("scripts.workers.submission_worker.load_challenge")
    def test_load_challenge_and_return_max_submissions(
        self, mocked_load_challenge
    ):
        q_params = {"pk": self.challenge.pk}
        response = load_challenge_and_return_max_submissions(q_params)
        mocked_load_challenge.assert_called_with(self.challenge)
        self.assertEqual(
            response,
            (
                self.challenge.max_concurrent_submission_evaluation,
                self.challenge,
            ),
        )

    @mock.patch("scripts.workers.submission_worker.logger.exception")
    def test_load_challenge_and_return_max_submissions_when_challenge_does_not_exist(
        self, mock_logger
    ):
        non_existing_challenge_pk = self.challenge.pk + 2
        with self.assertRaises(Challenge.DoesNotExist):
            load_challenge_and_return_max_submissions(
                {"pk": non_existing_challenge_pk}
            )
            mock_logger.assert_called_with(
                "Challenge with pk {} doesn't exist".format(
                    non_existing_challenge_pk
                )
            )

    @mock.patch("scripts.workers.submission_worker.load_challenge")
    def test_load_challenge_and_return_max_submissions_for_expired_challenge(
        self, mocked_load_challenge
    ):
        """
        Regression test: a CHALLENGE_PK-pinned q_params (pk only, no
        end_date filter) must load an already-expired, persisted
        challenge successfully instead of raising DoesNotExist.
        """
        self.challenge.end_date = timezone.now() - timedelta(days=1)
        self.challenge.save()

        response = load_challenge_and_return_max_submissions(
            {"pk": self.challenge.pk}
        )

        mocked_load_challenge.assert_called_with(self.challenge)
        self.assertEqual(
            response,
            (
                self.challenge.max_concurrent_submission_evaluation,
                self.challenge,
            ),
        )

    @mock_sqs()
    def test_get_or_create_sqs_queue_for_existing_queue(self):
        self.sqs_client.create_queue(
            QueueName="test_queue",
            Attributes={"MessageRetentionPeriod": SQS_RETENTION_PERIOD},
        )
        get_or_create_sqs_queue("test_queue")
        queue_url = self.sqs_client.get_queue_url(QueueName="test_queue")[
            "QueueUrl"
        ]
        self.assertTrue(queue_url)
        self.sqs_client.delete_queue(QueueUrl=queue_url)

    @mock_sqs()
    def test_get_or_create_sqs_queue_for_non_existing_queue(self):
        get_or_create_sqs_queue("test_queue_2")
        queue_url = self.sqs_client.get_queue_url(
            QueueName="evalai_submission_queue"
        )["QueueUrl"]
        self.assertTrue(queue_url)
        self.sqs_client.delete_queue(QueueUrl=queue_url)

    @mock_sqs()
    def test_get_or_create_sqs_queue_for_existing_host_queue(self):
        get_or_create_sqs_queue("test_host_queue_2", self.challenge2)
        queue_url = self.sqs_client.get_queue_url(
            QueueName="evalai_submission_queue"
        )["QueueUrl"]
        self.assertTrue(queue_url)
        self.sqs_client.delete_queue(QueueUrl=queue_url)

    @mock_sqs()
    def test_get_or_create_sqs_queue_for_fifo_queue(self):
        get_or_create_sqs_queue("test_queue.fifo")
        queue_url = self.sqs_client.get_queue_url(
            QueueName="evalai_submission_queue.fifo"
        )["QueueUrl"]
        self.assertTrue(queue_url)
        attrs = self.sqs_client.get_queue_attributes(
            QueueUrl=queue_url, AttributeNames=["FifoQueue"]
        )["Attributes"]
        self.assertEqual(attrs["FifoQueue"], "true")
        self.sqs_client.delete_queue(QueueUrl=queue_url)


class DownloadAndExtractFileTest(BaseAPITestClass):
    def setUp(self):
        super(DownloadAndExtractFileTest, self).setUp()
        self.req_url = "{}{}".format(self.testserver, self.url)
        self.file_content = b"file content"

        create_dir(self.temp_directory)
        self.download_location = join(self.temp_directory, "dummy_file")

    def tearDown(self):
        if os.path.exists(self.temp_directory):
            shutil.rmtree(self.temp_directory)

    @responses.activate
    def test_download_and_extract_file_success(self):
        responses.add(
            responses.GET,
            self.req_url,
            body=self.file_content,
            content_type="application/octet-stream",
            status=200,
        )

        download_and_extract_file(self.req_url, self.download_location)

        self.assertTrue(os.path.exists(self.download_location))
        with open(self.download_location, "rb") as f:
            self.assertEqual(f.read(), self.file_content)

    @patch("scripts.workers.submission_worker.requests.get")
    def test_deadline_covers_a_stream_that_keeps_sending_data(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.return_value = [b"first", b"second"]
        with patch(
            "scripts.workers.submission_worker.monotonic",
            side_effect=[0, 1, 10000],
        ), self.assertRaisesRegex(RuntimeError, "Worker file download failed"):
            download_and_extract_file(self.req_url, self.download_location)
        self.assertIn("timeout", get.call_args[1])
        get.return_value.__exit__.assert_called_once()

    @responses.activate
    def test_failed_annotation_fetch_stops_processing_with_a_stale_file(self):
        with open(self.download_location, "wb") as previous:
            previous.write(b"earlier annotation")
        responses.add(responses.GET, self.req_url, status=403)
        with self.assertRaisesRegex(
            RuntimeError, "Worker file download failed"
        ):
            download_and_extract_file(self.req_url, self.download_location)

    @responses.activate
    @mock.patch("scripts.workers.submission_worker.logger.error")
    def test_download_and_extract_file_when_download_fails(self, mock_logger):
        error = "request failed: X-Amz-Signature=private-download"
        responses.add(responses.GET, self.req_url, body=Exception(error))

        with self.assertRaisesRegex(
            RuntimeError, "Worker file download failed"
        ):
            download_and_extract_file(self.req_url, self.download_location)

        mock_logger.assert_called_once_with(
            "Failed to fetch worker input (%s)", "Exception"
        )
        self.assertFalse(os.path.exists(self.download_location))


class DownloadAndExtractZipFileTest(BaseAPITestClass):
    def setUp(self):
        super(DownloadAndExtractZipFileTest, self).setUp()
        self.zip_name = "test"
        self.req_url = "{}/{}".format(self.testserver, self.zip_name)
        self.extract_location = join(self.BASE_TEMP_DIR, "test-dir")
        self.download_location = join(
            self.extract_location, "{}.zip".format(self.zip_name)
        )
        create_dir(self.extract_location)

        self.file_name = "test_file.txt"
        self.file_content = b"file_content"

        self.zip_file = BytesIO()
        with zipfile.ZipFile(
            self.zip_file, mode="w", compression=zipfile.ZIP_DEFLATED
        ) as zipper:
            zipper.writestr(self.file_name, self.file_content)

    def tearDown(self):
        if os.path.exists(self.extract_location):
            shutil.rmtree(self.extract_location)

    @responses.activate
    @mock.patch("scripts.workers.submission_worker.delete_zip_file")
    @mock.patch("scripts.workers.submission_worker.extract_zip_file")
    def test_download_and_extract_zip_file_success(
        self, mock_extract_zip, mock_delete_zip
    ):
        responses.add(
            responses.GET,
            self.req_url,
            content_type="application/zip",
            body=self.zip_file.getvalue(),
            status=200,
        )

        download_and_extract_zip_file(
            self.req_url, self.download_location, self.extract_location
        )

        with open(self.download_location, "rb") as downloaded:
            self.assertEqual(downloaded.read(), self.zip_file.getvalue())
        mock_extract_zip.assert_called_with(
            self.download_location, self.extract_location
        )
        mock_delete_zip.assert_called_with(self.download_location)

    @responses.activate
    @mock.patch("scripts.workers.submission_worker.logger.error")
    def test_download_and_extract_zip_file_when_download_fails(
        self, mock_logger
    ):
        e = "Error description"
        responses.add(responses.GET, self.req_url, body=Exception(e))
        download_and_extract_zip_file(
            self.req_url, self.download_location, self.extract_location
        )

        mock_logger.assert_called_once_with(
            "Failed to fetch worker input (%s)", "Exception"
        )

    def test_extract_zip_file(self):
        with open(self.download_location, "wb") as zf:
            zf.write(self.zip_file.getvalue())

        extract_zip_file(self.download_location, self.extract_location)
        extracted_path = join(self.extract_location, self.file_name)
        self.assertTrue(os.path.exists(extracted_path))
        with open(extracted_path, "rb") as extracted:
            self.assertEqual(extracted.read(), self.file_content)

    def test_delete_zip_file(self):
        with open(self.download_location, "wb") as zf:
            zf.write(self.zip_file.getvalue())

        delete_zip_file(self.download_location)

        self.assertFalse(os.path.exists(self.download_location))

    @mock.patch("scripts.workers.submission_worker.logger.error")
    @mock.patch("scripts.workers.submission_worker.os.remove")
    def test_delete_zip_file_error(self, mock_remove, mock_logger):
        e = "Error description"
        mock_remove.side_effect = Exception(e)
        error_message = "{} Failed to remove zip file {}, error {}".format(
            self.WORKER_LOGS_PREFIX, self.download_location, e
        )

        delete_zip_file(self.download_location)
        mock_logger.assert_called_with(error_message)

    def test_sigint_signal(self):
        killer = GracefulKiller()
        os.kill(os.getpid(), signal.SIGINT)
        self.assertTrue(killer.kill_now)

    def test_sigterm_signal(self):
        killer = GracefulKiller()
        os.kill(os.getpid(), signal.SIGTERM)
        self.assertTrue(killer.kill_now)

    def test_write(self):
        mock_handle1 = Mock()
        mock_handle2 = Mock()
        multi_out = MultiOut(mock_handle1, mock_handle2)
        multi_out.write("test string")
        mock_handle1.write.assert_called_with("test string")
        mock_handle2.write.assert_called_with("test string")

    def test_flush(self):
        mock_handle1 = Mock()
        mock_handle2 = Mock()

        multi_out = MultiOut(mock_handle1, mock_handle2)
        multi_out.flush()
        mock_handle1.flush.assert_called_once()
        mock_handle2.flush.assert_called_once()

    def test_alarm_handler(self):
        with self.assertRaises(ExecutionTimeLimitExceeded):
            alarm_handler(signal.SIGALRM, None)

    @mock.patch("scripts.workers.submission_worker.os.path.getctime")
    @mock.patch("scripts.workers.submission_worker.shutil.rmtree")
    def test_delete_old_temp_directories(self, mock_rmtree, mock_getctime):
        # Create temporary directories
        temp_dir = tempfile.gettempdir()
        old_dir = tempfile.mkdtemp(prefix="tmp", dir=temp_dir)
        new_dir = tempfile.mkdtemp(prefix="tmp", dir=temp_dir)

        # Mock creation times
        mock_getctime.side_effect = lambda path: {old_dir: 100, new_dir: 200}[
            path
        ]

        # Call the function
        delete_old_temp_directories(prefix="tmp")

        # Verify that the old directory is deleted and the new one is not
        mock_rmtree.assert_called_once_with(old_dir)
        self.assertNotIn(mock.call(new_dir), mock_rmtree.mock_calls)

        # Clean up
        shutil.rmtree(new_dir)


class ExtractChallengeDataWorkerTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch("scripts.workers.submission_worker.download_and_extract_zip_file")
    @patch("scripts.workers.submission_worker.create_dir")
    @patch("scripts.workers.submission_worker.download_and_extract_file")
    @patch("scripts.workers.submission_worker.os.path.isfile")
    @patch("scripts.workers.submission_worker.ChallengeEvaluator")
    def test_extract_challenge_data_success(
        self,
        mock_evaluator,
        mock_isfile,
        mock_download_and_extract_file,
        mock_create_dir,
        mock_download_and_extract_zip_file,
        mock_create_dir_as_python_package,
    ):
        mock_isfile.return_value = False
        challenge = self.challenge
        phase = self.challenge_phase

        extract_challenge_data(challenge, [phase])

        mock_create_dir_as_python_package.assert_called()
        mock_download_and_extract_zip_file.assert_called()
        mock_create_dir.assert_called()
        mock_download_and_extract_file.assert_called()
        mock_evaluator.assert_called_once()
        self.assertIsNone(challenge.evaluation_module_error)

    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch("scripts.workers.submission_worker.download_and_extract_zip_file")
    @patch("scripts.workers.submission_worker.create_dir")
    @patch("scripts.workers.submission_worker.download_and_extract_file")
    @patch("scripts.workers.submission_worker.os.path.isfile")
    @patch("scripts.workers.submission_worker.logger.info")
    @patch("scripts.workers.submission_worker.ChallengeEvaluator")
    def test_extract_challenge_data_no_requirements(
        self,
        mock_evaluator,
        mock_logger_info,
        mock_isfile,
        mock_download_and_extract_file,
        mock_create_dir,
        mock_download_and_extract_zip_file,
        mock_create_dir_as_python_package,
    ):
        mock_isfile.return_value = False
        challenge = self.challenge
        phase = self.challenge_phase

        extract_challenge_data(challenge, [phase])

        mock_logger_info.assert_any_call(
            "No custom requirements for challenge {}".format(challenge.id)
        )
        mock_evaluator.assert_called_once()
        self.assertIsNone(mock_evaluator.call_args[1]["requirements"])

    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch("scripts.workers.submission_worker.download_and_extract_zip_file")
    @patch("scripts.workers.submission_worker.create_dir")
    @patch("scripts.workers.submission_worker.download_and_extract_file")
    @patch("scripts.workers.submission_worker.os.path.isfile")
    @patch("scripts.workers.submission_worker.ChallengeEvaluator")
    def test_extract_challenge_data_requirements_error(
        self,
        mock_evaluator,
        mock_isfile,
        mock_download_and_extract_file,
        mock_create_dir,
        mock_download_and_extract_zip_file,
        mock_create_dir_as_python_package,
    ):
        # A failed dependency install must surface on the challenge as
        # evaluation_module_error and abort, rather than being swallowed and
        # continuing to a misleading import error.
        mock_isfile.return_value = True
        mock_evaluator.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd="pip install",
            output=b"RDS_PASSWORD=fake-install-value\nERROR: Could not find a version for numpy==2.0.2",
        )
        challenge = self.challenge
        phase = self.challenge_phase

        with self.assertRaises(subprocess.CalledProcessError):
            extract_challenge_data(challenge, [phase])

        self.assertIsNotNone(challenge.evaluation_module_error)
        self.assertIn(
            "Could not find a version", challenge.evaluation_module_error
        )
        self.assertNotIn(
            "fake-install-value", challenge.evaluation_module_error
        )
        mock_evaluator.assert_called_once()

    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch("scripts.workers.submission_worker.download_and_extract_zip_file")
    @patch("scripts.workers.submission_worker.create_dir")
    @patch("scripts.workers.submission_worker.download_and_extract_file")
    @patch("scripts.workers.submission_worker.os.path.isfile")
    @patch("scripts.workers.submission_worker.ChallengeEvaluator")
    def test_extract_challenge_data_pins_core_constraints(
        self,
        mock_evaluator,
        mock_isfile,
        mock_download_and_extract_file,
        mock_create_dir,
        mock_download_and_extract_zip_file,
        mock_create_dir_as_python_package,
    ):
        # Both the challenge requirements.txt and the worker constraints file
        # exist, so pip must be invoked with a `-c` constraints file that pins
        # the worker's core dependency stack (prevents challenge deps from
        # upgrading numpy/scipy and breaking compiled C extensions).
        mock_isfile.return_value = True
        challenge = self.challenge
        phase = self.challenge_phase

        extract_challenge_data(challenge, [phase])

        mock_evaluator.assert_called_once()
        args = mock_evaluator.call_args[1]
        self.assertTrue(args["requirements"].endswith("requirements.txt"))
        constraints_arg = args["constraints"]
        self.assertIn("requirements", constraints_arg)
        self.assertTrue(constraints_arg.endswith(".txt"))


class RunSubmissionRemoteEvaluationTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.MultiOut")
    @patch(
        "scripts.workers.submission_worker.open",
        new_callable=mock.mock_open,
        read_data="log content",
    )
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    def test_run_submission_remote_evaluation_exception_with_logs(
        self,
        mock_rmtree,
        mock_open_builtin,
        mock_multiout,
        mock_evaluation_scripts,
    ):
        challenge_id = self.challenge.id
        challenge_phase = self.challenge_phase
        submission = self.submission
        submission.challenge_phase.challenge.remote_evaluation = True
        submission.challenge_phase.disable_logs = False
        user_annotation_file_path = "dummy/path"
        temp_run_dir = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission.id), "run"
        )

        PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id] = {
            challenge_phase.id: "dummy_annotation.txt"
        }
        mock_evaluation_scripts.__getitem__.return_value.evaluate.side_effect = Exception(
            "Eval error"
        )

        mock_evaluation_scripts.__getitem__.return_value.evaluate.side_effect = Exception(
            "Eval error"
        )

        with patch(
            "scripts.workers.submission_worker.ContentFile",
            side_effect=lambda x: ContentFile(x),
        ):
            run_submission(
                challenge_id,
                challenge_phase,
                submission,
                user_annotation_file_path,
            )

        submission.refresh_from_db()
        assert submission.status == Submission.FAILED
        assert submission.completed_at is not None

        assert mock_open_builtin.call_count >= 4

        mock_rmtree.assert_called_with(temp_run_dir)

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.MultiOut")
    @patch(
        "scripts.workers.submission_worker.open",
        new_callable=mock.mock_open,
        read_data="log content",
    )
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    def test_run_submission_remote_evaluation_exception_logs_disabled(
        self,
        mock_rmtree,
        mock_open_builtin,
        mock_multiout,
        mock_evaluation_scripts,
    ):
        challenge_id = self.challenge.id
        challenge_phase = self.challenge_phase
        submission = self.submission
        submission.challenge_phase.challenge.remote_evaluation = True
        submission.challenge_phase.disable_logs = True
        user_annotation_file_path = "dummy/path"
        temp_run_dir = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission.id), "run"
        )

        # Add this line to set up the annotation file name map
        PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id] = {
            challenge_phase.id: "dummy_annotation.txt"
        }
        mock_evaluation_scripts.__getitem__.return_value.evaluate.side_effect = Exception(
            "Eval error"
        )
        mock_evaluation_scripts.__getitem__.return_value.evaluate.side_effect = Exception(
            "Eval error"
        )

        with patch(
            "scripts.workers.submission_worker.ContentFile",
            side_effect=lambda x: ContentFile(x),
        ):
            run_submission(
                challenge_id,
                challenge_phase,
                submission,
                user_annotation_file_path,
            )

        submission.refresh_from_db()
        assert submission.status == Submission.FAILED
        assert submission.completed_at is not None

        assert mock_open_builtin.call_count < 4
        targets = mock_evaluation_scripts.__getitem__.return_value.evaluate.call_args[
            1
        ]
        self.assertIsNone(targets["stdout"])
        self.assertIsNone(targets["stderr"])
        self.assertTrue(targets["acknowledge_only"])
        mock_open_builtin.return_value.write.assert_not_called()
        mock_multiout.assert_not_called()
        mock_rmtree.assert_called_with(temp_run_dir)


class RunSubmissionDatasetSplitExceptionTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.MultiOut")
    @patch(
        "scripts.workers.submission_worker.open",
        new_callable=mock.mock_open,
        read_data="log content",
    )
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    def test_run_submission_dataset_split_exception(
        self,
        mock_rmtree,
        mock_open_builtin,
        mock_multiout,
        mock_evaluation_scripts,
    ):
        challenge_id = self.challenge.id
        challenge_phase = self.challenge_phase
        submission = self.submission
        submission.challenge_phase.challenge.remote_evaluation = False
        user_annotation_file_path = "dummy/path"
        temp_run_dir = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission.id), "run"
        )
        PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id] = {
            challenge_phase.id: "dummy_annotation.txt"
        }

        mock_evaluation_scripts.__getitem__.return_value.evaluate.return_value = {
            "result": [{"split_codename_1": {"key1": 10}}]
        }

        with patch(
            "scripts.workers.submission_worker.ChallengePhaseSplit.objects.get"
        ) as mock_cps_get:
            mock_cps = MagicMock()
            type(mock_cps).dataset_split = property(
                lambda self: (_ for _ in ()).throw(
                    Exception("dataset_split error")
                )
            )
            mock_cps_get.return_value = mock_cps

            with patch(
                "scripts.workers.submission_worker.ContentFile",
                side_effect=lambda x: ContentFile(x),
            ):
                run_submission(
                    challenge_id,
                    challenge_phase,
                    submission,
                    user_annotation_file_path,
                )

        submission.refresh_from_db()
        assert submission.status == Submission.FAILED
        assert submission.completed_at is not None

        mock_rmtree.assert_called_with(temp_run_dir)


class RunSubmissionLeaderboardDataTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.MultiOut")
    @patch(
        "scripts.workers.submission_worker.open",
        new_callable=mock.mock_open,
        read_data="log content",
    )
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    @patch("scripts.workers.submission_worker.LeaderboardData")
    @patch("scripts.workers.submission_worker.ChallengePhaseSplit.objects.get")
    def test_run_submission_leaderboard_data_success(
        self,
        mock_cps_get,
        mock_leaderboard_data,
        mock_rmtree,
        mock_open_builtin,
        mock_multiout,
        mock_evaluation_scripts,
    ):
        challenge_id = self.challenge.id
        challenge_phase = self.challenge_phase
        submission = self.submission
        submission.challenge_phase.challenge.remote_evaluation = False
        user_annotation_file_path = "dummy/path"
        temp_run_dir = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission.id), "run"
        )
        PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id] = {
            challenge_phase.id: "dummy_annotation.txt"
        }

        mock_evaluation_scripts.__getitem__.return_value.evaluate.return_value = {
            "result": [{"split_codename_1": {"key1": 10}}]
        }

        mock_cps = MagicMock()
        mock_cps.leaderboard = MagicMock()
        mock_cps.dataset_split.codename = "split_codename_1"
        mock_cps_get.return_value = mock_cps

        with patch(
            "scripts.workers.submission_worker.ContentFile",
            side_effect=lambda x: ContentFile(x),
        ):
            run_submission(
                challenge_id,
                challenge_phase,
                submission,
                user_annotation_file_path,
            )

        assert mock_leaderboard_data.call_count >= 1
        submission.refresh_from_db()
        assert submission.status in [Submission.FINISHED, Submission.FAILED]
        assert submission.completed_at is not None
        mock_rmtree.assert_called_with(temp_run_dir)

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.MultiOut")
    @patch(
        "scripts.workers.submission_worker.open",
        new_callable=mock.mock_open,
        read_data="log content",
    )
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    @patch("scripts.workers.submission_worker.LeaderboardData")
    @patch("scripts.workers.submission_worker.ChallengePhaseSplit.objects.get")
    def test_run_submission_leaderboard_data_with_error(
        self,
        mock_cps_get,
        mock_leaderboard_data,
        mock_rmtree,
        mock_open_builtin,
        mock_multiout,
        mock_evaluation_scripts,
    ):
        challenge_id = self.challenge.id
        challenge_phase = self.challenge_phase
        submission = self.submission
        submission.challenge_phase.challenge.remote_evaluation = False
        user_annotation_file_path = "dummy/path"
        temp_run_dir = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission.id), "run"
        )
        PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id] = {
            challenge_phase.id: "dummy_annotation.txt"
        }

        mock_evaluation_scripts.__getitem__.return_value.evaluate.return_value = {
            "result": [{"split_codename_1": {"key1": 10}}],
            "error": [{"split_codename_1": {"errorkey": 1}}],
        }

        mock_cps = MagicMock()
        mock_cps.leaderboard = MagicMock()
        mock_cps.dataset_split.codename = "split_codename_1"
        mock_cps_get.return_value = mock_cps

        with patch(
            "scripts.workers.submission_worker.ContentFile",
            side_effect=lambda x: ContentFile(x),
        ):
            run_submission(
                challenge_id,
                challenge_phase,
                submission,
                user_annotation_file_path,
            )

        assert mock_leaderboard_data.call_count >= 1
        submission.refresh_from_db()
        assert submission.status in [Submission.FINISHED, Submission.FAILED]
        assert submission.completed_at is not None
        mock_rmtree.assert_called_with(temp_run_dir)


class RunSubmissionLeaderboardDataReevalTest(BaseAPITestClass):
    """Re-evaluating the same Submission must not duplicate LeaderboardData."""

    def setUp(self):
        super().setUp()
        self.dataset_split = DatasetSplit.objects.create(
            name="Split 1", codename="split_codename_1"
        )
        self.leaderboard = Leaderboard.objects.create(
            schema={"labels": ["key1"], "default_order_by": "key1"}
        )
        self.challenge_phase_split = ChallengePhaseSplit.objects.create(
            challenge_phase=self.challenge_phase,
            dataset_split=self.dataset_split,
            leaderboard=self.leaderboard,
        )
        LeaderboardData.objects.create(
            challenge_phase_split=self.challenge_phase_split,
            submission=self.submission,
            leaderboard=self.leaderboard,
            result={"key1": 1},
            is_disabled=False,
        )

    def check_rejected_result(self, result, *, previous=True):
        if not previous:
            LeaderboardData.objects.filter(submission=self.submission).delete()
        self.submission.challenge_phase.challenge.remote_evaluation = False
        PHASE_ANNOTATION_FILE_NAME_MAP[self.challenge.pk] = {
            self.challenge_phase.pk: "labels.txt"
        }
        with patch(
            "scripts.workers.submission_worker.EVALUATION_SCRIPTS"
        ) as scripts:
            scripts.__getitem__.return_value.evaluate.return_value = {
                "result": [{"split_codename_1": result}]
            }
            run_submission(
                self.challenge.pk,
                self.challenge_phase,
                self.submission,
                "example",
            )
        self.submission.refresh_from_db()
        kept_score = previous and result is not None
        self.assertEqual(
            self.submission.status,
            Submission.FINISHED if kept_score else Submission.FAILED,
        )
        self.assertIsNotNone(self.submission.completed_at)
        active = LeaderboardData.objects.filter(
            submission=self.submission,
            is_disabled=False,
        )
        if previous:
            self.assertEqual(active.get().result, {"key1": 1})
            self.assertEqual(
                active.filter(submission__status=Submission.FINISHED).exists(),
                kept_score,
            )
        else:
            self.assertFalse(active.exists())

    def test_null_split_is_rejected_before_uploading_results(self):
        self.check_rejected_result(None)
        self.assertFalse(self.submission.submission_result_file)
        self.assertFalse(self.submission.submission_metadata_file)

    def test_rejected_leaderboard_insert_rolls_back_and_records_failure(self):
        self.challenge_phase.disable_logs = False
        self.submission.output = "previous result"
        self.submission.submission_result_file = "previous-result.json"
        self.submission.submission_metadata_file = "previous-metadata.json"
        self.submission.save()
        with patch.object(
            LeaderboardData.objects,
            "bulk_create",
            side_effect=IntegrityError("internal database detail"),
        ):
            self.check_rejected_result({"key1": 42})
        self.assertEqual(self.submission.output, "previous result")
        self.assertEqual(
            self.submission.submission_result_file.name, "previous-result.json"
        )
        self.assertEqual(
            self.submission.submission_metadata_file.name,
            "previous-metadata.json",
        )
        with self.submission.stderr_file.open("rb") as stderr:
            self.assertEqual(
                stderr.read(),
                b"The leaderboard rejected the score. Please contact the challenge host.\n",
            )

    def test_rejected_first_score_never_publishes_results(self):
        self.challenge_phase.disable_logs = False
        with patch.object(
            LeaderboardData.objects, "bulk_create", side_effect=IntegrityError
        ):
            self.check_rejected_result({"key1": 42}, previous=False)
        self.assertFalse(self.submission.output)
        self.assertFalse(self.submission.submission_result_file)
        self.assertFalse(self.submission.submission_metadata_file)
        self.assertTrue(self.submission.stderr_file)

    def test_rejected_insert_respects_disabled_logs(self):
        self.challenge_phase.disable_logs = True
        with patch.object(
            LeaderboardData.objects, "bulk_create", side_effect=IntegrityError
        ):
            self.check_rejected_result({"key1": 42}, previous=False)
        self.assertFalse(self.submission.stderr_file)

    def test_rejected_insert_records_failure_when_diagnostic_upload_fails(
        self,
    ):
        self.challenge_phase.disable_logs = False
        with patch.object(
            LeaderboardData.objects, "bulk_create", side_effect=IntegrityError
        ), patch.object(
            self.submission.stderr_file, "save", side_effect=OSError
        ) as upload:
            self.check_rejected_result({"key1": 42})
        upload.assert_called_once()
        self.assertFalse(self.submission.stderr_file)

    @patch("scripts.workers.submission_worker.extract_submission_data")
    @patch(
        "scripts.workers.submission_worker.run_submission",
        side_effect=RuntimeError("obsolete"),
    )
    def test_rejected_attempt_cleans_up_only_its_local_files(
        self, run, extract
    ):
        extract.return_value = self.submission
        with tempfile.TemporaryDirectory() as root, patch(
            "scripts.workers.submission_worker.SUBMISSION_DATA_DIR",
            join(root, "worker", "{submission_id}"),
        ):
            local = join(root, "worker", str(self.submission.pk))
            other = join(root, "replacement", str(self.submission.pk))
            os.makedirs(join(local, "run"))
            os.makedirs(other)
            with self.assertRaisesRegex(RuntimeError, "obsolete"):
                process_submission_message(
                    {
                        "challenge_pk": self.challenge.pk,
                        "phase_pk": self.challenge_phase.pk,
                        "submission_pk": self.submission.pk,
                    }
                )
            self.assertFalse(os.path.exists(local))
            self.assertTrue(os.path.isdir(other))

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.MultiOut")
    @patch(
        "scripts.workers.submission_worker.open",
        new_callable=mock.mock_open,
        read_data="log content",
    )
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    def test_reeval_disables_prior_leaderboard_data_before_bulk_create(
        self,
        mock_rmtree,
        mock_open_builtin,
        mock_multiout,
        mock_evaluation_scripts,
    ):
        challenge_id = self.challenge.id
        challenge_phase = self.challenge_phase
        submission = self.submission
        submission.challenge_phase.challenge.remote_evaluation = False
        user_annotation_file_path = "dummy/path"
        PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id] = {
            challenge_phase.id: "dummy_annotation.txt"
        }

        mock_evaluation_scripts.__getitem__.return_value.evaluate.return_value = {
            "result": [{"split_codename_1": {"key1": 99}}]
        }

        with patch(
            "scripts.workers.submission_worker.ContentFile",
            side_effect=ContentFile,
        ):
            run_submission(
                challenge_id,
                challenge_phase,
                submission,
                user_annotation_file_path,
            )

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.FINISHED)

        active = LeaderboardData.objects.filter(
            submission=submission, is_disabled=False
        )
        self.assertEqual(active.count(), 1)
        self.assertEqual(active.first().result["key1"], 99)

        disabled = LeaderboardData.objects.filter(
            submission=submission, is_disabled=True
        )
        self.assertEqual(disabled.count(), 1)
        self.assertEqual(disabled.first().result["key1"], 1)

        # get_leaderboard_data_model must remain unambiguous after re-eval.
        leaderboard_data = get_leaderboard_data_model(
            submission.pk, self.challenge_phase_split.pk
        )
        self.assertEqual(leaderboard_data.result["key1"], 99)


class WorkerDatabaseLoginTest(BaseAPITestClass):
    """The worker's login may not read what a query must not ask for."""

    def test_the_grant_leaves_out_the_same_columns(self):
        sql = (REPO_ROOT / "deploy/scoring/database.sql").read_text()
        excluded = sql.split("AND attname NOT IN (")[1].split(")")[0]
        self.assertEqual(
            sorted(re.findall(r"'(\w+)'", excluded)), sorted(HOST_SECRETS)
        )

    def test_other_workers_still_reach_their_hosts_own_queue(self):
        Challenge.objects.filter(pk=self.challenge.pk).update(
            use_host_sqs=True,
            aws_access_key_id="host-id",
            aws_secret_access_key="host-secret",
        )
        with patch("scripts.workers.submission_worker.load_challenge"):
            _, challenge = load_challenge_and_return_max_submissions(
                {"pk": self.challenge.pk}
            )
        with self.settings(DEBUG=False, TEST=False), patch(
            "base.utils.boto3.resource"
        ) as resource:
            get_or_create_sqs_queue("queue", challenge)

        keys = resource.call_args.kwargs
        self.assertEqual(keys["aws_access_key_id"], "host-id")
        self.assertEqual(keys["aws_secret_access_key"], "host-secret")

    def test_challenge_queries_leave_the_secrets_out(self):
        with patch(
            "scripts.workers.submission_worker.UNREADABLE_FIELDS",
            HOST_SECRETS,
        ), patch("scripts.workers.submission_worker.load_challenge"), patch(
            "scripts.workers.submission_worker.extract_challenge_data"
        ), patch(
            "scripts.workers.submission_worker.download_and_extract_file"
        ), CaptureQueriesContext(connection) as queries:
            load_challenge_and_return_max_submissions(
                {"pk": self.challenge.pk}
            )
            process_add_challenge_message({"challenge_id": self.challenge.pk})
            extract_submission_data(self.submission.pk)

        asked = " ".join(query["sql"] for query in queries)
        self.assertIn('"challenge"."max_concurrent_submission_', asked)
        for name in HOST_SECRETS:
            self.assertNotIn(name, asked)


class ProcessAddChallengeMessageTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.extract_challenge_data")
    @patch("django.db.models.query.QuerySet.get")
    def test_process_add_challenge_message_success(
        self, mock_challenge_get, mock_extract_challenge_data
    ):
        mock_challenge = MagicMock()
        mock_challenge.challengephase_set.all.return_value = [MagicMock()]
        mock_challenge_get.return_value = mock_challenge

        message = {"challenge_id": 123}
        process_add_challenge_message(message)

        mock_challenge_get.assert_called_with(id=123)
        mock_extract_challenge_data.assert_called_with(
            mock_challenge, mock_challenge.challengephase_set.all.return_value
        )

    @patch("scripts.workers.submission_worker.logger.exception")
    @patch("django.db.models.query.QuerySet.get")
    def test_process_add_challenge_message_challenge_does_not_exist(
        self, mock_challenge_get, mock_logger_exception
    ):
        mock_challenge_get.side_effect = Challenge.DoesNotExist
        message = {"challenge_id": 999}
        try:
            process_add_challenge_message(message)
        except UnboundLocalError:
            pass

        mock_challenge_get.assert_called_with(id=999)
        mock_logger_exception.assert_called_with(
            "{} Challenge {} does not exist".format("WORKER_LOG", 999)
        )


class RunSubmissionEvaluationExceptionTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.MultiOut")
    @patch(
        "scripts.workers.submission_worker.open",
        new_callable=mock.mock_open,
        read_data="log content",
    )
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    def test_run_submission_evaluation_exception(
        self,
        mock_rmtree,
        mock_open_builtin,
        mock_multiout,
        mock_evaluation_scripts,
    ):
        challenge_id = self.challenge.id
        challenge_phase = self.challenge_phase
        submission = self.submission
        submission.challenge_phase.challenge.remote_evaluation = False
        user_annotation_file_path = "dummy/path"
        temp_run_dir = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission.id), "run"
        )
        PHASE_ANNOTATION_FILE_NAME_MAP[challenge_id] = {
            challenge_phase.id: "dummy_annotation.txt"
        }

        # Simulate evaluate raising exception
        mock_evaluation_scripts.__getitem__.return_value.evaluate.side_effect = Exception(
            "Eval error"
        )

        with patch(
            "scripts.workers.submission_worker.ContentFile",
            side_effect=lambda x: ContentFile(x),
        ):
            run_submission(
                challenge_id,
                challenge_phase,
                submission,
                user_annotation_file_path,
            )

        submission.refresh_from_db()
        assert submission.status == Submission.FAILED
        assert submission.completed_at is not None
        mock_rmtree.assert_called_with(temp_run_dir)


class MainFunctionTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.GracefulKiller")
    @patch("scripts.workers.submission_worker.delete_old_temp_directories")
    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch(
        "scripts.workers.submission_worker.load_challenge_and_return_max_submissions"
    )
    @patch("scripts.workers.submission_worker.get_or_create_sqs_queue")
    @patch("scripts.workers.submission_worker.process_submission_message")
    def test_acknowledge_only_after_successful_processing(
        self, process, get_queue, load, create, clean, killer
    ):
        killer.return_value.kill_now = True
        load.return_value = (10, self.challenge)
        failed, succeeded = MagicMock(), MagicMock()
        failed.body = succeeded.body = json.dumps(
            {"submission_pk": self.submission.pk}
        )
        get_queue.return_value.receive_messages.return_value = [
            failed,
            succeeded,
        ]
        process.side_effect = [
            RuntimeError("Worker file download failed"),
            None,
        ]
        with self.settings(DEBUG=False, TEST=False):
            main()
        self.assertEqual(process.call_count, 2)
        failed.delete.assert_not_called()
        succeeded.delete.assert_called_once_with()

    @patch("scripts.workers.submission_worker.GracefulKiller")
    @patch("scripts.workers.submission_worker.logger.info")
    @patch("scripts.workers.submission_worker.delete_old_temp_directories")
    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch(
        "scripts.workers.submission_worker.load_challenge_and_return_max_submissions"
    )
    @patch("scripts.workers.submission_worker.get_or_create_sqs_queue")
    @patch("scripts.workers.submission_worker.process_submission_callback")
    def test_main_debug_limit_concurrent(
        self,
        mock_process_submission_callback,
        mock_get_or_create_sqs_queue,
        mock_load_challenge_and_return_max_submissions,
        mock_create_dir_as_python_package,
        mock_delete_old_temp_directories,
        mock_logger_info,
        mock_GracefulKiller,
    ):
        with patch.object(sys, "argv", ["worker"]), patch(
            "scripts.workers.submission_worker.settings"
        ) as mock_settings, patch(
            "scripts.workers.submission_worker.time.sleep", return_value=None
        ), patch(
            # LIMIT_CONCURRENT_SUBMISSION_PROCESSING is read from os.environ
            # once at module import time, so patching os.environ here has no
            # effect on it - the module-level name has to be patched
            # directly to actually select the eval(...) branch below.
            "scripts.workers.submission_worker.LIMIT_CONCURRENT_SUBMISSION_PROCESSING",
            "True",
        ):
            mock_settings.DEBUG = True
            mock_settings.TEST = False

            with patch.dict(
                "os.environ",
                {"CHALLENGE_PK": str(self.challenge.pk)},
            ):
                killer_instance = MagicMock()
                killer_instance.kill_now = True
                mock_GracefulKiller.return_value = killer_instance
                mock_load_challenge_and_return_max_submissions.return_value = (
                    1,
                    self.challenge,
                )
                mock_queue = MagicMock()
                mock_message = MagicMock()
                mock_message.body = (
                    '{"is_static_dataset_code_upload_submission": false}'
                )
                mock_queue.receive_messages.return_value = [mock_message]
                mock_get_or_create_sqs_queue.return_value = mock_queue
                main()

                # A CHALLENGE_PK-pinned lookup must not filter by end_date,
                # so a worker can reload its challenge after it has expired
                # (regression test for the crash-on-restart bug).
                mock_load_challenge_and_return_max_submissions.assert_called_with(
                    {"pk": str(self.challenge.pk)}
                )
                mock_logger_info.assert_any_call(
                    "%s Starting submission worker", "WORKER_LOG"
                )
                mock_delete_old_temp_directories.assert_called()
                mock_create_dir_as_python_package.assert_any_call(mock.ANY)
                mock_get_or_create_sqs_queue.assert_called()
                mock_queue.receive_messages.assert_called_with(
                    WaitTimeSeconds=20
                )
                mock_process_submission_callback.assert_called_with(
                    mock_message.body, limited_challenge_id=self.challenge.pk
                )

    @patch("scripts.workers.submission_worker.GracefulKiller")
    @patch("scripts.workers.submission_worker.logger.info")
    @patch("scripts.workers.submission_worker.delete_old_temp_directories")
    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch(
        "scripts.workers.submission_worker.load_challenge_and_return_max_submissions"
    )
    @patch("scripts.workers.submission_worker.get_or_create_sqs_queue")
    @patch("scripts.workers.submission_worker.process_submission_callback")
    @patch("scripts.workers.submission_worker.Submission")
    def test_main_production_loads_expired_challenge_when_challenge_pk_set(
        self,
        mock_Submission,
        mock_process_submission_callback,
        mock_get_or_create_sqs_queue,
        mock_load_challenge_and_return_max_submissions,
        mock_create_dir_as_python_package,
        mock_delete_old_temp_directories,
        mock_logger_info,
        mock_GracefulKiller,
    ):
        """
        The production path (settings.DEBUG=False) must be able to load a
        CHALLENGE_PK-pinned challenge even after its end_date has passed,
        so a worker restarting after expiry doesn't crash-loop on
        Challenge.DoesNotExist while pending submissions are still queued.
        """
        with patch.object(sys, "argv", ["worker"]), patch(
            "scripts.workers.submission_worker.settings"
        ) as mock_settings, patch(
            "scripts.workers.submission_worker.time.sleep", return_value=None
        ):
            mock_settings.DEBUG = False
            mock_settings.TEST = False

            with patch.dict(
                "os.environ", {"CHALLENGE_PK": str(self.challenge.pk)}
            ):
                killer_instance = MagicMock()
                killer_instance.kill_now = True
                mock_GracefulKiller.return_value = killer_instance
                mock_load_challenge_and_return_max_submissions.return_value = (
                    1,
                    self.challenge,
                )
                mock_queue = MagicMock()
                mock_queue.receive_messages.return_value = []
                mock_get_or_create_sqs_queue.return_value = mock_queue

                main()

                mock_load_challenge_and_return_max_submissions.assert_called_with(
                    {"pk": str(self.challenge.pk)}
                )

    @patch("scripts.workers.submission_worker.GracefulKiller")
    @patch("scripts.workers.submission_worker.logger.info")
    @patch("scripts.workers.submission_worker.delete_old_temp_directories")
    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch(
        "scripts.workers.submission_worker.load_challenge_and_return_max_submissions"
    )
    @patch("scripts.workers.submission_worker.get_or_create_sqs_queue")
    @patch("scripts.workers.submission_worker.process_submission_callback")
    @patch("scripts.workers.submission_worker.Submission")
    @patch("scripts.workers.submission_worker.load_challenge")
    def test_main_debug_no_limit_concurrent(
        self,
        mock_load_challenge,
        mock_Submission,
        mock_process_submission_callback,
        mock_get_or_create_sqs_queue,
        mock_load_challenge_and_return_max_submissions,
        mock_create_dir_as_python_package,
        mock_delete_old_temp_directories,
        mock_logger_info,
        mock_GracefulKiller,
    ):
        with patch.object(sys, "argv", ["worker"]), patch(
            "scripts.workers.submission_worker.settings"
        ) as mock_settings, patch(
            "scripts.workers.submission_worker.time.sleep", return_value=None
        ), patch(
            "scripts.workers.submission_worker.Challenge"
        ) as mock_Challenge, patch(
            # See test_main_debug_limit_concurrent - os.environ has no
            # effect on this module-level name once imported.
            "scripts.workers.submission_worker.LIMIT_CONCURRENT_SUBMISSION_PROCESSING",
            "False",
        ):
            mock_settings.DEBUG = True
            mock_settings.TEST = False
            killer_instance = MagicMock()
            killer_instance.kill_now = True
            mock_GracefulKiller.return_value = killer_instance
            mock_challenge = MagicMock()
            find = mock_Challenge.objects.defer.return_value.filter
            find.return_value = [mock_challenge]
            mock_queue = MagicMock()
            mock_message = MagicMock()
            mock_message.body = (
                '{"is_static_dataset_code_upload_submission": false}'
            )
            mock_queue.receive_messages.return_value = [mock_message]
            mock_get_or_create_sqs_queue.return_value = mock_queue

            main()

            # Without a CHALLENGE_PK, this stays the multi-challenge
            # dev/test loader and must keep excluding expired
            # challenges - unlike the CHALLENGE_PK-pinned case above.
            filter_call_kwargs = find.call_args.kwargs
            mock_load_challenge.assert_called_once_with(mock_challenge)
            self.assertIn("end_date__gte", filter_call_kwargs)
            self.assertNotIn("pk", filter_call_kwargs)
            mock_logger_info.assert_any_call(
                "%s Starting submission worker", "WORKER_LOG"
            )
            mock_delete_old_temp_directories.assert_called()
            mock_create_dir_as_python_package.assert_any_call(mock.ANY)
            mock_get_or_create_sqs_queue.assert_called()
            mock_queue.receive_messages.assert_called_with(WaitTimeSeconds=20)
            mock_process_submission_callback.assert_called_with(
                mock_message.body
            )

    @patch("scripts.workers.submission_worker.run_submission")
    @patch("scripts.workers.submission_worker.download_and_extract_file")
    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    def test_completed_and_superseded_attempts_are_not_replayed(
        self, create, download, run
    ):
        message = {
            "challenge_pk": self.challenge.pk,
            "phase_pk": self.challenge_phase.pk,
            "submission_pk": self.submission.pk,
            "evaluation_attempt": 0,
        }
        records = Submission.objects.filter(pk=self.submission.pk)
        for status in (
            Submission.FINISHED,
            Submission.FAILED,
            Submission.PARTIALLY_EVALUATED,
        ):
            records.update(status=status)
            process_submission_message(message)
        records.update(
            status=Submission.RESUMING, rerun_resumed_at=timezone.now()
        )
        process_submission_message(message)
        run.assert_not_called()
        download.assert_not_called()
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.RESUMING)
        self.assertGreater(self.submission.evaluation_attempt, 0)


class DeleteOldTempDirectoriesTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.logger.info")
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    @patch("scripts.workers.submission_worker.os.path.getctime")
    def test_delete_old_temp_directories_delete_error(
        self, mock_getctime, mock_rmtree, mock_logger_info
    ):
        temp_dir = tempfile.gettempdir()
        dir1 = tempfile.mkdtemp(prefix="tmp", dir=temp_dir)
        dir2 = tempfile.mkdtemp(prefix="tmp", dir=temp_dir)

        mock_getctime.side_effect = lambda path: {dir1: 100, dir2: 200}[path]

        def rmtree_side_effect(path):
            if path == dir1:
                raise Exception("delete error")

        mock_rmtree.side_effect = rmtree_side_effect

        delete_old_temp_directories(prefix="tmp")

        assert any(
            f"Error deleting directory {dir1}: delete error"
            in str(call_args[0][0])
            for call_args in mock_logger_info.call_args_list
        )

        if os.path.exists(dir2):
            shutil.rmtree(dir2)


class ExtractSubmissionDataCancelledTest(BaseAPITestClass):
    @patch("scripts.workers.submission_worker.GracefulKiller")
    @patch("scripts.workers.submission_worker.delete_old_temp_directories")
    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch(
        "scripts.workers.submission_worker.load_challenge_and_return_max_submissions"
    )
    @patch("scripts.workers.submission_worker.get_or_create_sqs_queue")
    @patch("scripts.workers.submission_worker.download_and_extract_file")
    @patch("scripts.workers.submission_worker.trigger_eks_node_autoscale")
    @patch(
        "scripts.workers.submission_worker.delete_submission_data_directory"
    )
    @patch("scripts.workers.submission_worker.run_submission")
    def test_lost_worker_does_not_occupy_the_only_evaluation_slot(
        self, run, cleanup, scale, download, queue, load, create, clean, killer
    ):
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.RUNNING,
            started_at=timezone.now() - timedelta(minutes=5),
        )
        killer.return_value.kill_now = True
        load.return_value = (1, self.challenge)
        message = MagicMock()
        message.body = json.dumps(
            {
                "challenge_pk": self.challenge.pk,
                "phase_pk": self.challenge_phase.pk,
                "submission_pk": self.submission.pk,
            }
        )
        queue.return_value.receive_messages.return_value = [message]
        with self.settings(DEBUG=False, TEST=False):
            main()
        run.assert_called_once()
        cleanup.assert_called_once_with(
            SUBMISSION_DATA_DIR.format(submission_id=self.submission.pk)
        )
        message.delete.assert_called_once_with()

    @mock.patch("scripts.workers.submission_worker.extract_submission_data")
    @mock.patch("scripts.workers.submission_worker.run_submission")
    @mock.patch(
        "scripts.workers.submission_worker.delete_submission_data_directory"
    )
    def test_a_delivery_cannot_claim_a_completed_or_resumed_run(
        self, cleanup, run, extract
    ):
        extract.return_value = self.submission
        message = {
            "challenge_pk": self.challenge.pk,
            "phase_pk": self.challenge_phase.pk,
            "submission_pk": self.submission.pk,
        }
        rows = Submission.objects.filter(pk=self.submission.pk)
        rows.update(status=Submission.FINISHED)
        process_submission_message(message)
        run.assert_not_called()
        self.assertEqual(rows.get().status, Submission.FINISHED)
        rows.update(
            status=Submission.RESUMING, rerun_resumed_at=timezone.now()
        )
        process_submission_message(message)
        run.assert_not_called()
        self.assertEqual(rows.get().status, Submission.RESUMING)

    @mock.patch("scripts.workers.submission_worker.download_and_extract_file")
    @mock.patch("scripts.workers.submission_worker.run_submission")
    def test_replayed_evaluation_does_not_change_terminal_rows(
        self, run, download
    ):
        message = {
            "challenge_pk": self.challenge.pk,
            "phase_pk": self.challenge_phase.pk,
            "submission_pk": self.submission.pk,
        }
        for status in (
            Submission.FINISHED,
            Submission.FAILED,
            Submission.CANCELLED,
            Submission.PARTIALLY_EVALUATED,
            Submission.ARCHIVED,
        ):
            with self.subTest(status=status):
                Submission.objects.filter(pk=self.submission.pk).update(
                    status=status
                )
                process_submission_message(message)
                run.assert_not_called()
                download.assert_not_called()
                self.submission.refresh_from_db()
                self.assertEqual(self.submission.status, status)

    @mock.patch(
        "scripts.workers.submission_worker.delete_submission_data_directory"
    )
    @mock.patch("scripts.workers.submission_worker.trigger_eks_node_autoscale")
    @mock.patch("scripts.workers.submission_worker.extract_submission_data")
    @mock.patch("scripts.workers.submission_worker.run_submission")
    def test_only_one_delivery_can_claim_a_downloaded_input(
        self, run, extract, scale, cleanup
    ):
        message = {
            "challenge_pk": self.challenge.pk,
            "phase_pk": self.challenge_phase.pk,
            "submission_pk": self.submission.pk,
        }
        rows = Submission.objects.filter(pk=self.submission.pk)
        for status in (
            Submission.SUBMITTED,
            Submission.QUEUED,
            Submission.RESUMING,
            Submission.RUNNING,
        ):
            with self.subTest(status=status):
                rows.update(status=status, started_at=None)
                # Two consumers each read a pending row before evaluation.
                extract.side_effect = [rows.get(), rows.get()]
                expected = SUBMISSION_DATA_DIR.format(
                    submission_id=self.submission.pk
                )
                process_submission_message(message)
                cleanup.assert_called_once_with(expected)
                cleanup.reset_mock()
                process_submission_message(message)
                run.assert_called_once()
                cleanup.assert_called_once_with(expected)
                self.assertEqual(rows.get().status, Submission.RUNNING)
                run.reset_mock()
                cleanup.reset_mock()

    @patch("scripts.workers.submission_worker.logger.info")
    @patch("scripts.workers.submission_worker.Submission.objects")
    def test_extract_submission_data_cancelled(
        self, mock_submission_objects, mock_logger_info
    ):
        mock_submission = MagicMock()
        mock_submission.status = Submission.CANCELLED
        queryset = MagicMock()
        queryset.defer.return_value.get.return_value = mock_submission
        mock_submission_objects.select_related.return_value = queryset

        result = extract_submission_data(123)
        assert result is None
        mock_submission_objects.select_related.assert_called_once_with(
            "challenge_phase",
            "challenge_phase__challenge",
        )
        queryset.defer.return_value.get.assert_called_once_with(id=123)
        mock_logger_info.assert_called_with(
            "{} Submission {} was cancelled by the user".format(
                "SUBMISSION_LOG", 123
            )
        )


class ConfigureChallengePipEnvironmentTest(APITestCase):
    def setUp(self):
        self._saved = {
            key: os.environ.get(key)
            for key in ("PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT")
        }
        os.environ.pop("PIP_CONSTRAINT", None)
        os.environ.pop("PIP_BUILD_CONSTRAINT", None)

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @patch(
        "scripts.workers.submission_worker.get_challenge_pip_constraints_file"
    )
    def test_builds_constraints_without_changing_the_worker_env(
        self, mock_constraints
    ):
        # With no challenge directory to write a derived file into, the exact
        # manifest is used as the fallback constraint.
        manifest = tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False
        )
        manifest.write("numpy==1.26.4\ntqdm==4.67.1\n")
        manifest.close()
        self.addCleanup(os.remove, manifest.name)
        mock_constraints.return_value = manifest.name

        returned = configure_challenge_pip_environment()

        self.assertEqual(returned, manifest.name)
        self.assertNotIn("PIP_CONSTRAINT", os.environ)
        self.assertNotIn("PIP_BUILD_CONSTRAINT", os.environ)

    @patch(
        "scripts.workers.submission_worker.get_challenge_pip_constraints_file"
    )
    def test_no_constraints_file_leaves_env_untouched(self, mock_constraints):
        mock_constraints.return_value = None
        os.environ["PIP_CONSTRAINT"] = "/existing/constraints.txt"
        os.environ["PIP_BUILD_CONSTRAINT"] = "/existing/build-constraints.txt"

        returned = configure_challenge_pip_environment()

        self.assertIsNone(returned)
        self.assertEqual(
            os.environ["PIP_CONSTRAINT"], "/existing/constraints.txt"
        )
        self.assertEqual(
            os.environ["PIP_BUILD_CONSTRAINT"],
            "/existing/build-constraints.txt",
        )

    @patch(
        "scripts.workers.submission_worker.get_challenge_pip_constraints_file"
    )
    def test_writes_derived_file_and_honors_overrides(self, mock_constraints):
        # With a challenge directory, a derived constraints file is written
        # there (numpy capped, others floored) honoring the override file.
        challenge_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, challenge_dir, ignore_errors=True)
        manifest_path = join(challenge_dir, "manifest.txt")
        with open(manifest_path, "w") as manifest:
            manifest.write("numpy==1.26.4\nscipy==1.11.4\ntqdm==4.67.1\n")
        mock_constraints.return_value = manifest_path
        with open(
            join(challenge_dir, "worker_constraint_overrides.txt"), "w"
        ) as overrides:
            overrides.write(
                "# darts-devkit needs newer scipy/tqdm\nscipy\ntqdm\n"
            )

        returned = configure_challenge_pip_environment(challenge_dir)

        self.assertTrue(returned.endswith("pip_constraints.effective.txt"))
        self.assertNotIn("PIP_CONSTRAINT", os.environ)
        self.assertNotIn("PIP_BUILD_CONSTRAINT", os.environ)
        with open(returned) as handle:
            body = handle.read()
        # numpy stays capped; relaxed packages are dropped entirely.
        self.assertIn("numpy>=1.26.4,<2", body)
        self.assertNotIn("scipy", body)
        self.assertNotIn("tqdm", body)

    @patch("scripts.workers.submission_worker.logger.warning")
    @patch(
        "scripts.workers.submission_worker.get_challenge_pip_constraints_file"
    )
    def test_write_failure_falls_back_to_exact_manifest(
        self, mock_constraints, mock_warning
    ):
        # If the derived constraints file cannot be written, installs must fall
        # back to the exact-pinned manifest (the strictest, safe outcome) and
        # the log must NOT claim the constraints were relaxed.
        challenge_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, challenge_dir, ignore_errors=True)
        manifest_path = join(challenge_dir, "manifest.txt")
        with open(manifest_path, "w") as manifest:
            manifest.write("numpy==1.26.4\nscipy==1.11.4\n")
        mock_constraints.return_value = manifest_path
        with open(
            join(challenge_dir, "worker_constraint_overrides.txt"), "w"
        ) as overrides:
            overrides.write("scipy\n")

        real_open = open

        def fail_on_effective_write(path, *args, **kwargs):
            if str(path).endswith("pip_constraints.effective.txt"):
                raise OSError("read-only file system")
            return real_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=fail_on_effective_write):
            returned = configure_challenge_pip_environment(challenge_dir)

        # Fell back to the exact manifest.
        self.assertEqual(returned, manifest_path)
        self.assertNotIn("PIP_CONSTRAINT", os.environ)
        self.assertNotIn("PIP_BUILD_CONSTRAINT", os.environ)
        # The relaxation warning must reflect that pins are still enforced.
        warnings = " ".join(
            str(call.args[0]) for call in mock_warning.call_args_list
        )
        self.assertIn("exact worker manifest is in force", warnings)
        self.assertIn("those pins are still enforced", warnings)
        self.assertNotIn("owns those versions", warnings)


class BuildChallengePipConstraintLinesTest(TestCase):
    MANIFEST = (
        "# header comment\n"
        "matplotlib==3.8.4\n"
        "numpy==1.26.4\n"
        "\n"
        "scipy==1.11.4\n"
        "tqdm==4.67.1  # progress bars\n"
    )

    def _manifest(self):
        handle = tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False
        )
        handle.write(self.MANIFEST)
        handle.close()
        self.addCleanup(os.remove, handle.name)
        return handle.name

    def test_numpy_capped_and_others_floored(self):
        lines = build_challenge_pip_constraint_lines(self._manifest(), set())

        self.assertIn("numpy>=1.26.4,<2", lines)
        self.assertIn("scipy>=1.11.4", lines)
        self.assertIn("tqdm>=4.67.1", lines)
        self.assertIn("matplotlib>=3.8.4", lines)
        # A floor (not an exact pin) is what lets darts-devkit pull
        # tqdm>=4.67.3 / scipy>=1.13.1 instead of failing to resolve.
        self.assertFalse(any("==" in line for line in lines))

    def test_relaxed_packages_are_dropped(self):
        lines = build_challenge_pip_constraint_lines(
            self._manifest(), {"scipy", "tqdm"}
        )

        joined = "\n".join(lines)
        self.assertIn("numpy>=1.26.4,<2", joined)
        self.assertNotIn("scipy", joined)
        self.assertNotIn("tqdm", joined)

    def test_comments_and_blank_lines_ignored(self):
        lines = build_challenge_pip_constraint_lines(self._manifest(), set())

        self.assertEqual(len(lines), 4)


class ReadChallengeConstraintOverridesTest(TestCase):
    def test_none_directory_returns_empty(self):
        self.assertEqual(read_challenge_constraint_overrides(None), set())

    def test_missing_file_returns_empty(self):
        empty_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty_dir, ignore_errors=True)
        self.assertEqual(read_challenge_constraint_overrides(empty_dir), set())

    def test_parses_names_specifiers_and_comments(self):
        challenge_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, challenge_dir, ignore_errors=True)
        with open(
            join(challenge_dir, "worker_constraint_overrides.txt"), "w"
        ) as handle:
            handle.write(
                "# relax the ones darts-devkit needs\n"
                "scipy\n"
                "tqdm>=4.67.3\n"
                "scikit_learn\n"
                "\n"
            )

        relaxed = read_challenge_constraint_overrides(challenge_dir)

        self.assertEqual(relaxed, {"scipy", "tqdm", "scikit-learn"})


class ExtractChallengeDataConstraintEnvTest(APITestCase):
    @patch("scripts.workers.submission_worker.ChallengeEvaluator")
    @patch("scripts.workers.submission_worker.download_and_extract_file")
    @patch("scripts.workers.submission_worker.download_and_extract_zip_file")
    @patch("scripts.workers.submission_worker.create_dir_as_python_package")
    @patch("scripts.workers.submission_worker.create_dir")
    @patch(
        "scripts.workers.submission_worker.os.path.isfile", return_value=False
    )
    @patch(
        "scripts.workers.submission_worker.configure_challenge_pip_environment"
    )
    def test_configures_pip_env_before_import(
        self,
        mock_configure,
        mock_isfile,
        mock_create_dir,
        mock_create_pkg,
        mock_zip,
        mock_file,
        mock_evaluator,
    ):
        # Fail if the challenge module is imported before the pip environment
        # is configured (the install() helper runs at import time).
        mock_configure.side_effect = lambda *args, **kwargs: (
            mock_evaluator.assert_not_called()
        )

        challenge = MagicMock()
        challenge.id = 356
        challenge.evaluation_script.url = "http://server/eval.zip"
        phase = MagicMock()
        phase.id = 1
        phase.test_annotation.url = "http://server/ann.txt"
        phase.test_annotation.name = "ann.txt"

        extract_challenge_data(challenge, [phase])

        # Now called with the extracted challenge directory so the derived
        # constraints (and any per-challenge override file) can be built.
        mock_configure.assert_called_once()
        (constraint_arg,) = mock_configure.call_args[0]
        self.assertTrue(constraint_arg.endswith("challenge_356"))
        mock_evaluator.assert_called_once()


class SerializeSubmissionArtifactTest(TestCase):
    def test_none_and_empty(self):
        self.assertEqual(serialize_submission_artifact(None), "")
        self.assertEqual(serialize_submission_artifact(""), "")

    def test_string_passthrough(self):
        self.assertEqual(serialize_submission_artifact("already"), "already")

    def test_bytes_decoded(self):
        self.assertEqual(serialize_submission_artifact(b"logs"), "logs")

    def test_dict_json_serialized(self):
        serialized = serialize_submission_artifact({"foo": "bar", "n": 1})
        self.assertEqual(json.loads(serialized), {"foo": "bar", "n": 1})

    def test_list_json_serialized(self):
        serialized = serialize_submission_artifact([1, "a"])
        self.assertEqual(json.loads(serialized), [1, "a"])

    def test_non_json_native_uses_default_str(self):
        class Weird:
            def __str__(self):
                return "weird-value"

        serialized = serialize_submission_artifact({"x": Weird()})
        self.assertIn("weird-value", serialized)


class RunSubmissionArtifactPersistenceTest(BaseAPITestClass):
    def _setup_phase_map(self):
        PHASE_ANNOTATION_FILE_NAME_MAP[self.challenge.id] = {
            self.challenge_phase.id: "dummy_annotation.txt"
        }

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    def test_interruption_during_artifact_upload_leaves_recoverable_run(
        self, scripts
    ):
        self._setup_phase_map()
        self.challenge_phase.disable_logs = True
        self.submission.challenge_phase.challenge.remote_evaluation = False
        scorer = scripts.__getitem__.return_value.evaluate
        scorer.return_value = {"result": [], "submission_result": {"score": 1}}
        with patch.object(
            self.submission.submission_metadata_file,
            "save",
            side_effect=SystemExit,
        ), self.assertRaises(SystemExit):
            run_submission(
                self.challenge.id,
                self.challenge_phase,
                self.submission,
                "example",
            )
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.RUNNING)
        self.assertIsNone(self.submission.completed_at)
        self.assertTrue(self.submission.submission_result_file)
        self.assertFalse(self.submission.submission_metadata_file)
        run_submission(
            self.challenge.id, self.challenge_phase, self.submission, "example"
        )
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.FINISHED)
        self.assertTrue(self.submission.submission_result_file)
        self.assertTrue(self.submission.submission_metadata_file)

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    def test_partial_artifact_failure_keeps_each_completed_upload(
        self, scripts
    ):
        self._setup_phase_map()
        self.challenge_phase.disable_logs = False
        self.submission.challenge_phase.challenge.remote_evaluation = False
        scorer = scripts.__getitem__.return_value.evaluate
        scorer.return_value = {"result": [], "submission_result": {"score": 1}}
        with patch.object(
            self.submission.submission_metadata_file,
            "save",
            side_effect=OSError,
        ):
            run_submission(
                self.challenge.id,
                self.challenge_phase,
                self.submission,
                "example",
            )
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.FINISHED)
        self.assertTrue(self.submission.submission_result_file)
        self.assertTrue(self.submission.output)
        self.assertFalse(self.submission.submission_metadata_file)

        self.submission.stdout_file = None
        self.submission.status = Submission.SUBMITTED
        self.submission.save()
        scorer.side_effect = ValueError
        with patch.object(
            self.submission.stderr_file, "save", side_effect=OSError
        ):
            run_submission(
                self.challenge.id,
                self.challenge_phase,
                self.submission,
                "example",
            )
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.FAILED)
        self.assertTrue(self.submission.stdout_file)
        self.assertFalse(self.submission.stderr_file)

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    def test_managed_outputs_carry_retention_before_terminal_commit(
        self, scripts
    ):
        self._setup_phase_map()
        self.challenge_phase.disable_logs = False
        self.submission.challenge_phase.challenge.remote_evaluation = False
        writes = []

        class CaptureStorage(S3Boto3Storage):
            object_parameters = {"CacheControl": "private"}
            bucket = MagicMock()

            def _save_content(self, obj, content, parameters):
                writes.append(parameters)

        storage = CaptureStorage()
        for field in (
            self.submission.stdout_file,
            self.submission.submission_result_file,
            self.submission.submission_metadata_file,
        ):
            field.storage = storage
        scripts.__getitem__.return_value.evaluate.return_value = {"result": []}

        def stop_after_uploads(*args, **kwargs):
            if "completed_at" in kwargs.get("update_fields", ()):
                raise RuntimeError("interrupted")
            return original(*args, **kwargs)

        original = self.submission.save
        with patch(
            "jobs.s3_retention.should_tag_submission_artifacts",
            return_value=True,
        ), patch.object(
            self.submission, "save", side_effect=stop_after_uploads
        ), self.assertRaisesRegex(RuntimeError, "interrupted"):
            run_submission(
                self.challenge.id,
                self.challenge_phase,
                self.submission,
                "example",
            )
        self.assertEqual(len(writes), 3)
        for parameters in writes:
            tags = parse_qs(parameters["Tagging"])
            self.assertEqual(tags["submission-id"], [str(self.submission.pk)])
            self.assertEqual(
                tags["retention-tier"],
                [self.challenge_phase.submission_artifact_retention_policy],
            )
            self.assertEqual(parameters["CacheControl"], "private")
        self.assertEqual(
            storage.object_parameters, {"CacheControl": "private"}
        )

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    def test_replaced_run_cannot_publish_a_late_result(self, scripts):
        self._setup_phase_map()
        self.submission.challenge_phase.challenge.remote_evaluation = False
        self.challenge_phase.disable_logs = True
        replacement = timezone.now() + timedelta(seconds=1)

        def score(*args, **kwargs):
            Submission.objects.filter(pk=self.submission.pk).update(
                started_at=replacement
            )
            return {"result": []}

        scripts.__getitem__.return_value.evaluate.side_effect = score
        with self.assertRaisesRegex(RuntimeError, "changed during evaluation"):
            run_submission(
                self.challenge.id,
                self.challenge_phase,
                self.submission,
                "example",
            )
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.started_at, replacement)
        self.assertEqual(self.submission.status, Submission.RUNNING)
        self.assertFalse(self.submission.submission_result_file)

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    @patch("scripts.workers.submission_worker.LeaderboardData")
    @patch("scripts.workers.submission_worker.ChallengePhaseSplit.objects.get")
    def test_dict_metadata_still_persists_stdout_and_result_files(
        self,
        mock_cps_get,
        mock_leaderboard_data,
        mock_rmtree,
        mock_evaluation_scripts,
    ):
        """Dict submission_metadata used to TypeError in ContentFile and skip
        all artifact uploads after status was already marked finished."""
        self._setup_phase_map()
        submission = self.submission
        # remote_evaluation is read from submission.challenge_phase.challenge;
        # disable_logs is read from the challenge_phase arg to run_submission.
        submission.challenge_phase.challenge.remote_evaluation = False
        self.challenge_phase.disable_logs = False

        mock_evaluation_scripts.__getitem__.return_value.evaluate.return_value = {
            "result": [{"split_codename_1": {"key1": 10}}],
            "submission_result": {"score": 10},
            "submission_metadata": {"foo": "bar", "split": "dev"},
        }

        mock_cps = MagicMock()
        mock_cps.leaderboard = MagicMock()
        mock_cps.dataset_split.codename = "split_codename_1"
        mock_cps_get.return_value = mock_cps

        temp_run_dir = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission.id), "run"
        )
        os.makedirs(temp_run_dir, exist_ok=True)
        # A retry must start with empty logs, even after a failed cleanup.
        with open(join(temp_run_dir, "temp_stdout.txt"), "w") as fh:
            fh.write("previous run\n")

        evaluator = mock_evaluation_scripts.__getitem__.return_value.evaluate

        submission.is_public = False
        submission.save(update_fields=["is_public"])
        selected_at = timezone.now()

        def score(*args, stdout, **kwargs):
            Submission.objects.filter(pk=submission.pk).update(
                is_public=True, when_made_public=selected_at
            )
            stdout.write("eval stdout")
            return evaluator.return_value

        evaluator.side_effect = score

        run_submission(
            self.challenge.id,
            self.challenge_phase,
            submission,
            "dummy/path",
        )

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.FINISHED)
        self.assertTrue(submission.is_public)
        self.assertEqual(submission.when_made_public, selected_at)
        self.assertTrue(bool(submission.stdout_file.name))
        self.assertTrue(bool(submission.submission_result_file.name))
        self.assertTrue(bool(submission.submission_metadata_file.name))
        self.assertEqual(b"eval stdout", submission.stdout_file.read())
        self.assertEqual(
            json.loads(submission.submission_metadata_file.read().decode()),
            {"foo": "bar", "split": "dev"},
        )
        self.assertEqual(
            json.loads(submission.submission_result_file.read().decode()),
            {"score": 10},
        )

    @patch("scripts.workers.submission_worker.EVALUATION_SCRIPTS")
    @patch("scripts.workers.submission_worker.shutil.rmtree")
    @patch("scripts.workers.submission_worker.LeaderboardData")
    @patch("scripts.workers.submission_worker.ChallengePhaseSplit.objects.get")
    @patch(
        "scripts.workers.submission_worker.enqueue_submission_artifact_retention_tagging",
        side_effect=[None, RuntimeError("tagging boom")],
    )
    def test_result_artifact_failure_still_persists_stdout(
        self,
        mock_enqueue,
        mock_cps_get,
        mock_leaderboard_data,
        mock_rmtree,
        mock_evaluation_scripts,
    ):
        """Failures while saving/tagging result files must not drop stdout."""
        self._setup_phase_map()
        submission = self.submission
        # remote_evaluation is read from submission.challenge_phase.challenge;
        # disable_logs is read from the challenge_phase arg to run_submission.
        submission.challenge_phase.challenge.remote_evaluation = False
        self.challenge_phase.disable_logs = False

        mock_evaluation_scripts.__getitem__.return_value.evaluate.return_value = {
            "result": [{"split_codename_1": {"key1": 10}}],
            "submission_result": {"score": 10},
            "submission_metadata": {"foo": "bar"},
        }

        mock_cps = MagicMock()
        mock_cps.leaderboard = MagicMock()
        mock_cps.dataset_split.codename = "split_codename_1"
        mock_cps_get.return_value = mock_cps

        temp_run_dir = join(
            SUBMISSION_DATA_DIR.format(submission_id=submission.id), "run"
        )
        os.makedirs(temp_run_dir, exist_ok=True)
        # A retry must start with empty logs, even after a failed cleanup.
        with open(join(temp_run_dir, "temp_stdout.txt"), "w") as fh:
            fh.write("previous run\n")

        evaluator = mock_evaluation_scripts.__getitem__.return_value.evaluate

        def score(*args, stdout, **kwargs):
            stdout.write("kept stdout")
            return evaluator.return_value

        evaluator.side_effect = score

        run_submission(
            self.challenge.id,
            self.challenge_phase,
            submission,
            "dummy/path",
        )

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.FINISHED)
        self.assertTrue(bool(submission.stdout_file.name))
        self.assertEqual(b"kept stdout", submission.stdout_file.read())
        # Second enqueue (result/metadata tagging) must have raised after
        # result files were already saved; stdout must still be present.
        self.assertEqual(mock_enqueue.call_count, 2)
        self.assertTrue(bool(submission.submission_result_file.name))
