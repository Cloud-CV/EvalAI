"""The staff site remains Django admin. Exercise registrations and actual views."""

from django.contrib import admin
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

# Models registered by the original accounts, challenges, hosts, jobs,
# participants and web apps, regardless of the framework version.
FEATURES = set(
    """
Profile User Token JwtToken EmailAddress Challenge ChallengeConfiguration
ChallengePhase ChallengePhaseSplit ChallengeTemplate DatasetSplit Leaderboard
LeaderboardData StarChallenge UserInvitation ChallengeEvaluationCluster
PWCChallengeLeaderboard ChallengeSponsor ChallengePrize ChallengeHostTeam
ChallengeHost Submission Participant ParticipantTeam
Contact Subscribers Team
""".split()
)


class AdminContracts(TestCase):
    def test_every_original_model_has_a_working_staff_list(self):
        staff = User.objects.create_superuser(
            username="staff-review", email="staff@example.test", password=None
        )
        self.client.force_login(staff)
        self.assertEqual(
            self.client.get(reverse("admin:index")).status_code, 200
        )
        registry = {
            model._meta.concrete_model.__name__: model
            for model in admin.site._registry
        }
        self.assertFalse(FEATURES - set(registry), FEATURES - set(registry))
        for name in sorted(FEATURES):
            with self.subTest(model=name):
                opts = registry[name]._meta
                prefix = f"admin:{opts.app_label}_{opts.model_name}"
                response = self.client.get(reverse(prefix + "_changelist"))
                self.assertEqual(response.status_code, 200)
                if response.context["has_add_permission"]:
                    view = self.client.get(reverse(prefix + "_add"))
                    self.assertEqual(view.status_code, 200)

    def test_regular_member_cannot_open_staff_pages(self):
        user = User.objects.create_user(username="member-review")
        self.client.force_login(user)
        for name in (
            "admin:index",
            "admin:challenges_challenge_changelist",
            "admin:jobs_submission_changelist",
        ):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 302)
            self.assertTrue(
                response["Location"].startswith(reverse("admin:login"))
            )
