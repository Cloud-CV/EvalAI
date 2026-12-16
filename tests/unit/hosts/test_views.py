from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse_lazy
from hosts.models import ChallengeHost, ChallengeHostTeam
from rest_framework import status
from rest_framework.test import APIClient, APITestCase


class BaseAPITestClass(APITestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)

        self.user = User.objects.create(
            username="someuser",
            email="user@test.com",
            password="secret_password",
        )

        EmailAddress.objects.create(
            user=self.user, email="user@test.com", primary=True, verified=True
        )

        self.invite_user = User.objects.create(
            username="otheruser",
            email="other@platform.com",
            password="other_secret_password",
        )

        self.challenge_host_team = ChallengeHostTeam.objects.create(
            team_name="Test Challenge Host Team", created_by=self.user
        )

        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.client.force_authenticate(user=self.user)

    def verify_invitee(self):
        EmailAddress.objects.create(
            user=self.invite_user,
            email=self.invite_user.email,
            primary=True,
            verified=True,
        )

    def authenticate_invitee(self):
        self.verify_invitee()
        self.client.force_authenticate(user=self.invite_user)


class GetChallengeHostTeamTest(BaseAPITestClass):
    url = reverse_lazy("hosts:get_challenge_host_team_list")

    def setUp(self):
        super(GetChallengeHostTeamTest, self).setUp()
        self.url = reverse_lazy("hosts:get_challenge_host_team_list")

        self.user2 = User.objects.create(
            username="someuser2",
            email="user2@test.com",
            password="secret_password",
        )

        EmailAddress.objects.create(
            user=self.user2,
            email="user2@test.com",
            primary=True,
            verified=True,
        )

        self.challenge_host2 = ChallengeHost.objects.create(
            user=self.user2,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.READ,
        )

    def test_get_challenge_host_team(self):
        expected = [
            {
                "id": self.challenge_host_team.pk,
                "team_name": self.challenge_host_team.team_name,
                "created_by": self.challenge_host_team.created_by.username,
                "team_url": self.challenge_host_team.team_url,
                "members": [
                    {
                        "id": self.challenge_host.id,
                        "permissions": self.challenge_host.permissions,
                        "status": self.challenge_host.status,
                        "team_name": self.challenge_host.team_name.id,
                        "user": self.challenge_host.user.username,
                    },
                    {
                        "id": self.challenge_host2.id,
                        "permissions": self.challenge_host2.permissions,
                        "status": self.challenge_host2.status,
                        "team_name": self.challenge_host2.team_name.id,
                        "user": self.challenge_host2.user.username,
                    },
                ],
            }
        ]

        response = self.client.get(self.url, {})
        self.assertEqual(response.data["results"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_listing_more_teams_takes_no_more_queries(self):
        """The teams' creators and members are read with the page, not
        once per team and member."""
        with CaptureQueriesContext(connection) as one_team:
            self.client.get(self.url, {})
        for number in range(3):
            team = ChallengeHostTeam.objects.create(
                team_name="Another team {}".format(number),
                created_by=self.user2,
            )
            for user in (self.user, self.user2):
                ChallengeHost.objects.create(
                    user=user,
                    team_name=team,
                    status=ChallengeHost.ACCEPTED,
                    permissions=ChallengeHost.ADMIN,
                )

        with CaptureQueriesContext(connection) as four_teams:
            response = self.client.get(self.url, {})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 4)
        self.assertEqual(
            [len(team["members"]) for team in response.data["results"]],
            [2, 2, 2, 2],
        )
        self.assertEqual(
            len(four_teams.captured_queries), len(one_team.captured_queries)
        )


class CreateChallengeHostTeamTest(BaseAPITestClass):
    url = reverse_lazy("hosts:get_challenge_host_team_list")

    def setUp(self):
        super(CreateChallengeHostTeamTest, self).setUp()
        self.data = {"team_name": "Test team"}

    def test_create_challenge_host_team_with_all_data(self):
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_create_challenge_host_team_when_team_with_same_name_already_exists(
        self,
    ):

        expected = {
            "team_name": [
                "challenge host team with this team name already exists."
            ]
        }

        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Trying to create a team with the same team name
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, expected)

    def test_create_challenge_host_team_with_no_data(self):
        del self.data["team_name"]
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class GetParticularChallengeHostTeam(BaseAPITestClass):
    def setUp(self):
        super(GetParticularChallengeHostTeam, self).setUp()
        self.url = reverse_lazy(
            "hosts:get_challenge_host_team_details",
            kwargs={"pk": self.challenge_host_team.pk},
        )

        self.user2 = User.objects.create(
            username="someuser2",
            email="user2@test.com",
            password="secret_password",
        )

        EmailAddress.objects.create(
            user=self.user2,
            email="user2@test.com",
            primary=True,
            verified=True,
        )

        self.challenge_host2 = ChallengeHost.objects.create(
            user=self.user2,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.READ,
        )

    def test_get_particular_challenge_host_team(self):
        expected = {
            "id": self.challenge_host_team.pk,
            "team_name": self.challenge_host_team.team_name,
            "created_by": self.user.username,
            "team_url": self.challenge_host_team.team_url,
            "members": [
                {
                    "id": self.challenge_host.id,
                    "permissions": self.challenge_host.permissions,
                    "status": self.challenge_host.status,
                    "team_name": self.challenge_host.team_name.id,
                    "user": self.challenge_host.user.username,
                },
                {
                    "id": self.challenge_host2.id,
                    "permissions": self.challenge_host2.permissions,
                    "status": self.challenge_host2.status,
                    "team_name": self.challenge_host2.team_name.id,
                    "user": self.challenge_host2.user.username,
                },
            ],
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class UpdateParticularChallengeHostTeam(BaseAPITestClass):
    def setUp(self):
        super(UpdateParticularChallengeHostTeam, self).setUp()
        self.url = reverse_lazy(
            "hosts:get_challenge_host_team_details",
            kwargs={"pk": self.challenge_host_team.pk},
        )
        self.data = {"team_name": "Test Team"}
        self.partial_update_team_name = "Partial Update Test Team"
        self.update_team_name = "All Update Test Team"

    def test_particular_challenge_host_team_partial_update(self):
        self.data = {"team_name": self.partial_update_team_name}
        expected = {
            "id": self.challenge_host_team.pk,
            "team_name": self.partial_update_team_name,
            "created_by": self.user.username,
            "team_url": self.challenge_host_team.team_url,
        }
        response = self.client.patch(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_host_team_update(self):
        self.data = {"team_name": self.update_team_name}
        expected = {
            "id": self.challenge_host_team.pk,
            "team_name": self.update_team_name,
            "created_by": self.user.username,
            "team_url": self.challenge_host_team.team_url,
        }
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_host_team_update_with_no_data(self):
        self.data = {"team_name": ""}
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_particular_challenge_host_team_does_not_exist(self):
        self.url = reverse_lazy(
            "hosts:get_challenge_host_team_details",
            kwargs={"pk": self.challenge_host_team.pk + 1},
        )
        expected = {"error": "ChallengeHostTeam does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)


class DeleteParticularChallengeHostTeam(BaseAPITestClass):
    def setUp(self):
        super(DeleteParticularChallengeHostTeam, self).setUp()
        self.url = reverse_lazy(
            "hosts:get_challenge_host_team_details",
            kwargs={"pk": self.challenge_host_team.pk},
        )

    # TODO: Add test back with API
    # def test_particular_challenge_host_team_delete(self):
    #     response = self.client.delete(self.url, {})
    #     self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class GetChallengeHostTest(BaseAPITestClass):
    def setUp(self):
        super(GetChallengeHostTest, self).setUp()
        self.url = reverse_lazy(
            "hosts:get_challenge_host_list",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )

    def test_get_challenge_team(self):
        expected = [
            {
                "id": self.challenge_host.pk,
                "user": self.challenge_host.user.username,
                "team_name": self.challenge_host.team_name.pk,
                "status": self.challenge_host.status,
                "permissions": self.challenge_host.permissions,
            }
        ]

        response = self.client.get(self.url, {})
        self.assertEqual(response.data["results"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_get_challenge_team_with_status_as_query_parameter(self):
        self.data = {"status": ChallengeHost.ACCEPTED}
        expected = [
            {
                "id": self.challenge_host.pk,
                "user": self.challenge_host.user.username,
                "team_name": self.challenge_host.team_name.pk,
                "status": self.challenge_host.status,
                "permissions": self.challenge_host.permissions,
            }
        ]
        response = self.client.get(self.url, self.data)
        self.assertEqual(response.data["results"], expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_host_team_for_challenge_host_does_not_exist(
        self,
    ):
        self.url = reverse_lazy(
            "hosts:get_challenge_host_list",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk + 1},
        )
        expected = {"error": "ChallengeHostTeam does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)


class CreateChallengeHostTest(BaseAPITestClass):
    def setUp(self):
        super(CreateChallengeHostTest, self).setUp()
        self.url = reverse_lazy(
            "hosts:get_challenge_host_list",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        self.data = {
            "status": ChallengeHost.SELF,
            "permissions": ChallengeHost.ADMIN,
        }

    def test_membership_requires_authentication_and_verified_email(self):
        self.client.force_authenticate(user=None)
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        # Use the existing admin so a team check cannot mask a missing
        # email-verification check.
        EmailAddress.objects.filter(user=self.user).update(verified=False)
        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_verified_user_cannot_join_another_host_team(self):
        self.authenticate_invitee()

        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(
            ChallengeHost.objects.filter(user=self.invite_user).exists()
        )
        teams = self.client.get(
            reverse_lazy("hosts:get_challenge_host_team_list")
        )
        self.assertEqual(teams.data["count"], 0)

    def test_only_creator_can_initialize_empty_team(self):
        response = self.client.post(
            reverse_lazy("hosts:get_challenge_host_team_list"),
            {"team_name": "New team", "created_by": self.invite_user.username},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        team = ChallengeHostTeam.objects.get(pk=response.data["id"])
        self.assertEqual(team.created_by, self.user)
        url = reverse_lazy(
            "hosts:get_challenge_host_list",
            kwargs={"challenge_host_team_pk": team.pk},
        )
        self.authenticate_invitee()
        self.assertEqual(
            self.client.post(url, self.data).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertFalse(team.challengehost_set.exists())

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            url,
            {
                **self.data,
                "user": self.invite_user.username,
                "team_name": self.challenge_host_team.pk,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        member = team.challengehost_set.get()
        self.assertEqual(member.user, self.user)
        self.assertEqual(member.status, ChallengeHost.SELF)
        self.assertEqual(member.permissions, ChallengeHost.ADMIN)

    def test_create_challenge_host_team_with_all_data(self):
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["id"], self.challenge_host.pk)
        self.assertEqual(self.challenge_host_team.challengehost_set.count(), 1)

    def test_create_challenge_host_team_with_no_data(self):
        del self.data["status"]
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class HostMembershipAuthorizationTest(BaseAPITestClass):
    def setUp(self):
        super().setUp()
        self.authenticate_invitee()
        self.team_url = reverse_lazy(
            "hosts:get_challenge_host_team_details",
            kwargs={"pk": self.challenge_host_team.pk},
        )
        self.members_url = reverse_lazy(
            "hosts:get_challenge_host_list",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        self.admin_data = {
            "status": ChallengeHost.ACCEPTED,
            "permissions": ChallengeHost.ADMIN,
        }
        self.other_team = ChallengeHostTeam.objects.create(
            team_name="Other", created_by=self.invite_user
        )
        self.other_host = ChallengeHost.objects.create(
            user=self.invite_user, team_name=self.other_team, **self.admin_data
        )

    def add_member(self, permissions=ChallengeHost.WRITE):
        return ChallengeHost.objects.create(
            user=self.invite_user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=permissions,
        )

    def member_url(self, member):
        return reverse_lazy(
            "hosts:get_challenge_host_details",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "pk": member.pk,
            },
        )

    def test_admin_of_another_team_cannot_join_or_take_ownership(self):
        for method in (self.client.put, self.client.patch):
            response = method(self.team_url, {"team_name": "Renamed"})
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.challenge_host_team.refresh_from_db()
        self.assertEqual(self.challenge_host_team.created_by, self.user)
        response = self.client.post(self.members_url, self.admin_data)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.challenge_host_team.challengehost_set.get(),
            self.challenge_host,
        )

    def test_outsider_cannot_replace_or_remove_a_member(self):
        url = self.member_url(self.challenge_host)
        for method in (self.client.put, self.client.patch, self.client.delete):
            with self.subTest(method=method.__name__):
                response = method(url, self.admin_data)
                self.assertEqual(
                    response.status_code, status.HTTP_403_FORBIDDEN
                )
        self.challenge_host.refresh_from_db()
        self.assertEqual(self.challenge_host.user, self.user)

    def test_member_must_belong_to_the_team_in_the_url(self):
        self.client.force_authenticate(user=self.user)
        url = self.member_url(self.other_host)
        for method in (
            self.client.get,
            self.client.put,
            self.client.patch,
            self.client.delete,
        ):
            with self.subTest(method=method.__name__):
                response = method(url, self.admin_data)
                self.assertEqual(
                    response.status_code, status.HTTP_404_NOT_FOUND
                )
        self.other_host.refresh_from_db()
        self.assertEqual(self.other_host.team_name, self.other_team)
        self.assertEqual(self.other_host.user, self.invite_user)

    def test_creator_who_left_an_existing_team_needs_an_invitation(self):
        member = self.add_member()
        self.challenge_host.delete()
        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.members_url, self.admin_data)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.challenge_host_team.challengehost_set.get(), member
        )

    def test_team_with_a_challenge_cannot_restart_membership_setup(self):
        self.challenge_host_team.challenge_creator.create(title="Hosted")
        self.challenge_host.delete()
        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.members_url, self.admin_data)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.challenge_host_team.challengehost_set.exists())

    def test_last_host_cannot_abandon_an_enabled_challenge(self):
        challenge = self.challenge_host_team.challenge_creator.create(
            title="Hosted", published=True, approved_by_admin=True
        )
        admin = self.add_member(ChallengeHost.ADMIN)
        self.challenge_host.delete()
        leave = reverse_lazy(
            "hosts:remove_self_from_challenge_host_team",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        for url in (leave, self.member_url(admin)):
            with self.subTest(url=str(url)):
                response = self.client.delete(url)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST
                )
                admin.refresh_from_db()

        challenge.is_disabled = True
        challenge.save(update_fields=["is_disabled"])
        self.assertEqual(
            self.client.delete(leave).status_code, status.HTTP_204_NO_CONTENT
        )

    def test_last_admin_must_hand_over_before_leaving_a_team_with_members(
        self,
    ):
        member = self.add_member()
        self.client.force_authenticate(user=self.user)
        detail = self.member_url(self.challenge_host)
        leave = reverse_lazy(
            "hosts:remove_self_from_challenge_host_team",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        for method, url, data in (
            (self.client.patch, detail, {"status": ChallengeHost.DENIED}),
            (
                self.client.put,
                detail,
                {
                    "status": ChallengeHost.ACCEPTED,
                    "permissions": ChallengeHost.WRITE,
                },
            ),
            (self.client.delete, detail, {}),
            (self.client.delete, leave, {}),
        ):
            with self.subTest(method=method.__name__, url=str(url)):
                response = method(url, data)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST
                )
                self.challenge_host.refresh_from_db()
                self.assertEqual(
                    self.challenge_host.status, ChallengeHost.ACCEPTED
                )
                self.assertEqual(
                    self.challenge_host.permissions, ChallengeHost.ADMIN
                )

        response = self.client.patch(
            self.member_url(member), {"permissions": ChallengeHost.ADMIN}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.delete(leave).status_code, status.HTTP_204_NO_CONTENT
        )
        member.refresh_from_db()
        self.assertEqual(member.permissions, ChallengeHost.ADMIN)
        self.assertEqual(
            self.challenge_host_team.challengehost_set.get(), member
        )

    def test_inactive_admin_cannot_take_over_for_last_active_admin(self):
        inactive = self.add_member(ChallengeHost.ADMIN)
        inactive.status = ChallengeHost.PENDING
        inactive.save()
        self.client.force_authenticate(user=self.user)
        response = self.client.delete(self.member_url(self.challenge_host))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.challenge_host.refresh_from_db()

    def test_disabled_account_cannot_take_over_as_the_only_admin(self):
        self.add_member(ChallengeHost.ADMIN)
        self.invite_user.is_active = False
        self.invite_user.save(update_fields=["is_active"])
        self.client.force_authenticate(user=self.user)
        response = self.client.delete(self.member_url(self.challenge_host))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.challenge_host.refresh_from_db()

    def test_unverified_account_cannot_take_over_as_the_only_admin(self):
        self.add_member(ChallengeHost.ADMIN)
        EmailAddress.objects.filter(user=self.invite_user).update(
            verified=False
        )
        self.client.force_authenticate(user=self.user)
        response = self.client.patch(
            self.member_url(self.challenge_host),
            {"permissions": ChallengeHost.WRITE},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.challenge_host.refresh_from_db()
        self.assertEqual(self.challenge_host.permissions, ChallengeHost.ADMIN)

    def test_invited_member_cannot_promote_self_or_become_creator(self):
        member = self.add_member()
        response = self.client.patch(
            self.team_url,
            {
                "created_by": self.invite_user.username,
                "team_url": "https://example.org",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.challenge_host_team.refresh_from_db()
        self.assertEqual(self.challenge_host_team.created_by, self.user)
        for method, url in (
            (self.client.post, self.members_url),
            (self.client.patch, self.member_url(member)),
        ):
            response = method(url, self.admin_data)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        member.refresh_from_db()
        self.assertEqual(member.permissions, ChallengeHost.WRITE)

    def test_admin_edit_preserves_membership_identity(self):
        member = self.add_member()
        self.client.force_authenticate(user=self.user)
        for method, data in (
            (self.client.patch, {"permissions": ChallengeHost.READ}),
            (
                self.client.put,
                {
                    "user": self.user.username,
                    "team_name": self.other_team.pk,
                    "permissions": ChallengeHost.WRITE,
                    "status": ChallengeHost.ACCEPTED,
                },
            ),
        ):
            with self.subTest(method=method.__name__):
                response = method(self.member_url(member), data)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                member.refresh_from_db()
                self.assertEqual(member.user, self.invite_user)
                self.assertEqual(member.team_name, self.challenge_host_team)
                self.assertEqual(member.permissions, data["permissions"])

    def test_inactive_membership_cannot_approve_anyone(self):
        invite_url = reverse_lazy(
            "hosts:invite_host_to_team",
            kwargs={"pk": self.challenge_host_team.pk},
        )
        guest = User.objects.create(
            username="guest", email="guest@example.com"
        )
        member = self.add_member(ChallengeHost.ADMIN)
        for state in (
            ChallengeHost.PENDING,
            ChallengeHost.DENIED,
            ChallengeHost.UNKNOWN,
        ):
            with self.subTest(state=state):
                member.status = state
                member.save()
                teams = self.client.get(
                    reverse_lazy("hosts:get_challenge_host_team_list")
                )
                self.assertEqual(
                    [team["id"] for team in teams.data["results"]],
                    [self.other_team.pk],
                )
                response = self.client.post(self.members_url, self.admin_data)
                self.assertEqual(
                    response.status_code, status.HTTP_403_FORBIDDEN
                )
                response = self.client.patch(
                    self.member_url(member), self.admin_data
                )
                self.assertEqual(
                    response.status_code, status.HTTP_403_FORBIDDEN
                )
                response = self.client.post(invite_url, {"email": guest.email})
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST
                )
                self.assertFalse(
                    ChallengeHost.objects.filter(user=guest).exists()
                )


class GetParticularChallengeHost(BaseAPITestClass):
    def setUp(self):
        super(GetParticularChallengeHost, self).setUp()
        self.url = reverse_lazy(
            "hosts:get_challenge_host_details",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "pk": self.challenge_host.pk,
            },
        )

    def test_get_particular_challenge_host(self):
        expected = {
            "id": self.challenge_host.pk,
            "user": self.challenge_host.user.username,
            "team_name": self.challenge_host.team_name.pk,
            "status": self.challenge_host.status,
            "permissions": self.challenge_host.permissions,
        }
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_host_does_not_exist(self):
        self.inavlid_challenge_pk = self.challenge_host.pk + 1
        self.url = reverse_lazy(
            "hosts:get_challenge_host_details",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "pk": self.inavlid_challenge_pk,
            },
        )
        expected = {
            "detail": "ChallengeHost "
            + str(self.inavlid_challenge_pk)
            + " does not exist"
        }
        response = self.client.get(self.url, {})
        self.assertDictEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_particular_challenge_host_team_for_challenge_host_does_not_exist(
        self,
    ):
        self.url = reverse_lazy(
            "hosts:get_challenge_host_details",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk + 1,
                "pk": self.challenge_host.pk,
            },
        )
        expected = {"error": "ChallengeHostTeam does not exist"}
        response = self.client.get(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)


class UpdateParticularChallengeHost(BaseAPITestClass):
    def setUp(self):
        super(UpdateParticularChallengeHost, self).setUp()
        # These tests change the caller's own admin status.
        self.verify_invitee()
        ChallengeHost.objects.create(
            user=self.invite_user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )
        self.url = reverse_lazy(
            "hosts:get_challenge_host_details",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "pk": self.challenge_host.pk,
            },
        )
        self.data = {
            "status": ChallengeHost.SELF,
            "permissions": ChallengeHost.WRITE,
        }
        self.partial_update_data = {"status": ChallengeHost.DENIED}

    def test_particular_challenge_host_partial_update(self):
        expected = {
            "id": self.challenge_host.pk,
            "user": self.challenge_host.user.username,
            "team_name": self.challenge_host.team_name.pk,
            "status": ChallengeHost.DENIED,
            "permissions": self.challenge_host.permissions,
        }
        response = self.client.patch(self.url, self.partial_update_data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_host_update(self):
        expected = {
            "id": self.challenge_host.pk,
            "user": self.challenge_host.user.username,
            "team_name": self.challenge_host.team_name.pk,
            "status": ChallengeHost.SELF,
            "permissions": ChallengeHost.WRITE,
        }
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_particular_challenge_host_update_with_no_data(self):
        self.data = {"status": ""}
        response = self.client.put(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class DeleteParticularChallengeHost(BaseAPITestClass):
    def setUp(self):
        super(DeleteParticularChallengeHost, self).setUp()
        self.url = reverse_lazy(
            "hosts:get_challenge_host_details",
            kwargs={
                "challenge_host_team_pk": self.challenge_host_team.pk,
                "pk": self.challenge_host.pk,
            },
        )

    def test_particular_challenge_host_delete(self):
        response = self.client.delete(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class CreateChallengeHostAndTeam(BaseAPITestClass):
    url = reverse_lazy("hosts:create_challenge_host_team")

    def setUp(self):
        super(CreateChallengeHostAndTeam, self).setUp()
        self.data = {"team_name": "Test Challenge Host and Team"}

    def test_create_challenge_host_and_team_with_all_data(self):
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        member = ChallengeHost.objects.get(team_name_id=response.data["id"])
        self.assertEqual(member.user, self.user)
        self.assertEqual(member.status, ChallengeHost.SELF)
        self.assertEqual(member.permissions, ChallengeHost.ADMIN)

    def test_create_challenge_host_and_team_with_no_data(self):
        del self.data["team_name"]
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class RemoveChallengeHostFromTeamHimselfTest(BaseAPITestClass):
    def setUp(self):
        super(RemoveChallengeHostFromTeamHimselfTest, self).setUp()

        self.challenge_host = ChallengeHost.objects.create(
            user=self.user,
            team_name=self.challenge_host_team,
            status=ChallengeHost.ACCEPTED,
            permissions=ChallengeHost.ADMIN,
        )

        self.url = reverse_lazy(
            "hosts:remove_self_from_challenge_host_team",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )

    def test_when_challenge_host_team_does_not_exist(self):
        self.url = reverse_lazy(
            "hosts:remove_self_from_challenge_host_team",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk + 1},
        )

        expected = {"error": "ChallengeHostTeam does not exist"}

        response = self.client.delete(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_when_a_challenge_host_is_successfully_removed_from_team(self):
        self.url = reverse_lazy(
            "hosts:remove_self_from_challenge_host_team",
            kwargs={"challenge_host_team_pk": self.challenge_host_team.pk},
        )
        response = self.client.delete(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class InviteHostToTeamTest(BaseAPITestClass):
    url = reverse_lazy("hosts:invite_host_to_team")

    def setUp(self):
        super(InviteHostToTeamTest, self).setUp()
        self.data = {"email": self.invite_user.email}
        self.url = reverse_lazy(
            "hosts:invite_host_to_team",
            kwargs={"pk": self.challenge_host_team.pk},
        )

    def test_invite_host_to_team_with_all_data(self):
        expected = {
            "message": "User has been added successfully to the host team"
        }
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        member = self.challenge_host_team.challengehost_set.get(
            user=self.invite_user
        )
        self.assertEqual(member.status, ChallengeHost.ACCEPTED)
        self.assertEqual(member.permissions, ChallengeHost.WRITE)

    def test_invite_host_to_team_with_no_data(self):
        del self.data["email"]
        expected = {"error": "User does not exist with this email address!"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_invite_self_to_team(self):
        self.data = {"email": self.user.email}
        expected = {"error": "User is already part of the team!"}
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_invite_user_which_does_not_exist_to_team(self):
        self.data = {"email": "userwhichdoesnotexist@platform.com"}
        expected = {"error": "User does not exist with this email address!"}
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_particular_challenge_host_team_for_invite_does_not_exist(self):
        self.url = reverse_lazy(
            "hosts:invite_host_to_team",
            kwargs={"pk": self.challenge_host_team.pk + 1},
        )
        expected = {"error": "Host Team does not exist"}
        response = self.client.post(self.url, {})
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)

    def test_when_requesting_user_is_not_part_of_team(self):

        # Create a new user and make a request using this user which doesn't
        # belong to any team and still trying to invite other people
        temp_user = User.objects.create(
            username="username", password="password", email="temp@example.com"
        )

        EmailAddress.objects.create(
            user=temp_user,
            email="temp@example.com",
            primary=True,
            verified=True,
        )

        self.client.force_authenticate(user=temp_user)

        self.url = reverse_lazy(
            "hosts:invite_host_to_team",
            kwargs={"pk": self.challenge_host_team.pk},
        )
        expected = {"error": "You are not a member of this team!"}
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.data, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
