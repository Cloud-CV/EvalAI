"""Browser requests always reflect the current accepted role, even for older rows."""

from hosts.models import ChallengeHost
from participants.models import Participant

from .base import ChallengeCase


class BrowserScope(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.detail = f"/api/challenges/challenge/{self.challenge.pk}/"
        self.hosted = "/api/next/hosted/"
        self.teams = "/api/participants/participant_team"
        self.organizers = "/api/hosts/challenge_host_team/"

    def test_drafts_remain_manageable_only_by_active_organizers(self):
        self.challenge.published = False
        self.challenge.approved_by_admin = False
        self.challenge.save()
        self.assertFalse(self.client.get(self.hosted).data["results"])
        self.client.force_authenticate(self.host)
        draft = self.client.get(self.hosted).data["results"][0]
        self.assertEqual(draft["id"], self.challenge.pk)
        self.assertFalse(draft["published"])
        self.assertEqual(self.client.get(self.detail).status_code, 200)
        self.client.force_authenticate(None)
        for path in [
            self.detail,
            self.detail + "prizes/",
            self.detail + "sponsors/",
            self.url + "schedule/",
        ]:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
        self.client.force_authenticate(self.host)
        self.challenge.is_disabled = True
        self.challenge.save()
        self.assertFalse(self.client.get(self.hosted).data["results"])

    def test_host_only_data_requires_current_verified_manager_access(self):
        self.challenge.featured = True
        self.challenge.save()
        catalog = "/api/challenges/challenge/all/approved/public"
        for path in [catalog, "/api/challenges/featured/"]:
            self.assertNotIn("queue", self.client.get(path).data["results"][0])
        role = ChallengeHost.objects.create(
            user=self.member,
            team_name=self.organizer,
            status=ChallengeHost.PENDING,
            permissions=ChallengeHost.WRITE,
        )
        for state, grant in [
            (ChallengeHost.PENDING, ChallengeHost.WRITE),
            (ChallengeHost.DENIED, ChallengeHost.ADMIN),
            (ChallengeHost.ACCEPTED, ChallengeHost.READ),
            (ChallengeHost.ACCEPTED, ChallengeHost.RESTRICTED),
        ]:
            with self.subTest(state=state, grant=grant):
                role.status, role.permissions = state, grant
                role.save()
                self.assertNotIn("queue", self.client.get(self.detail).data)
                self.assertFalse(self.client.get(self.hosted).data["results"])
                self.assertNotIn(
                    "queue", self.client.get(catalog).data["results"][0]
                )
                self.assertEqual(
                    bool(self.client.get(self.organizers).data["results"]),
                    grant == ChallengeHost.READ,
                )
                for path in [
                    self.detail + "get_participant_teams/",
                    self.detail + "challenge_phase",
                    f"/api/analytics/challenges/{self.challenge.pk}/download_all_participants/?output=json",
                    f"/api/analytics/challenge/{self.challenge.pk}/team/count",
                    f"/api/challenges/{self.challenge.pk}/get_worker_logs/",
                ]:
                    self.assertEqual(
                        self.client.get(path).status_code, 403, path
                    )
        self.client.force_authenticate(self.host)
        self.assertIn("queue", self.client.get(self.detail).data)
        self.host.emailaddress_set.update(verified=False)
        self.assertNotIn("queue", self.client.get(self.detail).data)

    def test_schedule_only_identifies_the_current_accepted_team(self):
        schedule = self.url + "schedule/"
        self.assertEqual(
            self.client.get(schedule).data["participant_team"]["id"],
            self.team.pk,
        )
        self.assertFalse(self.client.get(schedule).data["approved"])
        self.challenge.approved_participant_teams.add(self.team)
        self.assertTrue(self.client.get(schedule).data["approved"])
        Participant.objects.create(
            team=self.team, user=self.stranger, status=Participant.PENDING
        )
        self.client.force_authenticate(self.stranger)
        self.assertIsNone(self.client.get(schedule).data["participant_team"])
        self.assertFalse(self.client.get(self.teams).data["results"])
        self.assertEqual(
            self.client.post(
                f"{self.teams}/{self.team.pk}/invite",
                {"email": self.host.email},
            ).status_code,
            403,
        )
        self.client.force_authenticate(None)
        response = self.client.get(schedule)
        self.assertIsNone(response.data["participant_team"])
        self.assertNotIn(self.member.email, str(response.data))

    def test_registration_checks_membership_and_challenge_visibility(self):
        self.challenge.participant_teams.remove(self.team)
        self.challenge.is_registration_open = True
        self.challenge.save()
        join = f"{self.detail}participant_team/{self.team.pk}"
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.post(join, {}).status_code, 403)
        self.client.force_authenticate(self.member)
        self.challenge.published = False
        self.challenge.save()
        self.assertEqual(self.client.post(join, {}).status_code, 404)
        self.assertFalse(self.challenge.participant_teams.exists())

    def test_nested_settings_require_objects_and_valid_ids(self):
        self.client.force_authenticate(self.host)
        path = self.url + "settings/"
        version = self.client.get(path).data["revision"]
        for key in ["phase", "split"]:
            for value in ["not a form", {"id": "wrong"}, [1], {"id": True}]:
                with self.subTest(key=key, value=value):
                    response = self.client.patch(
                        path, {"revision": version, key: value}, format="json"
                    )
                    self.assertEqual(response.status_code, 400)
