from django.core.files.uploadedfile import SimpleUploadedFile

from .base import ChallengeCase


class ManagementTest(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.path = self.url + "settings/"

    def test_only_hosts_access_settings_and_staff_only_flags_are_read_only(
        self,
    ):
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.client.force_authenticate(self.host)
        snapshot = self.client.get(self.path)
        self.assertEqual(snapshot.status_code, 200)
        self.assertNotIn("slack_webhook_url", snapshot.data["challenge"])
        self.assertEqual(
            self.client.patch(
                self.path,
                {
                    "challenge": {"approved_by_admin": False},
                    "revision": snapshot.data["revision"],
                },
            ).status_code,
            400,
        )
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.approved_by_admin)

    def test_the_queue_name_is_shown_only_for_remote_evaluation(self):
        self.client.force_authenticate(self.host)
        self.assertIsNone(self.client.get(self.path).data["queue"])
        self.challenge.queue = "team-queue"
        self.challenge.remote_evaluation = True
        self.challenge.save()
        self.assertEqual(
            self.client.get(self.path).data["queue"], "team-queue"
        )
        self.client.force_authenticate(self.member)
        self.assertEqual(self.client.get(self.path).status_code, 403)

    def test_host_saves_atomically_and_sees_an_activity_event(self):
        self.client.force_authenticate(self.host)
        settings = self.client.get(self.path).data
        payload = {
            "revision": settings["revision"],
            "challenge": {
                "title": "New title",
                "list_tags": ["events"],
                "domain": "CV",
            },
        }
        self.assertEqual(
            self.client.patch(self.path, payload).status_code, 200
        )
        saved = self.client.get(self.path).data
        self.assertEqual(saved["challenge"]["title"], "New title")
        self.assertEqual(saved["activity"][0]["actor"], "host")
        self.assertEqual(
            self.client.patch(self.path, payload).status_code, 409
        )
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.title, "New title")

    def test_invalid_phase_does_not_partially_save_changes(self):
        self.client.force_authenticate(self.host)
        settings = self.client.get(self.path).data
        payload = {
            "revision": settings["revision"],
            "challenge": {"published": False},
            "phase": {"id": self.phase.pk, "max_submissions_per_day": 0},
        }
        self.assertEqual(
            self.client.patch(self.path, payload).status_code, 400
        )
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.published)

    def test_status_changes_do_not_implicitly_publish_or_approve(self):
        self.client.force_authenticate(self.host)
        settings = self.client.get(self.path).data
        payload = {
            "revision": settings["revision"],
            "challenge": {
                "is_registration_open": False,
                "is_submission_paused": True,
            },
        }
        self.assertEqual(
            self.client.patch(self.path, payload).status_code, 200
        )
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.is_registration_open)
        self.assertTrue(self.challenge.is_submission_paused)
        self.assertTrue(self.challenge.published)

    def test_frozen_schedules_and_unconfirmed_deletion(self):
        self.client.force_authenticate(self.host)
        self.challenge.is_frozen = True
        self.challenge.save()
        settings = self.client.get(self.path).data
        self.assertEqual(
            self.client.patch(
                self.path,
                {
                    "revision": settings["revision"],
                    "challenge": {"end_date": self.start.isoformat()},
                },
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.delete(
                self.path, {"confirmation": "wrong"}
            ).status_code,
            400,
        )
        self.challenge.refresh_from_db()
        self.assertFalse(self.challenge.is_disabled)
        self.assertEqual(
            self.client.delete(
                self.path, {"confirmation": self.challenge.title}
            ).status_code,
            204,
        )
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.is_disabled)

    def test_annotation_requires_exact_phase_confirmation_and_zip_is_validated(
        self,
    ):
        self.client.force_authenticate(self.host)
        url = self.url + "files/"
        upload = SimpleUploadedFile("data.json", b"[1,0]")
        self.assertEqual(
            self.client.post(
                url,
                {
                    "phase": self.phase.pk,
                    "test_annotation": upload,
                    "confirmation": "wrong",
                },
                format="multipart",
            ).status_code,
            400,
        )
        upload.seek(0)
        self.assertEqual(
            self.client.post(
                url,
                {
                    "phase": self.phase.pk,
                    "test_annotation": upload,
                    "confirmation": self.phase.name,
                },
                format="multipart",
            ).status_code,
            200,
        )
        self.phase.refresh_from_db()
        self.assertTrue(self.phase.test_annotation)
        bad = SimpleUploadedFile("example.zip", b"not a zip file")
        self.assertEqual(
            self.client.post(
                url, {"evaluation_script": bad}, format="multipart"
            ).status_code,
            400,
        )
