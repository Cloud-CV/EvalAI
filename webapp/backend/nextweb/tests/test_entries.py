from allauth.account.models import EmailAddress
from jobs.models import Submission
from jobs.selection import (
    confirm_upload_selection,
    remember_upload_selection,
    reserve_upload_selection,
)

from .base import ChallengeCase


class RegistrationTest(ChallengeCase):
    def test_approval_is_host_only_and_locked_across_all_phases(self):
        url = self.url + f"teams/{self.team.pk}/approval/"
        self.assertEqual(
            self.client.put(url, {"approved": True}).status_code, 403
        )
        self.client.force_authenticate(self.host)
        self.assertEqual(
            self.client.put(url, {"approved": True}).status_code, 200
        )
        self.submit(phase=self.new_phase("Final"))
        self.assertEqual(
            self.client.put(url, {"approved": False}).status_code, 409
        )
        self.assertTrue(
            self.challenge.approved_participant_teams.filter(
                pk=self.team.pk
            ).exists()
        )
        self.client.force_authenticate(self.member)
        self.assertEqual(
            self.client.get(self.url + "participation/").data["count"], 1
        )
        self.assertEqual(
            self.client.delete(self.url + "participation/").status_code, 409
        )
        self.assertTrue(
            self.challenge.participant_teams.filter(pk=self.team.pk).exists()
        )

    def test_leave_clears_approval_and_removes_access(self):
        self.challenge.approved_participant_teams.add(self.team)
        url = self.url + "participation/"
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertFalse(self.challenge.approved_participant_teams.exists())
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_unverified_and_anonymous_members_do_not_get_data(self):
        url = self.url + "participation/"
        EmailAddress.objects.filter(user=self.member).update(verified=False)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(url).status_code, 401)


class EntryTest(ChallengeCase):
    def test_download_is_limited_to_team_or_host(self):
        entry = self.submit()
        url = self.url + f"entries/{entry.pk}/files/"
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.get(url + "input_file/").status_code, 403)
        self.client.force_authenticate(self.member)
        self.assertEqual(
            self.client.get(url + "environment_log_file/").status_code, 403
        )
        response = self.client.get(url + "input_file/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"[1,0,1,1]")

    def test_a_member_edits_only_their_metadata(self):
        entry = self.submit()
        url = self.url + f"entries/{entry.pk}/"
        self.assertEqual(
            self.client.patch(url, {"method_name": "Example"}).status_code, 200
        )
        self.assertEqual(
            self.client.patch(url, {"is_verified_by_host": True}).status_code,
            403,
        )
        self.client.force_authenticate(self.stranger)
        self.assertEqual(
            self.client.patch(url, {"method_name": "Other"}).status_code, 403
        )
        entry.refresh_from_db()
        self.assertEqual(entry.method_name, "Example")
        self.assertFalse(entry.is_verified_by_host)

    def test_single_public_switch_detects_a_concurrent_change(self):
        self.phase.is_restricted_to_select_one_submission = True
        self.phase.save()
        previous = self.submit()
        entry = self.submit(public=False)
        Submission.objects.update(status=Submission.FINISHED)
        url = self.url + f"entries/{entry.pk}/"
        self.assertEqual(
            self.client.patch(url, {"is_public": True}).status_code, 409
        )
        self.assertEqual(
            self.client.patch(
                url, {"is_public": True, "replace": previous.pk}
            ).status_code,
            200,
        )
        previous.refresh_from_db()
        entry.refresh_from_db()
        self.assertFalse(previous.is_public)
        self.assertTrue(entry.is_public)

    def test_file_links_support_stored_names_and_never_arbitrary_keys(self):
        entry = self.submit()
        file_link = "/api/next/submission-files/"
        payload = {"bucket": "local", "key": "media/" + entry.input_file.name}
        result = self.client.get(file_link, payload)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            result.data,
            {
                "challenge": self.challenge.pk,
                "submission": entry.pk,
                "file": "input_file",
            },
        )
        self.assertEqual(self.client.get(file_link, {}).status_code, 400)
        self.assertEqual(
            self.client.get(
                file_link, dict(payload, bucket="other")
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                file_link, dict(payload, key="unknown.txt")
            ).status_code,
            404,
        )
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.get(file_link, payload).status_code, 403)

    def test_current_links_name_a_submission_and_a_field(self):
        entry = self.submit()
        path = "/api/next/submission-files/"
        query = {"submission": entry.pk, "field": "input_file"}
        result = self.client.get(path, query)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            result.data,
            {
                "challenge": self.challenge.pk,
                "submission": entry.pk,
                "file": "input_file",
            },
        )
        for changes, status in (
            ({"submission": entry.pk + 1000}, 404),
            ({"submission": "1 OR 1=1"}, 404),
            ({"field": "created_by"}, 404),
            ({"field": "stdout_file"}, 404),
            ({"field": "environment_log_file"}, 403),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(
                    self.client.get(path, {**query, **changes}).status_code,
                    status,
                )
        self.assertEqual(
            self.client.get(path, {"submission": entry.pk}).status_code, 404
        )
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.get(path, query).status_code, 403)

    def test_a_file_deleted_from_storage_is_reported_as_removed(self):
        entry = self.submit()
        entry.input_file.storage.delete(entry.input_file.name)
        result = self.client.get(
            self.url + f"entries/{entry.pk}/files/input_file/"
        )
        self.assertEqual(result.status_code, 410)
        self.assertIn("removed", str(result.data["detail"]))

    def test_an_older_upload_cannot_undo_a_later_choice(self):
        self.phase.is_restricted_to_select_one_submission = True
        self.phase.save()
        chosen = self.submit(public=False)
        slow = self.submit(public=False)
        Submission.objects.filter(pk=chosen.pk).update(
            status=Submission.FINISHED
        )
        version = reserve_upload_selection(self.team, self.phase)
        pending = remember_upload_selection(slow, version)
        result = self.client.patch(
            self.url + f"entries/{chosen.pk}/",
            {"is_public": True},
            format="json",
        )
        self.assertEqual(result.status_code, 200)
        # The upload's own request now reaches its last step.
        confirm_upload_selection(pending)
        self.assertEqual(
            list(
                Submission.objects.filter(is_public=True).values_list(
                    "pk", flat=True
                )
            ),
            [chosen.pk],
        )

    # Publication belongs to the team that owns the submission.
    def test_host_cannot_publish_other_teams_private_results(self):
        from jobs.models import Submission

        entry = self.submit(public=False)
        entry.status = Submission.FINISHED
        entry.save()
        self.client.force_authenticate(self.host)
        result = self.client.patch(
            self.url + f"entries/{entry.pk}/",
            {"is_public": True},
            format="json",
        )
        self.assertEqual(result.status_code, 403)
        entry.refresh_from_db()
        self.assertFalse(entry.is_public)
