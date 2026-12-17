import os
import socket
import ssl
import tempfile
from unittest.mock import patch

from celery.exceptions import SoftTimeLimitExceeded
from django.test import SimpleTestCase, override_settings
from jobs.downloads import get_file_from_url, is_url_valid
from jobs.tasks import download_file_and_publish_submission_message


class SubmissionDownloadTests(SimpleTestCase):
    url = "https://files.example.org/entries/sample.zip?version=two"
    address = "93.184.216.34"

    def setUp(self):
        resolver = patch("jobs.downloads.socket.getaddrinfo")
        self.resolve = resolver.start()
        self.addCleanup(resolver.stop)
        self.resolve.return_value = [
            (None, None, None, None, (self.address, 443))
        ]
        https = patch("jobs.downloads.urllib3.HTTPSConnectionPool")
        self.https = https.start()
        self.addCleanup(https.stop)
        self.pool = self.https.return_value
        self.response = self.pool.urlopen.return_value
        self.response.status = 200
        self.response.headers = {"Content-Length": "6"}
        self.response.stream.return_value = [b"abc", b"def"]

    def test_head_and_worker_get_each_connect_to_the_approved_address(self):
        self.assertTrue(is_url_valid(self.url))
        with get_file_from_url(self.url) as uploaded:
            self.assertEqual(uploaded.name, "sample.zip")
            self.assertEqual(uploaded.read(), b"abcdef")
            self.assertEqual(uploaded.size, 6)
            path = uploaded.temporary_file_path()
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.resolve.call_count, 2)
        self.assertEqual(self.https.call_count, 2)
        for call in self.https.call_args_list:
            self.assertEqual(call.args[0], self.address)
            self.assertEqual(
                call.kwargs["server_hostname"], "files.example.org"
            )
            self.assertEqual(
                call.kwargs["assert_hostname"], "files.example.org"
            )
            self.assertEqual(call.kwargs["cert_reqs"], ssl.CERT_REQUIRED)
        self.assertEqual(
            [call.args[0] for call in self.pool.urlopen.call_args_list],
            ["HEAD", "GET"],
        )
        for call in self.pool.urlopen.call_args_list:
            self.assertEqual(call.args[1], "/entries/sample.zip?version=two")
            self.assertEqual(
                call.kwargs["headers"]["Host"], "files.example.org"
            )
            self.assertFalse(call.kwargs["redirect"])
            self.assertFalse(call.kwargs["retries"])
            self.assertFalse(call.kwargs["preload_content"])
        self.assertEqual(self.response.close.call_count, 2)
        self.assertEqual(self.pool.close.call_count, 2)

    @patch("jobs.downloads.urllib3.HTTPConnectionPool")
    def test_ordinary_http_origin_and_missing_file(self, http):
        http.return_value.urlopen.return_value = self.response
        url = "http://files.example.org/entry.txt"
        self.assertTrue(is_url_valid(url))
        http.assert_called_once_with(self.address, port=80)
        self.response.status = 404
        self.assertFalse(is_url_valid(url))

    def test_bad_input_is_rejected_without_a_connection(self):
        for url in (
            None,
            {},
            "",
            "not a URL",
            "ftp://files.example.org/entry.zip",
            "https://files.example.org/",
            "https://files.example.org/entries/.",
            "https://files.example.org/entries/..",
            "https://files.example.org/entries/%20",
            "https://files.example.org:9443/input",
        ):
            with self.subTest(url=url):
                self.assertFalse(is_url_valid(url))
                with self.assertRaises(ValueError), get_file_from_url(url):
                    self.fail("An invalid URL must not yield a file")
        self.resolve.assert_not_called()
        self.https.assert_not_called()

    def test_empty_mixed_or_changed_dns_answers_do_not_grant_access(self):
        self.assertTrue(is_url_valid(self.url))
        self.https.reset_mock()
        # A documentation-only address stands for a non-public answer.
        self.resolve.return_value.append(
            (None, None, None, None, ("192.0.2.1", 443))
        )
        with self.assertRaises(ValueError), get_file_from_url(self.url):
            self.fail("The queued task must recheck the destination")
        self.assertFalse(is_url_valid(self.url))
        self.resolve.return_value = []
        self.assertFalse(is_url_valid(self.url))
        self.resolve.side_effect = socket.gaierror()
        self.assertFalse(is_url_valid(self.url))
        self.https.assert_not_called()

    def test_redirects_and_unsuccessful_responses_are_closed(self):
        for status in (302, 404, 503):
            self.response.status = status
            self.response.headers = {
                "Location": "https://cdn.example.org/file"
            }
            self.assertFalse(is_url_valid(self.url))
            with self.assertRaises(ValueError), get_file_from_url(self.url):
                self.fail(
                    "Only a complete successful response is a submission"
                )
        self.response.stream.assert_not_called()
        self.assertEqual(self.pool.urlopen.call_count, 6)
        self.assertEqual(self.response.close.call_count, 6)

    def test_unexpected_content_encoding_never_reaches_the_file(self):
        self.response.headers["Content-Encoding"] = "gzip"
        self.assertFalse(is_url_valid(self.url))
        with self.assertRaises(ValueError), get_file_from_url(self.url):
            self.fail("A content encoding must not change the submitted bytes")
        self.response.stream.assert_not_called()
        self.assertEqual(self.response.close.call_count, 2)
        self.response.headers["Content-Encoding"] = "Identity"
        self.assertTrue(is_url_valid(self.url))

    def test_worker_interrupts_blocked_reads_and_cleans_up(self):
        task = download_file_and_publish_submission_message
        self.assertEqual(task.soft_time_limit, 900)
        self.assertLessEqual(task.time_limit, 960)
        with tempfile.TemporaryDirectory() as tmp, self.settings(
            FILE_UPLOAD_TEMP_DIR=tmp
        ):
            self.response.stream.side_effect = SoftTimeLimitExceeded
            with self.assertRaises(SoftTimeLimitExceeded), get_file_from_url(
                self.url
            ):
                self.fail("Timed-out content was handed to the task")
            self.assertEqual(os.listdir(tmp), [])
        self.response.close.assert_called_once()
        self.pool.close.assert_called_once()

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=5)
    def test_bound_both_declared_and_actual_size_and_remove_partial_files(
        self,
    ):
        self.assertFalse(is_url_valid(self.url))
        with tempfile.TemporaryDirectory() as tmp, self.settings(
            FILE_UPLOAD_TEMP_DIR=tmp
        ):
            for headers in ({}, {"Content-Length": "3"}):
                self.response.headers = headers
                with self.assertRaises(ValueError), get_file_from_url(
                    self.url
                ):
                    self.fail("Oversized submission handed to worker")
                self.assertEqual(os.listdir(tmp), [])

    def test_incomplete_or_interrupted_download_is_discarded(self):
        with tempfile.TemporaryDirectory() as tmp, self.settings(
            FILE_UPLOAD_TEMP_DIR=tmp
        ):
            self.response.stream.return_value = [b"abc"]
            with self.assertRaises(ValueError), get_file_from_url(self.url):
                self.fail("Partial submission handed to worker")
            self.response.stream.side_effect = TimeoutError
            with self.assertRaises(TimeoutError), get_file_from_url(self.url):
                self.fail("Timeout must abort the submission")
            self.assertEqual(os.listdir(tmp), [])
        self.assertEqual(self.pool.close.call_count, 2)
        self.assertEqual(self.response.close.call_count, 2)

    def test_healthy_stream_still_has_an_overall_time_budget(self):
        with patch("jobs.downloads.time.monotonic", side_effect=[0, 1, 901]):
            with self.assertRaises(TimeoutError), get_file_from_url(self.url):
                self.fail("Download exceeded its total time budget")
        self.response.close.assert_called_once()

    def test_dns_answers_can_include_public_ipv6(self):
        self.resolve.return_value = [
            (None, None, None, None, ("2606:4700:4700::1111", 443))
        ]
        self.assertTrue(is_url_valid(self.url))
        self.assertEqual(self.https.call_args.args[0], "2606:4700:4700::1111")
