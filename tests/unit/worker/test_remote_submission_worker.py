import logging
import os
import signal
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, mock_open, patch

import requests

import scripts.workers.remote_submission_worker as worker_mod
from scripts.workers.remote_submission_worker import (
    CHALLENGE_DATA_BASE_DIR,
    SUBMISSION_DATA_DIR,
    SUBMISSION_INPUT_FILE_PATH,
    ExecutionTimeLimitExceeded,
    GracefulKiller,
    alarm_handler,
    download_and_extract_zip_file,
    extract_challenge_data,
    extract_submission_data,
    load_challenge,
    make_request,
    process_submission_message,
    read_file_content,
    run_submission,
)

logger = logging.getLogger()


class TestGracefulKiller(unittest.TestCase):
    def test_initial_state(self):
        killer = GracefulKiller()
        self.assertFalse(killer.kill_now, "kill_now should be False initially")

    def test_exit_gracefully(self):
        killer = GracefulKiller()
        killer.exit_gracefully(signum=signal.SIGINT, frame=None)
        self.assertTrue(
            killer.kill_now, "kill_now should be True after signal is received"
        )

    def test_signal_handlers(self):
        killer = GracefulKiller()
        self.assertEqual(
            signal.getsignal(signal.SIGINT), killer.exit_gracefully
        )
        self.assertEqual(
            signal.getsignal(signal.SIGTERM), killer.exit_gracefully
        )


class TestAlarmHandler(unittest.TestCase):
    def test_alarm_handler(self):
        with self.assertRaises(ExecutionTimeLimitExceeded):
            alarm_handler(signum=signal.SIGALRM, frame=None)


class TestDownloadAndExtractZipFile(unittest.TestCase):
    @patch("requests.get")
    @patch("builtins.open", new_callable=mock_open)
    @patch("zipfile.ZipFile")
    @patch("os.remove")
    def test_successful_download_and_extraction(
        self, mock_remove, mock_zipfile, mock_open, mock_get
    ):
        # Simulate a successful file download
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b"Test content"

        download_and_extract_zip_file(
            "http://example.com/test.zip",
            "/path/to/download.zip",
            "/path/to/extract/",
        )

        mock_open.assert_called_once_with("/path/to/download.zip", "wb")
        mock_open().write.assert_called_once_with(b"Test content")
        mock_zipfile.assert_called_once_with("/path/to/download.zip", "r")
        mock_zipfile().extractall.assert_called_once_with(
            os.path.realpath("/path/to/extract/")
        )
        mock_remove.assert_called_once_with("/path/to/download.zip")

    @patch("requests.get")
    @patch("os.remove")
    def test_download_failure(self, mock_remove, mock_get):
        # Simulate a failed file download
        mock_get.side_effect = Exception("X-Amz-Signature=private-download")

        with self.assertLogs(logger, level="ERROR") as log:
            with self.assertRaises(RuntimeError):
                download_and_extract_zip_file(
                    "http://example.com/test.zip?X-Amz-Signature=private-download",
                    "/path/to/download.zip",
                    "/path/to/extract/",
                )
            self.assertIn(
                "Failed to fetch worker input (Exception)", log.output[0]
            )
            self.assertNotIn("private-download", log.output[0])

        mock_remove.assert_not_called()

    @patch("requests.get")
    def test_an_expired_link_stops_the_worker(self, mock_get):
        mock_get.return_value.status_code = 403

        with self.assertRaisesRegex(RuntimeError, "download failed"):
            download_and_extract_zip_file("link", "a.zip", "a/")

    @patch("requests.get")
    @patch("builtins.open", new_callable=mock_open)
    @patch("zipfile.ZipFile")
    @patch("os.remove")
    def test_file_removal_failure(
        self, mock_remove, mock_zipfile, mock_open, mock_get
    ):
        # Simulate a successful file download and extraction, but removal fails
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b"Test content"
        mock_remove.side_effect = Exception("File removal error")

        with self.assertLogs(logger, level="ERROR") as log:
            download_and_extract_zip_file(
                "http://example.com/test.zip",
                "/path/to/download.zip",
                "/path/to/extract/",
            )
            self.assertIn(
                "Failed to remove zip file /path/to/download.zip, error File removal error",
                log.output[0],
            )

        mock_open().write.assert_called_once_with(b"Test content")
        mock_zipfile().extractall.assert_called_once_with(
            os.path.realpath("/path/to/extract/")
        )


class TestLoadChallenge(unittest.TestCase):
    @patch.object(worker_mod.time, "sleep")
    @patch.object(worker_mod, "make_request")
    def test_annotation_throttle_waits_for_the_same_phase(
        self, request, sleep
    ):
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "7"
        limited = requests.HTTPError(response=response)
        grant = {"test_annotation": "https://files.invalid/test.txt"}
        request.side_effect = [limited, grant]
        self.assertEqual(
            worker_mod.get_challenge_phases_by_challenge_pk(
                1, annotation_for=2
            ),
            grant,
        )
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        sleep.assert_called_once_with(7)
        request.side_effect = limited
        sleep.reset_mock()
        with self.assertRaises(requests.HTTPError):
            worker_mod.get_challenge_phases_by_challenge_pk(1)
        self.assertEqual(sleep.call_count, 3)
        response.status_code = 403
        sleep.reset_mock()
        with self.assertRaises(requests.HTTPError):
            worker_mod.get_challenge_phases_by_challenge_pk(1)
        sleep.assert_not_called()

    @patch.object(worker_mod, "GracefulKiller")
    @patch.object(worker_mod, "create_dir_as_python_package")
    @patch.object(worker_mod, "load_challenge")
    @patch.object(worker_mod.time, "sleep")
    @patch.object(worker_mod, "get_message_from_sqs_queue")
    @patch.object(worker_mod, "get_submission_by_pk")
    @patch.object(worker_mod, "delete_message_from_sqs_queue")
    @patch.object(worker_mod, "process_submission_message")
    def test_terminal_or_superseded_delivery_is_acknowledged_without_running(
        self, process, delete, submission, receive, sleep, load, create, killer
    ):
        killer.return_value.kill_now = True
        receive.return_value = {
            "body": {"submission_pk": 1, "evaluation_attempt": 0},
            "receipt_handle": "message",
        }
        for state, attempt in (
            ("failed", 0),
            ("finished", 0),
            ("resuming", 1),
        ):
            submission.return_value = {
                "status": state,
                "evaluation_attempt": attempt,
            }
            worker_mod.main()
            process.assert_not_called()
            delete.assert_called_once_with("message")
            delete.reset_mock()

    @patch.object(worker_mod, "GracefulKiller")
    @patch.object(worker_mod, "create_dir_as_python_package")
    @patch.object(worker_mod, "load_challenge")
    @patch.object(worker_mod.time, "sleep")
    @patch.object(worker_mod, "get_message_from_sqs_queue")
    @patch.object(worker_mod, "get_submission_by_pk")
    @patch.object(worker_mod, "delete_message_from_sqs_queue")
    @patch.object(worker_mod, "process_submission_message")
    def test_acknowledge_only_after_successful_processing(
        self, process, delete, submission, receive, sleep, load, create, killer
    ):
        killer.return_value.kill_now = True
        receive.return_value = {
            "body": {"submission_pk": 1},
            "receipt_handle": "message",
        }
        submission.return_value = {"status": "submitted"}
        process.side_effect = [
            RuntimeError("Worker file download failed"),
            None,
        ]
        worker_mod.main()
        delete.assert_not_called()
        worker_mod.main()
        self.assertEqual(process.call_count, 2)
        delete.assert_called_once_with("message")

    @patch(
        "scripts.workers.remote_submission_worker.get_challenge_by_queue_name"
    )
    @patch(
        "scripts.workers.remote_submission_worker.get_challenge_phases_by_challenge_pk"
    )
    @patch("scripts.workers.remote_submission_worker.extract_challenge_data")
    @patch(
        "scripts.workers.remote_submission_worker.create_dir_as_python_package"
    )
    def test_successful_load_challenge(
        self,
        mock_create_dir,
        mock_extract_data,
        mock_get_phases,
        mock_get_challenge,
    ):
        # Mock the challenge and phases data
        mock_challenge = {
            "id": 1,
            "evaluation_script": "http://example.com/evaluation_script.zip",
        }
        # The first link may expire while the worker waits for the phases.
        mock_get_challenge.side_effect = [
            {**mock_challenge, "evaluation_script": "expired"},
            mock_challenge,
        ]
        mock_get_phases.return_value = [
            {"id": 1, "test_annotation": "http://example.com/annotation.txt"}
        ]

        calls = Mock()
        calls.attach_mock(mock_get_challenge, "challenge")
        calls.attach_mock(mock_get_phases, "phases")
        calls.attach_mock(mock_extract_data, "extract")

        load_challenge()

        self.assertEqual(
            [name for name, _, _ in calls.mock_calls],
            ["challenge", "phases", "challenge", "extract"],
        )
        mock_create_dir.assert_called_once_with(CHALLENGE_DATA_BASE_DIR)
        mock_get_phases.assert_called_once_with(1)
        mock_extract_data.assert_called_once_with(
            mock_challenge, mock_get_phases.return_value
        )

    @patch(
        "scripts.workers.remote_submission_worker.get_challenge_by_queue_name"
    )
    @patch(
        "scripts.workers.remote_submission_worker.create_dir_as_python_package"
    )
    def test_load_challenge_exception(
        self, mock_create_dir, mock_get_challenge
    ):
        # Simulate an exception when fetching the challenge
        mock_get_challenge.side_effect = Exception("Challenge not found")

        with self.assertLogs(logger, level="ERROR") as log:
            with self.assertRaises(Exception):
                load_challenge()
            self.assertIn("Failed to load the challenge", log.output[0])

        mock_create_dir.assert_called_once_with(CHALLENGE_DATA_BASE_DIR)


class TestExtractChallengeData(unittest.TestCase):
    @patch.object(worker_mod, "create_dir_as_python_package")
    @patch.object(worker_mod, "create_dir")
    @patch.object(worker_mod, "ChallengeEvaluator")
    @patch.object(worker_mod, "download_and_extract_zip_file")
    @patch.object(worker_mod, "get_challenge_phases_by_challenge_pk")
    @patch.object(worker_mod, "download_and_extract_file")
    def test_retry_an_unavailable_phase_with_a_fresh_download(
        self, download, fetch, archive, evaluator, mkdir, package
    ):
        fetch.side_effect = [
            RuntimeError,
            {"test_annotation": "https://files.invalid/other.txt"},
            {"test_annotation": "https://files.invalid/new.txt"},
        ]
        with patch.dict(
            worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP, {1: {2: "old.txt"}}
        ), patch.dict(worker_mod.EVALUATION_SCRIPTS, clear=True):
            extract_challenge_data(
                {
                    "id": 1,
                    "evaluation_script": "https://files.invalid/code.zip",
                },
                [{"id": pk, "request_annotation": True} for pk in (2, 3)],
            )
            self.assertIn(1, worker_mod.EVALUATION_SCRIPTS)
            annotations = worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP[1]
            self.assertEqual(annotations, {3: "other.txt"})
            with patch.object(
                worker_mod,
                "update_submission_status",
                side_effect=RuntimeError,
            ) as status, self.assertRaises(RuntimeError):
                run_submission(1, {"id": 2}, {"id": 4}, "input.txt", True)
            status.assert_called_once()
            fetch.assert_called_with(1, annotation_for=2)
            self.assertEqual(annotations[2], "new.txt")
            self.assertEqual(download.call_count, 2)

    @patch.object(worker_mod, "create_dir_as_python_package")
    @patch.object(worker_mod, "create_dir")
    @patch.object(worker_mod, "ChallengeEvaluator")
    @patch.object(worker_mod, "download_and_extract_zip_file")
    @patch.object(worker_mod, "make_request")
    @patch.object(worker_mod, "download_and_extract_file")
    def test_fetch_each_annotation_after_archive_and_previous_download(
        self, download, request, archive, evaluator, mkdir, package
    ):
        events = []
        archive.side_effect = lambda *args: events.append("archive")

        def authorize(url, method):
            self.assertEqual(method, "GET")
            phase_id = url.split("annotation_for=")[-1]
            self.assertTrue(
                url.endswith(
                    "/challenges/1235/phases/?annotation_for=" + phase_id
                )
            )
            events.append("authorize " + phase_id)
            return {
                "test_annotation": f"https://files.invalid/{phase_id}.json?expires=300"
            }

        request.side_effect = authorize
        download.side_effect = lambda url, path: events.append(
            os.path.basename(path)
        )
        self.addCleanup(worker_mod.EVALUATION_SCRIPTS.pop, 1235, None)
        self.addCleanup(
            worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP.pop, 1235, None
        )
        extract_challenge_data(
            {
                "id": 1235,
                "evaluation_script": "https://files.invalid/code.zip",
            },
            [{"id": phase, "request_annotation": True} for phase in (1, 2)],
        )
        self.assertEqual(
            events,
            ["archive", "authorize 1", "1.json", "authorize 2", "2.json"],
        )

    def test_worker_negotiates_private_files(self):
        self.assertEqual(
            worker_mod.get_request_headers()["X-EvalAI-Worker-Files"], "1"
        )

    @patch("scripts.workers.remote_submission_worker.requests.get")
    def test_rejected_file_download_stops_evaluation(self, get):
        get.return_value.status_code = 403
        with self.assertRaisesRegex(
            RuntimeError, "Worker file download failed"
        ):
            worker_mod.download_and_extract_file(
                "https://files.invalid/annotation", "unused"
            )

    @patch(
        "scripts.workers.remote_submission_worker.download_and_extract_file"
    )
    @patch(
        "scripts.workers.remote_submission_worker.download_and_extract_zip_file"
    )
    @patch("scripts.workers.remote_submission_worker.ChallengeEvaluator")
    @patch("scripts.workers.remote_submission_worker.create_dir")
    @patch(
        "scripts.workers.remote_submission_worker.create_dir_as_python_package"
    )
    def test_annotation_filename_excludes_query_parameters(self, *mocks):
        challenge = {
            "id": 1234,
            "evaluation_script": "https://files.invalid/code.zip",
        }
        phases = [
            {
                "id": 1,
                "test_annotation": "https://files.invalid/labels.json?expires=300",
            }
        ]
        self.addCleanup(worker_mod.EVALUATION_SCRIPTS.pop, 1234, None)
        self.addCleanup(
            worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP.pop, 1234, None
        )
        extract_challenge_data(challenge, phases)
        self.assertEqual(
            worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP[1234][1], "labels.json"
        )

    @patch(
        "scripts.workers.remote_submission_worker.download_and_extract_file"
    )
    @patch(
        "scripts.workers.remote_submission_worker.download_and_extract_zip_file"
    )
    @patch("scripts.workers.remote_submission_worker.ChallengeEvaluator")
    @patch("scripts.workers.remote_submission_worker.create_dir")
    @patch(
        "scripts.workers.remote_submission_worker.create_dir_as_python_package"
    )
    def test_extract_challenge_data_import_exception(
        self,
        mock_create_dir_as_pkg,
        mock_create_dir,
        mock_evaluator,
        mock_download_zip,
        mock_download_file,
    ):
        # Mock the challenge and phases data
        mock_challenge = {
            "id": 1,
            "evaluation_script": "http://example.com/evaluation_script.zip",
        }
        mock_phases = [
            {"id": 1, "test_annotation": "http://example.com/annotation.txt"}
        ]

        # Simulate an exception during import
        mock_evaluator.side_effect = ImportError("Import failed")

        with self.assertLogs(logger, level="ERROR") as log:
            with self.assertRaises(ImportError):
                extract_challenge_data(mock_challenge, mock_phases)
            self.assertIn(
                "Exception raised while creating Python module for challenge_id: 1",
                log.output[0],
            )

        mock_create_dir_as_pkg.assert_called_once_with(
            os.path.join(CHALLENGE_DATA_BASE_DIR, "challenge_1")
        )

        mock_download_file.assert_called_once()
        mock_download_zip.assert_called_once()

    @patch(
        "scripts.workers.remote_submission_worker.download_and_extract_file"
    )
    @patch(
        "scripts.workers.remote_submission_worker.download_and_extract_zip_file"
    )
    @patch("scripts.workers.remote_submission_worker.ChallengeEvaluator")
    @patch("scripts.workers.remote_submission_worker.create_dir")
    @patch(
        "scripts.workers.remote_submission_worker.create_dir_as_python_package"
    )
    def test_successful_extract_challenge_data(
        self,
        mock_create_dir_as_pkg,
        mock_create_dir,
        mock_evaluator,
        mock_download_zip,
        mock_download_file,
    ):
        # Mock the challenge and phases data
        mock_challenge = {
            "id": 1,
            "evaluation_script": "http://example.com/evaluation_script.zip",
        }
        mock_phases = [
            {"id": 1, "test_annotation": "http://example.com/annotation.txt"}
        ]

        extract_challenge_data(mock_challenge, mock_phases)

        mock_create_dir_as_pkg.assert_called_once_with(
            os.path.join(CHALLENGE_DATA_BASE_DIR, "challenge_1")
        )

        mock_download_file.assert_called_once()
        mock_download_zip.assert_called_once()
        mock_evaluator.assert_called_once()

    @patch(
        "scripts.workers.remote_submission_worker.get_challenge_by_queue_name"
    )
    @patch(
        "scripts.workers.remote_submission_worker.get_challenge_phase_by_pk"
    )
    @patch("scripts.workers.remote_submission_worker.extract_submission_data")
    @patch("scripts.workers.remote_submission_worker.run_submission")
    def test_process_submission_message_success(
        self,
        mock_run_submission,
        mock_extract_submission_data,
        mock_get_challenge_phase_by_pk,
        mock_get_challenge_by_queue_name,
    ):
        # Mock data
        mock_message = {"challenge_pk": 1, "phase_pk": 2, "submission_pk": 3}
        mock_submission_instance = {
            "input_file": "https://example.com/file.txt?download=test"
        }
        mock_challenge = {"remote_evaluation": True}
        mock_challenge_phase = Mock()

        # Mocking return values
        mock_extract_submission_data.return_value = mock_submission_instance
        mock_get_challenge_by_queue_name.return_value = mock_challenge
        mock_get_challenge_phase_by_pk.return_value = mock_challenge_phase

        # Call the function
        process_submission_message(mock_message)

        # Assertions to ensure all functions are called with correct parameters
        mock_extract_submission_data.assert_called_once_with(3, None)
        mock_get_challenge_by_queue_name.assert_called_once()
        mock_get_challenge_phase_by_pk.assert_called_once_with(1, 2)
        mock_run_submission.assert_called_once()
        self.assertEqual(
            os.path.basename(mock_run_submission.call_args[0][3]), "file.txt"
        )

    @patch("scripts.workers.remote_submission_worker.extract_submission_data")
    def test_process_submission_message_no_submission_instance(
        self, mock_extract_submission_data
    ):
        # Mock data
        mock_message = {"challenge_pk": 1, "phase_pk": 2, "submission_pk": 3}

        # Mocking return values
        mock_extract_submission_data.return_value = None

        # Call the function and expect it to return early
        result = process_submission_message(mock_message)
        self.assertIsNone(result)
        mock_extract_submission_data.assert_called_once_with(3, None)

    @patch("scripts.workers.remote_submission_worker.requests.get")
    @patch("scripts.workers.remote_submission_worker.get_request_headers")
    @patch("scripts.workers.remote_submission_worker.logger")
    def test_make_request_get_exception(
        self, mock_logger, mock_get_request_headers, mock_requests_get
    ):
        # Mock data
        url = "http://example.com"
        method = "GET"

        # Mock the request to raise an exception
        mock_requests_get.side_effect = requests.exceptions.RequestException(
            "Connection error"
        )

        # Ensure logger.info is called and exception is raised
        with self.assertRaises(requests.exceptions.RequestException):
            make_request(url, method)

        # Check if logger.info was called
        mock_logger.info.assert_called_once_with(
            "The worker is not able to establish connection with EvalAI"
        )

    @patch("scripts.workers.remote_submission_worker.requests.patch")
    @patch("scripts.workers.remote_submission_worker.get_request_headers")
    @patch("scripts.workers.remote_submission_worker.logger")
    def test_make_request_patch_request_exception(
        self, mock_logger, mock_get_request_headers, mock_requests_patch
    ):
        # Mock data
        url = "http://example.com"
        method = "PATCH"
        data = {"key": "value"}

        # Mock the request to raise an exception
        mock_requests_patch.side_effect = requests.exceptions.RequestException(
            "Connection error"
        )

        # Ensure logger.info is called and exception is raised
        with self.assertRaises(requests.exceptions.RequestException):
            make_request(url, method, data=data)

        # Check if logger.info was called
        mock_logger.info.assert_called_once_with(
            "The worker is not able to establish connection with EvalAI"
        )

    @patch("scripts.workers.remote_submission_worker.requests.post")
    @patch("scripts.workers.remote_submission_worker.get_request_headers")
    @patch("scripts.workers.remote_submission_worker.logger")
    def test_make_request_post_request_exception(
        self, mock_logger, mock_get_request_headers, mock_requests_post
    ):
        # Mock data
        url = "http://example.com"
        method = "POST"
        data = {"key": "value"}

        # Mock the request to raise an exception
        mock_requests_post.side_effect = requests.exceptions.RequestException(
            "Connection error"
        )

        # Ensure logger.info is called and exception is raised
        with self.assertRaises(requests.exceptions.RequestException):
            make_request(url, method, data=data)

        # Check if logger.info was called
        mock_logger.info.assert_called_once_with(
            "The worker is not able to establish connection with EvalAI"
        )

    @patch("builtins.open", new_callable=mock_open, read_data="some content")
    def test_read_file_content_normal(self, mock_open):
        # Test reading a file with some content
        file_path = "test_file.txt"
        result = read_file_content(file_path)
        self.assertEqual(result, "some content")
        mock_open.assert_called_once_with(file_path, "r")

    @patch("builtins.open", new_callable=mock_open, read_data="")
    def test_read_file_content_empty(self, mock_open):
        # Test reading an empty file
        file_path = "test_empty_file.txt"
        result = read_file_content(file_path)
        self.assertEqual(result, " ")
        mock_open.assert_called_once_with(file_path, "r")

    @patch("builtins.open", side_effect=FileNotFoundError)
    def test_read_file_content_file_not_found(self, mock_open):
        # Test reading a file that does not exist
        file_path = "non_existent_file.txt"
        with self.assertRaises(FileNotFoundError):
            read_file_content(file_path)


class TestExtractSubmissionDataNoSubmission(unittest.TestCase):
    @patch("scripts.workers.remote_submission_worker.get_submission_by_pk")
    @patch("scripts.workers.remote_submission_worker.logger")
    @patch("scripts.workers.remote_submission_worker.traceback")
    def test_extract_submission_data_no_submission(
        self, mock_traceback, mock_logger, mock_get_submission_by_pk
    ):
        mock_get_submission_by_pk.return_value = None

        result = extract_submission_data(123)

        mock_logger.critical.assert_called_once_with(
            "Submission {} does not exist".format(123)
        )
        mock_traceback.print_exc.assert_not_called()
        assert result is None


class TestExtractSubmissionDataHappyPath(unittest.TestCase):
    @patch(
        "scripts.workers.remote_submission_worker.download_and_extract_file"
    )
    @patch(
        "scripts.workers.remote_submission_worker.create_dir_as_python_package"
    )
    @patch("scripts.workers.remote_submission_worker.get_submission_by_pk")
    def test_extract_submission_data_happy_path(
        self, mock_get_submission_by_pk, mock_create_dir, mock_download_file
    ):
        url = "https://example.com/tmp/input.txt?download=test"
        submission = {"id": 42, "input_file": url}
        mock_get_submission_by_pk.return_value = submission

        result = extract_submission_data(42)

        submission_data_directory = SUBMISSION_DATA_DIR.format(
            submission_id=42
        )
        submission_input_file_name = os.path.basename("/tmp/input.txt")
        submission_input_file_path = SUBMISSION_INPUT_FILE_PATH.format(
            submission_id=42, input_file=submission_input_file_name
        )

        mock_create_dir.assert_called_once_with(submission_data_directory)
        mock_download_file.assert_called_once_with(
            url, submission_input_file_path
        )
        assert result == submission


class TestMakeRequestExceptions(unittest.TestCase):
    # These two previously asserted UnboundLocalError, pinning a bug: the PUT
    # handler referenced `response` (which is unbound when requests.put()
    # itself raises) inside a log message that also used `{}` with the `%`
    # operator. The handler destroyed the original exception before it could
    # propagate. Now the caller sees the real error, matching the GET, PATCH
    # and POST branches.
    @patch("scripts.workers.remote_submission_worker.logger")
    @patch("scripts.workers.remote_submission_worker.requests.put")
    def test_make_request_put_request_exception(self, mock_put, mock_logger):
        # requests.put() fails outright, so `response` is never bound. This is
        # the case the old handler could not survive.
        transport_error = requests.exceptions.RequestException()
        mock_put.side_effect = transport_error

        with self.assertRaises(requests.exceptions.RequestException) as raised:
            make_request("http://test-url", "PUT", data={})

        # Identity, not just type: the caller must see the original exception,
        # not one the handler manufactured while losing the cause.
        self.assertIs(raised.exception, transport_error)
        # The handler also has to survive long enough to log; that is what
        # broke when it referenced the unbound `response`.
        mock_logger.exception.assert_not_called()
        mock_logger.info.assert_called_once_with(
            "Failed to report submission result"
        )

    @patch("scripts.workers.remote_submission_worker.logger")
    @patch("scripts.workers.remote_submission_worker.requests.put")
    def test_make_request_put_http_error(self, mock_put, mock_logger):
        # The realistic path for an HTTP error: the request itself succeeds and
        # raise_for_status() raises, so `response` is bound here. HTTPError
        # subclasses RequestException, so the first handler catches it and
        # re-raises unchanged -- which is why the `except HTTPError` clause
        # below it in make_request() is unreachable.
        http_error = requests.exceptions.HTTPError()
        mock_put.return_value.raise_for_status.side_effect = http_error

        with self.assertRaises(requests.exceptions.HTTPError) as raised:
            make_request("http://test-url", "PUT", data={})

        self.assertIs(raised.exception, http_error)
        mock_put.return_value.raise_for_status.assert_called_once()
        mock_logger.exception.assert_not_called()
        mock_logger.info.assert_called_once_with(
            "Failed to report submission result"
        )


class TestMakeRequestPatchHttpError(unittest.TestCase):
    @patch("scripts.workers.remote_submission_worker.logger")
    @patch("scripts.workers.remote_submission_worker.requests.patch")
    def test_make_request_patch_http_error(self, mock_patch, mock_logger):
        mock_patch.side_effect = requests.exceptions.HTTPError()
        with self.assertRaises(requests.exceptions.HTTPError):
            make_request("http://test-url", "PATCH", data={})


class TestRunSubmission(unittest.TestCase):
    @patch.object(worker_mod, "update_submission_status")
    @patch.object(worker_mod, "update_submission_data")
    def test_remote_dispatch_only_waits_for_acknowledgement(
        self, update_data, update_status
    ):
        dispatcher = Mock()
        dispatcher.evaluate.return_value = None
        with tempfile.TemporaryDirectory() as folder, patch.object(
            worker_mod, "SUBMISSION_DATA_DIR", folder
        ), patch.dict(
            worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP, {1: {2: "ann.txt"}}
        ), patch.dict(worker_mod.EVALUATION_SCRIPTS, {1: dispatcher}):
            run_submission(
                1,
                {"id": 2, "codename": "phase"},
                {"id": 3, "evaluation_attempt": 42},
                "input.txt",
                True,
            )

        self.assertTrue(dispatcher.evaluate.call_args[1]["acknowledge_only"])
        update_status.assert_called_once()
        self.assertEqual(
            update_status.call_args.args[0]["evaluation_attempt"], 42
        )
        self.assertEqual(
            dispatcher.evaluate.call_args.kwargs["submission_metadata"][
                "evaluation_attempt"
            ],
            42,
        )
        update_data.assert_not_called()

    @patch("scripts.workers.remote_submission_worker.read_file_content")
    @patch("scripts.workers.remote_submission_worker.update_submission_data")
    @patch("scripts.workers.remote_submission_worker.update_submission_status")
    @patch("scripts.workers.remote_submission_worker.create_dir")
    @patch(
        "scripts.workers.remote_submission_worker.open", new_callable=mock_open
    )
    @patch(
        "scripts.workers.remote_submission_worker.EVALUATION_SCRIPTS",
        new_callable=dict,
    )
    @patch("scripts.workers.remote_submission_worker.shutil.rmtree")
    def test_run_submission_success(
        self,
        mock_rmtree,
        mock_evaluation_scripts,
        mock_open_func,
        mock_create_dir,
        mock_update_status,
        mock_update_data,
        mock_read_file_content,
    ):
        # Setup
        challenge_pk = 1
        phase_pk = 2
        submission_pk = 3
        challenge_phase = {"id": phase_pk, "codename": "phase-code"}
        submission = {
            "id": submission_pk,
            "environment_log_file": "private-link",
            "input_file": "download-link",
            "stdout_file": "diagnostic-link",
            "submission_result_file": "result-link",
        }
        user_annotation_file_path = "/tmp/user.txt"
        remote_evaluation = False

        worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP[challenge_pk] = {
            phase_pk: "ann.txt"
        }
        mock_eval = MagicMock()
        mock_eval.evaluate.return_value = {
            "result": [1, 2, 3],
            "submission_metadata": {"foo": "bar"},
        }
        worker_mod.EVALUATION_SCRIPTS[challenge_pk] = mock_eval

        mock_read_file_content.return_value = "file content"

        # Act
        run_submission(
            challenge_pk,
            challenge_phase,
            submission,
            user_annotation_file_path,
            remote_evaluation,
        )

        mock_update_status.assert_called()
        mock_update_data.assert_called()
        self.assertEqual(
            mock_eval.evaluate.call_args[1]["submission_metadata"],
            {"id": submission_pk},
        )
        self.assertEqual(submission["environment_log_file"], "private-link")
        self.assertFalse(mock_eval.evaluate.call_args[1]["acknowledge_only"])
        self.assertIs(
            mock_eval.evaluate.call_args[1]["stdout"],
            mock_open_func.return_value,
        )
        self.assertIs(
            mock_eval.evaluate.call_args[1]["stderr"],
            mock_open_func.return_value,
        )
        mock_rmtree.assert_called()

    @patch("scripts.workers.remote_submission_worker.read_file_content")
    @patch("scripts.workers.remote_submission_worker.update_submission_data")
    @patch("scripts.workers.remote_submission_worker.update_submission_status")
    @patch("scripts.workers.remote_submission_worker.create_dir")
    @patch(
        "scripts.workers.remote_submission_worker.open", new_callable=mock_open
    )
    @patch(
        "scripts.workers.remote_submission_worker.EVALUATION_SCRIPTS",
        new_callable=dict,
    )
    @patch("scripts.workers.remote_submission_worker.shutil.rmtree")
    def test_run_submission_no_result(
        self,
        mock_rmtree,
        mock_evaluation_scripts,
        mock_open_func,
        mock_create_dir,
        mock_update_status,
        mock_update_data,
        mock_read_file_content,
    ):
        challenge_pk = 1
        phase_pk = 2
        submission_pk = 3
        challenge_phase = {"id": phase_pk, "codename": "phase-code"}
        submission = {"id": submission_pk}
        user_annotation_file_path = "/tmp/user.txt"
        remote_evaluation = False

        worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP[challenge_pk] = {
            phase_pk: "ann.txt"
        }
        mock_eval = MagicMock()
        mock_eval.evaluate.return_value = {"foo": "bar"}
        worker_mod.EVALUATION_SCRIPTS[challenge_pk] = mock_eval

        mock_read_file_content.return_value = "file content"

        run_submission(
            challenge_pk,
            challenge_phase,
            submission,
            user_annotation_file_path,
            remote_evaluation,
        )

        mock_update_status.assert_called()
        mock_update_data.assert_called()
        mock_rmtree.assert_called()

    @patch("scripts.workers.remote_submission_worker.read_file_content")
    @patch("scripts.workers.remote_submission_worker.update_submission_data")
    @patch("scripts.workers.remote_submission_worker.update_submission_status")
    @patch("scripts.workers.remote_submission_worker.create_dir")
    @patch(
        "scripts.workers.remote_submission_worker.open", new_callable=mock_open
    )
    @patch(
        "scripts.workers.remote_submission_worker.EVALUATION_SCRIPTS",
        new_callable=dict,
    )
    @patch("scripts.workers.remote_submission_worker.shutil.rmtree")
    def test_run_submission_exception(
        self,
        mock_rmtree,
        mock_evaluation_scripts,
        mock_open_func,
        mock_create_dir,
        mock_update_status,
        mock_update_data,
        mock_read_file_content,
    ):
        challenge_pk = 1
        phase_pk = 2
        submission_pk = 3
        challenge_phase = {"id": phase_pk, "codename": "phase-code"}
        submission = {"id": submission_pk}
        user_annotation_file_path = "/tmp/user.txt"
        remote_evaluation = False

        import scripts.workers.remote_submission_worker as worker_mod

        worker_mod.PHASE_ANNOTATION_FILE_NAME_MAP[challenge_pk] = {
            phase_pk: "ann.txt"
        }
        mock_eval = MagicMock()
        mock_eval.evaluate.side_effect = Exception("Eval failed")
        worker_mod.EVALUATION_SCRIPTS[challenge_pk] = mock_eval

        mock_read_file_content.return_value = "file content"

        run_submission(
            challenge_pk,
            challenge_phase,
            submission,
            user_annotation_file_path,
            remote_evaluation,
        )

        mock_update_status.assert_called()
        mock_update_data.assert_called()
        mock_rmtree.assert_called()
