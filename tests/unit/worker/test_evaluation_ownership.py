import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.db import connection, connections
from django.test import TransactionTestCase
from jobs.evaluation import evaluation_lock

from scripts.workers import submission_worker


class EvaluationOwnershipTest(TransactionTestCase):
    def deliver(self, pk):
        try:
            return submission_worker.process_submission_callback(
                json.dumps({"submission_pk": pk})
            )
        finally:
            connections.close_all()

    @patch.object(submission_worker, "process_submission_message")
    def test_busy_delivery_stays_queued_and_other_submissions_proceed(
        self, process
    ):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with evaluation_lock(123) as acquired:
                self.assertTrue(acquired)
                self.assertFalse(
                    pool.submit(self.deliver, 123).result(timeout=10)
                )
                process.assert_not_called()
                self.assertTrue(
                    pool.submit(self.deliver, 124).result(timeout=10)
                )
                process.assert_called_once_with({"submission_pk": 124})
            self.assertTrue(pool.submit(self.deliver, 123).result(timeout=10))
            process.assert_called_with({"submission_pk": 123})

    @patch.object(submission_worker, "process_submission_message")
    def test_disconnected_owner_releases_delivery_for_retry(self, process):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(hashtext('evalai.submission'), %s)",
                [456],
            )
            self.assertTrue(cursor.fetchone()[0])
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                self.assertFalse(
                    pool.submit(self.deliver, 456).result(timeout=10)
                )
            finally:
                # Simulate losing the session without explicit unlock.
                connection.close()
            self.assertTrue(pool.submit(self.deliver, 456).result(timeout=10))
        process.assert_called_once_with({"submission_pk": 456})
