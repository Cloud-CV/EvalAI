from hosts.models import ChallengeHost
from participants.models import Participant

from .base import ChallengeCase


class TeamContracts(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.host_path = f"/api/hosts/challenge_host_team/{self.organizer.pk}"
        self.invite = (
            f"/api/hosts/challenge_host_teams/{self.organizer.pk}/invite"
        )
        self.participants = (
            f"/api/participants/participant_team/{self.team.pk}"
        )

    def test_invites_add_existing_members_once_in_both_team_types(self):
        self.client.force_authenticate(self.host)
        address = {"email": self.stranger.email}
        self.assertEqual(
            self.client.post(self.invite, address, format="json").status_code,
            202,
        )
        self.assertEqual(
            self.client.post(self.invite, address, format="json").status_code,
            406,
        )
        row = ChallengeHost.objects.get(
            team_name=self.organizer, user=self.stranger
        )
        self.assertEqual(
            (row.permissions, row.status),
            (ChallengeHost.WRITE, ChallengeHost.ACCEPTED),
        )
        self.client.force_authenticate(self.stranger)
        self.assertEqual(
            self.client.get(self.url + "settings/").status_code, 200
        )
        leave = (
            f"/api/hosts/remove_self_from_challenge_host/{self.organizer.pk}"
        )
        self.assertEqual(self.client.delete(leave).status_code, 204)
        self.assertEqual(
            self.client.get(self.url + "settings/").status_code, 403
        )
        self.client.force_authenticate(self.member)
        response = self.client.post(
            self.participants + "/invite", address, format="json"
        )
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(
            Participant.objects.get(team=self.team, user=self.stranger).status,
            Participant.ACCEPTED,
        )
        self.assertEqual(
            self.client.post(
                self.participants + "/invite", address, format="json"
            ).status_code,
            406,
        )

    def test_edit_is_scoped_and_cannot_change_host_team_ownership(self):
        self.assertEqual(
            self.client.patch(
                self.host_path, {"team_name": "Other"}, format="json"
            ).status_code,
            403,
        )
        self.assertEqual(self.client.get(self.host_path).status_code, 403)
        self.client.force_authenticate(self.host)
        self.assertEqual(
            self.client.post(
                self.invite, {"email": self.stranger.email}, format="json"
            ).status_code,
            202,
        )
        self.client.force_authenticate(self.stranger)
        self.assertEqual(
            self.client.patch(
                self.host_path, {"team_name": "Edited"}, format="json"
            ).status_code,
            200,
        )
        self.organizer.refresh_from_db()
        self.assertEqual(self.organizer.team_name, "Edited")
        self.assertEqual(self.organizer.created_by, self.host)
        for values in [
            {"team_url": "file:///internal"},
            {"created_by": self.stranger.username},
            {"team_name": "  "},
        ]:
            self.assertEqual(
                self.client.patch(
                    self.host_path, values, format="json"
                ).status_code,
                400,
            )

    def test_restricted_or_pending_host_members_cannot_modify_challenge_or_add_members(
        self,
    ):
        membership = ChallengeHost.objects.create(
            user=self.member,
            team_name=self.organizer,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.READ,
        )
        for permission, status in [
            (ChallengeHost.READ, ChallengeHost.ACCEPTED),
            (ChallengeHost.RESTRICTED, ChallengeHost.ACCEPTED),
            (ChallengeHost.ADMIN, ChallengeHost.PENDING),
            (ChallengeHost.WRITE, ChallengeHost.DENIED),
        ]:
            membership.permissions = permission
            membership.status = status
            membership.save()
            self.assertEqual(
                self.client.put(
                    self.url + f"teams/{self.team.pk}/approval/",
                    {"approved": True},
                    format="json",
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    self.invite, {"email": self.stranger.email}, format="json"
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.patch(
                    self.host_path, {"team_name": "No"}, format="json"
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    f"/api/next/teams/{self.organizer.pk}/create/",
                    {"mode": "draft"},
                    format="json",
                ).status_code,
                403,
            )
        self.assertFalse(self.challenge.approved_participant_teams.exists())
