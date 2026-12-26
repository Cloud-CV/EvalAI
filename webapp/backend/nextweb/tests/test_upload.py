import json
from contextlib import nullcontext
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from jobs.models import Submission
from jobs.tasks import download_file_and_publish_submission_message
from rest_framework.test import APITransactionTestCase

from .base import ChallengeCase, ChallengeSetup


class QueueOrderTest(ChallengeSetup, APITransactionTestCase):
    """A worker drops a message about a submission it cannot see yet."""

    def setUp(self):
        super().setUp()
        self.challenge.approved_participant_teams.add(self.team)
        self.challenge.allow_participants_resubmissions = True
        self.challenge.remote_evaluation = True
        self.challenge.allow_resuming_submissions = True
        self.challenge.save()
        self.seen = []
        publish = patch(
            "jobs.views.publish_submission_message", side_effect=self.receive
        )
        publish.start()
        self.addCleanup(publish.stop)

    def receive(self, message, **kwargs):
        """Look the submission up as a worker would, on its own connection."""
        worker = connection.copy()
        try:
            with worker.cursor() as cursor:
                cursor.execute(
                    "SELECT status FROM submission WHERE id = %s",
                    [message["submission_pk"]],
                )
                self.seen.append(cursor.fetchone())
        finally:
            worker.close()
        return True

    def test_every_job_is_saved_before_it_is_queued(self):
        for restricted in (False, True):
            self.phase.is_restricted_to_select_one_submission = restricted
            self.phase.save()
            result = self.client.post(
                self.url + f"phases/{self.phase.pk}/submit/",
                {
                    "input_file": SimpleUploadedFile("a.json", b"[1]"),
                    "is_public": "true",
                    "status": "submitting",
                },
                format="multipart",
            )
            self.assertEqual(result.status_code, 201, result.data)
            Submission.objects.update(is_public=False)
        entry = self.submit()
        path = self.url + f"entries/{entry.pk}/"
        for action, status in (("resume", "failed"), ("rerun", "finished")):
            Submission.objects.filter(pk=entry.pk).update(status=status)
            result = self.client.post(path + action + "/")
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(
            self.seen,
            [("submitted",), ("submitted",), ("resuming",), ("submitted",)],
        )


class LinkTest(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.challenge.approved_participant_teams.add(self.team)
        self.path = self.url + f"phases/{self.phase.pk}/submit-link/"
        self.data = {
            "file_url": "https://files.example.com/predictions.json",
            "method_name": "Baseline",
        }

    def send(self, **changes):
        return self.client.post(
            self.path, {**self.data, **changes}, format="json"
        )

    def test_this_local_copy_explains_that_it_has_no_internet(self):
        with patch("jobs.views.is_url_valid") as check:
            result = self.send()
            self.assertEqual(result.status_code, 409)
            self.assertIn("upload the file", str(result.data))
            check.assert_not_called()

    @override_settings(NEXTWEB_LOCAL_EVALUATOR=False)
    def test_evalai_downloads_and_queues_the_file(self):
        task = "jobs.views.download_file_and_publish_submission_message"
        with patch("jobs.views.is_url_valid", return_value=True), patch(
            task + ".apply_async"
        ) as queue:
            result = self.send()
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(Submission.objects.exists())
        # Celery sends the arguments as JSON.
        args = json.loads(json.dumps(queue.call_args.kwargs["args"]))
        file = SimpleUploadedFile("predictions.json", b"[1,0]")
        with patch(
            "jobs.tasks.get_file_from_url", return_value=nullcontext(file)
        ) as fetch, patch("jobs.tasks.queue_downloaded_submission") as send:
            download_file_and_publish_submission_message(*args)
        fetch.assert_called_once_with(self.data["file_url"])
        send.assert_called_once()
        entry = Submission.objects.get()
        self.assertEqual(entry.participant_team, self.team)
        self.assertEqual(entry.method_name, "Baseline")
        self.assertEqual(entry.input_file.read(), b"[1,0]")

    @override_settings(NEXTWEB_LOCAL_EVALUATOR=False)
    def test_refused_links_never_reach_the_queue(self):
        task = "jobs.views.download_file_and_publish_submission_message"
        with patch(task + ".apply_async") as queue:
            for link in (
                "http://127.0.0.1/file.json",
                "http://169.254.169.254/latest",
                "file:///etc/passwd",
            ):
                with self.subTest(link=link):
                    self.assertEqual(self.send(file_url=link).status_code, 400)
            self.assertEqual(self.send(is_public="true").status_code, 400)
            self.assertEqual(self.send(method_name=["a"]).status_code, 400)
            self.phase.submission_meta_attributes = [
                {"name": "Code", "type": "text", "required": True}
            ]
            self.phase.save()
            self.assertEqual(self.send().status_code, 400)
            self.client.force_authenticate(self.stranger)
            self.assertEqual(self.send().status_code, 403)
            queue.assert_not_called()


class UploadTest(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.upload = self.url + f"phases/{self.phase.pk}/submit/"
        self.challenge.approved_participant_teams.add(self.team)
        self.phase.allowed_submission_file_types = ".json, .csv"
        self.phase.save()

    def send(self, filename="predictions.json", **updates):
        return self.client.post(
            self.upload,
            {
                "input_file": SimpleUploadedFile(filename, b"[0,1,0,1]"),
                "is_public": "false",
                "status": "submitting",
                "method_name": "Test",
                **updates,
            },
            format="multipart",
        )

    def test_phase_approval_and_paused_controls_are_honored_by_original_view(
        self,
    ):
        self.challenge.approved_participant_teams.remove(self.team)
        self.assertEqual(self.send().status_code, 403)
        self.challenge.approved_participant_teams.add(self.team)
        self.phase.is_submission_paused = True
        self.phase.save()
        self.assertEqual(self.send().status_code, 406)
        self.assertEqual(Submission.objects.count(), 0)

    @patch("jobs.views.publish_submission_message")
    def test_required_metadata_is_validated_before_a_real_submission_is_queued(
        self, publish
    ):
        self.phase.submission_meta_attributes = [
            {"name": "Code available", "type": "boolean", "required": True}
        ]
        self.phase.save()
        self.assertEqual(self.send().status_code, 400)
        self.assertEqual(self.send("wrong.txt").status_code, 400)
        payload = json.dumps([{"name": "Code available", "value": False}])
        response = self.send(submission_metadata=payload)
        self.assertEqual(response.status_code, 201, response.data)
        saved = Submission.objects.get()
        self.assertEqual(saved.participant_team, self.team)
        self.assertFalse(saved.is_public)
        self.assertEqual(publish.call_args.args[0]["submission_pk"], saved.pk)
        self.assertIs(saved.submission_metadata[0]["value"], False)

    def test_disallowed_fields_and_file_urls_do_not_create_jobs(self):
        self.assertEqual(self.send(is_baseline=True).status_code, 400)
        self.assertEqual(
            self.send(file_url="https://example.com/data").status_code, 400
        )
        self.assertEqual(Submission.objects.count(), 0)

    def test_invalid_upload_cannot_replace_previous_entry(self):
        self.phase.is_restricted_to_select_one_submission = True
        self.phase.save()
        item = self.submit()
        Submission.objects.filter(pk=item.pk).update(
            status=Submission.FINISHED
        )
        payload = {"is_public": "true", "method_name": "X" * 5000}
        self.assertEqual(self.send(**payload).status_code, 409)
        self.upload += f"?replace={item.pk}"
        response = self.send(**payload)
        self.assertEqual(response.status_code, 406)
        self.assertIn("method_name", response.data)
        item.refresh_from_db()
        self.assertTrue(item.is_public)
        self.assertEqual(Submission.objects.count(), 1)

    def test_restart_only_for_allowed_team_and_supported_workflow(self):
        entry = self.submit()
        Submission.objects.filter(pk=entry.pk).update(status=Submission.FAILED)
        uri = self.url + f"entries/{entry.pk}/"
        self.challenge.allow_participants_resubmissions = True
        self.challenge.save()
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.post(uri + "rerun/").status_code, 403)
        self.client.force_authenticate(self.member)
        self.assertEqual(self.client.post(uri + "resume/").status_code, 406)
        with patch("jobs.views.publish_submission_message") as publish:
            self.assertEqual(self.client.post(uri + "rerun/").status_code, 200)
            self.assertEqual(publish.call_count, 1)
        self.assertEqual(
            Submission.objects.filter(status=Submission.SUBMITTED).count(), 1
        )

    # A browser sends multipart data. A malformed request must never enqueue work.
    def test_json_is_rejected_at_the_parser_without_creating_a_job(self):
        response = self.client.post(
            self.upload, {"status": "submitting"}, format="json"
        )
        self.assertEqual(response.status_code, 415)
        self.assertFalse(Submission.objects.exists())

    def test_commands_require_an_object_payload(self):
        self.client.force_authenticate(self.host)
        for endpoint in [
            "topics/",
            "runs/",
            "announcements/",
            f"teams/{self.team.pk}/approval/",
        ]:
            with self.subTest(endpoint=endpoint):
                method = (
                    self.client.put
                    if endpoint.endswith("approval/")
                    else self.client.post
                )
                self.assertEqual(
                    method(
                        self.url + endpoint, ["bad request"], format="json"
                    ).status_code,
                    400,
                )

    # R24/R56. Reruns intentionally share the uploaded input with the old entry.
    @patch("jobs.views.publish_submission_message")
    def test_rerun_preserves_one_public_slot_and_authorized_downloads(
        self, publish
    ):
        self.challenge.allow_participants_resubmissions = True
        self.challenge.save()
        self.phase.is_restricted_to_select_one_submission = True
        self.phase.save()
        original = self.submit()
        Submission.objects.filter(pk=original.pk).update(
            status=Submission.FINISHED
        )
        response = self.client.post(self.url + f"entries/{original.pk}/rerun/")
        self.assertEqual(response.status_code, 200, response.data)
        replica = Submission.objects.get(
            pk=publish.call_args.args[0]["submission_pk"]
        )
        original.refresh_from_db()
        self.assertEqual(original.status, Submission.CANCELLED)
        self.assertFalse(original.is_public)
        self.assertTrue(replica.is_public)
        self.assertEqual(replica.input_file.name, original.input_file.name)
        self.assertEqual(
            self.client.get(self.url + "participation/").data["public"],
            {self.phase.pk: replica.pk},
        )
        self.upload += f"?replace={replica.pk}"
        self.assertEqual(self.send(is_public="true").status_code, 201)
        self.assertEqual(Submission.objects.filter(is_public=True).count(), 1)
        link = "/api/next/submission-files/"
        query = {"bucket": "local", "key": "media/" + original.input_file.name}
        lookup = self.client.get(link, query)
        self.assertEqual(lookup.status_code, 200)
        self.assertEqual(lookup.data["submission"], original.pk)
        file = self.client.get(
            self.url + f"entries/{original.pk}/files/input_file/"
        )
        self.assertEqual(b"".join(file.streaming_content), b"[1,0,1,1]")
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.get(link, query).status_code, 403)

    def test_multiple_ignored_rows_do_not_block_visibility_changes(self):
        self.phase.is_restricted_to_select_one_submission = True
        self.phase.save()
        self.submit()
        self.submit()
        Submission.objects.update(ignore_submission=True)
        entry = self.submit(public=False)
        Submission.objects.filter(pk=entry.pk).update(
            status=Submission.FINISHED
        )
        self.assertEqual(
            self.client.get(self.url + "participation/").data["public"], {}
        )
        response = self.client.patch(
            self.url + f"entries/{entry.pk}/",
            {"is_public": True},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.get(self.url + "participation/").data["public"],
            {self.phase.pk: entry.pk},
        )
        self.upload += f"?replace={entry.pk}"
        with patch("jobs.views.publish_submission_message"):
            self.assertEqual(self.send(is_public="true").status_code, 201)
        entry.refresh_from_db()
        self.assertFalse(entry.is_public)

    def test_file_lookup_rejects_aliases_to_other_phases_or_other_file_roles(
        self,
    ):
        original = self.submit()
        second = self.submit(phase=self.new_phase("Other"))
        file_link = "/api/next/submission-files/"
        query = {"bucket": "local", "key": original.input_file.name}
        Submission.objects.filter(pk=second.pk).update(
            input_file=original.input_file.name
        )
        self.assertEqual(self.client.get(file_link, query).status_code, 404)
        Submission.objects.filter(pk=second.pk).update(
            challenge_phase=self.phase,
            environment_log_file=original.input_file.name,
        )
        self.assertEqual(self.client.get(file_link, query).status_code, 404)

    # Input validation also applies to non-verified and public endpoints.
    def test_public_and_preference_endpoints_require_objects(self):
        for method, endpoint in [
            (self.client.post, "contact"),
            (self.client.patch, "notifications"),
        ]:
            with self.subTest(endpoint=endpoint):
                response = method(
                    "/api/next/" + endpoint + "/", ["wrong"], format="json"
                )
                self.assertEqual(response.status_code, 400)
