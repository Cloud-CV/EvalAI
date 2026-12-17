import csv
from datetime import timedelta
from io import StringIO

from allauth.account.models import EmailAddress
from challenges.models import Challenge
from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from hosts.models import ChallengeHost, ChallengeHostTeam


class MembershipReviewTests(TestCase):
    def setUp(self):
        self.url = reverse("admin:hosts_challengehostteam_changelist")
        self.reviewer = User.objects.create_user(
            username="reviewer", email="reviewer@example.test", is_staff=True
        )
        self.reviewer.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="hosts",
                codename__in=("view_challengehost", "view_challengehostteam"),
            )
        )
        self.client.force_login(self.reviewer)
        self.owner = User.objects.create_user(
            username="owner", email="owner@example.test"
        )
        self.team = ChallengeHostTeam.objects.create(
            team_name="selected team", created_by=self.owner
        )

    def export(self, *teams):
        return self.client.post(
            self.url,
            {
                "action": "review_memberships",
                "_selected_action": [team.pk for team in teams],
                "index": "0",
            },
        )

    def rows(self, *teams):
        response = self.export(*teams)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        self.assertIn("no-store", response["Cache-Control"])
        content = b"".join(response.streaming_content).decode()
        reader = csv.reader(StringIO(content))
        self.assertEqual(
            next(reader), ["team_id", "membership_id", "user_id", "reason"]
        )
        return list(reader)

    def test_selected_teams_with_no_eligible_admin_are_reported_without_writes(
        self,
    ):
        outsider = User.objects.create_user(
            username="member", email="member@example.test", is_active=False
        )
        grant = ChallengeHost.objects.create(
            team_name=self.team,
            user=outsider,
            permissions=ChallengeHost.ADMIN,
            status=ChallengeHost.SELF,
        )
        other = ChallengeHostTeam.objects.create(
            team_name="not selected", created_by=outsider
        )
        ChallengeHost.objects.create(
            team_name=other,
            user=outsider,
            permissions=ChallengeHost.WRITE,
            status=ChallengeHost.ACCEPTED,
        )
        before = list(ChallengeHost.objects.order_by("pk").values())
        team = str(self.team.pk)
        ids = [team, str(grant.pk), str(outsider.pk)]
        self.assertCountEqual(
            self.rows(self.team),
            [
                [team, "", "", "NO_ELIGIBLE_ADMIN"],
                ids + ["INACTIVE_ACCOUNT"],
                ids + ["NO_VERIFIED_EMAIL"],
                ids + ["SELF_NOT_CREATOR"],
            ],
        )
        self.assertEqual(
            list(ChallengeHost.objects.order_by("pk").values()), before
        )

    def test_staff_need_both_permissions_and_nonstaff_cannot_export(self):
        for codename in ("view_challengehost", "view_challengehostteam"):
            permission = Permission.objects.get(
                content_type__app_label="hosts", codename=codename
            )
            self.reviewer.user_permissions.remove(permission)
            response = self.export(self.team)
            self.assertNotIn("text/csv", response["Content-Type"])
            self.assertFalse(response.streaming)
            self.reviewer.user_permissions.add(permission)
        self.reviewer.is_staff = False
        self.reviewer.save()
        self.assertEqual(self.export(self.team).status_code, 302)
        self.client.logout()
        self.assertEqual(self.export(self.team).status_code, 302)

    def test_enabled_challenge_without_members_and_unused_teams(self):
        self.assertEqual(self.rows(self.team), [])
        challenge = Challenge.objects.create(
            title="Fixture challenge",
            creator=self.team,
            start_date=timezone.now(),
            end_date=timezone.now() + timedelta(days=1),
        )
        self.assertEqual(
            self.rows(self.team),
            [[str(self.team.pk), "", "", "NO_ELIGIBLE_ADMIN"]],
        )
        challenge.is_disabled = True
        challenge.save()
        self.assertEqual(self.rows(self.team), [])

    def test_existing_approval_is_unknown_even_for_an_eligible_admin(self):
        admin = ChallengeHost.objects.create(
            team_name=self.team,
            user=self.owner,
            permissions=ChallengeHost.ADMIN,
            status=ChallengeHost.ACCEPTED,
        )
        for email in ("primary@example.test", "secondary@example.test"):
            EmailAddress.objects.create(
                user=self.owner, email=email, verified=True
            )
        for status in (
            ChallengeHost.DENIED,
            ChallengeHost.PENDING,
            ChallengeHost.UNKNOWN,
        ):
            ChallengeHost.objects.create(
                team_name=self.team,
                user=self.reviewer,
                permissions=ChallengeHost.ADMIN,
                status=status,
            )
        second_team = ChallengeHostTeam.objects.create(
            team_name="another team", created_by=self.owner
        )
        ChallengeHost.objects.create(
            team_name=second_team,
            user=self.owner,
            permissions=ChallengeHost.ADMIN,
            status=ChallengeHost.SELF,
        )
        response = self.export(self.team, second_team)
        with self.assertNumQueries(2):
            records = list(
                csv.reader(
                    StringIO(b"".join(response.streaming_content).decode())
                )
            )
        self.assertEqual(
            records[1:],
            [
                [
                    str(self.team.pk),
                    str(admin.pk),
                    str(self.owner.pk),
                    "APPROVAL_UNRECORDED",
                ]
            ],
        )
        admin.status = ChallengeHost.SELF
        admin.save()
        self.assertEqual(self.rows(self.team), [])

    def test_verified_email_and_admin_permission_are_both_required(self):
        grant = ChallengeHost.objects.create(
            team_name=self.team,
            user=self.owner,
            permissions=ChallengeHost.ADMIN,
            status=ChallengeHost.SELF,
        )
        missing = [str(self.team.pk), "", "", "NO_ELIGIBLE_ADMIN"]
        self.assertIn(missing, self.rows(self.team))
        EmailAddress.objects.create(
            user=self.owner, email=self.owner.email, verified=True
        )
        self.assertEqual(self.rows(self.team), [])
        grant.permissions = ChallengeHost.WRITE
        grant.save()
        self.assertEqual(self.rows(self.team), [missing])
