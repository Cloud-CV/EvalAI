"""Negative contracts for the migrated API, using only isolated test data."""

from unittest.mock import patch

from challenges.models import Challenge
from hosts.models import ChallengeHost, ChallengeHostTeam
from jobs.models import Submission
from participants.models import Participant, ParticipantTeam
from rest_framework_expiring_authtoken.models import ExpiringToken

from .base import ChallengeCase


class SubmissionPermissions(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.entry = self.submit(public=False)
        self.entry.status = Submission.FINISHED
        self.entry.save()
        self.action_url = self.url + f"entries/{self.entry.pk}/"

    def test_host_actions_require_entry_to_belong_to_requested_challenge(self):
        # A guest organizer with a separate event cannot modify this event.
        team = ChallengeHostTeam.objects.create(
            team_name="Second organizer", created_by=self.stranger
        )
        ChallengeHost.objects.create(
            user=self.stranger,
            team_name=team,
            status=ChallengeHost.SELF,
            permissions=ChallengeHost.ADMIN,
        )
        other = Challenge.objects.create(
            title="Other event",
            creator=team,
            description="Private event",
            start_date=self.start,
            end_date=self.end,
            terms_and_conditions="Rules",
            submission_guidelines="Guidance",
        )
        self.client.force_authenticate(self.stranger)
        url = f"/api/next/challenges/{other.pk}/entries/{self.entry.pk}/"
        self.assertEqual(
            self.client.patch(
                url, {"is_verified_by_host": True}, format="json"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(
                self.action_url, {"is_verified_by_host": True}, format="json"
            ).status_code,
            403,
        )
        self.entry.refresh_from_db()
        self.assertFalse(self.entry.is_verified_by_host)

    def test_organizer_cannot_rewrite_participant_method_or_answers(self):
        self.client.force_authenticate(self.host)
        before = self.entry.method_name
        self.assertEqual(
            self.client.patch(
                self.action_url,
                {"method_name": "Edited by another team"},
                format="json",
            ).status_code,
            403,
        )
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.method_name, before)

    def test_team_cannot_save_host_verification_as_metadata(self):
        change = {"method_name": "Method", "is_verified_by_host": True}
        self.assertEqual(
            self.client.patch(
                self.action_url, change, format="json"
            ).status_code,
            403,
        )
        self.entry.refresh_from_db()
        self.assertFalse(self.entry.is_verified_by_host)
        self.assertNotEqual(self.entry.method_name, change["method_name"])

    def test_job_timestamps_are_worker_managed(self):
        before = self.entry.started_at
        for user in (self.host, self.member, self.stranger):
            self.client.force_authenticate(user)
            self.assertEqual(
                self.client.patch(
                    self.action_url,
                    {"started_at": self.start.isoformat()},
                    format="json",
                ).status_code,
                403,
            )
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.started_at, before)

    @patch("jobs.views.publish_submission_message")
    def test_resubmission_permission_applies_to_own_team_only(self, publish):
        self.challenge.allow_participants_resubmissions = True
        self.challenge.save()
        other = ParticipantTeam.objects.create(
            team_name="Second team", created_by=self.stranger
        )
        Participant.objects.create(
            team=other, user=self.stranger, status=Participant.SELF
        )
        self.challenge.participant_teams.add(other)
        self.challenge.approved_participant_teams.add(other)
        self.client.force_authenticate(self.stranger)
        for operation in ("rerun/", "resume/"):
            self.assertEqual(
                self.client.post(self.action_url + operation).status_code, 403
            )
        publish.assert_not_called()
        self.assertEqual(Submission.objects.count(), 1)
        self.assertEqual(Submission.objects.get().status, Submission.FINISHED)

    def test_file_links_must_resolve_to_an_authorized_local_file(self):
        query = {"bucket": "local", "key": self.entry.input_file.name}
        link = "/api/next/submission-files/"
        self.assertEqual(
            self.client.get(link, {**query, "bucket": "unknown"}).status_code,
            404,
        )
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.get(link, query).status_code, 403)
        self.assertEqual(
            self.client.get(self.action_url + "files/input_file/").status_code,
            403,
        )


class RuntimeChecks(ChallengeCase):
    def test_deactivation_immediately_revokes_issued_credentials(self):
        token = ExpiringToken.objects.create(user=self.member)
        self.member.is_active = False
        self.member.save(update_fields=["is_active"])
        self.assertFalse(ExpiringToken.objects.filter(key=token.key).exists())

    def test_deferred_challenges_can_be_loaded_and_saved_without_losing_tracked_values(
        self,
    ):
        with self.assertNumQueries(1):
            partial = Challenge.objects.only("title").get(pk=self.challenge.pk)
        partial.title = "Updated event"
        partial.save(update_fields=["title"])
        self.assertEqual(partial._original_end_date, self.challenge.end_date)
        self.assertEqual(
            partial._original_approved_by_admin,
            self.challenge.approved_by_admin,
        )
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.title, "Updated event")
        with self.assertNumQueries(1):
            type(self.phase).objects.only("id").get(pk=self.phase.pk)
