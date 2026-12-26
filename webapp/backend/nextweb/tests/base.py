"""An isolated real EvalAI challenge, including the two membership types."""

import tempfile
from datetime import timedelta

from allauth.account.models import EmailAddress
from challenges.models import Challenge, ChallengePhase
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from hosts.models import ChallengeHost, ChallengeHostTeam
from jobs.models import Submission
from participants.models import Participant, ParticipantTeam
from rest_framework.test import APITestCase


class ChallengeSetup:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = override_settings(MEDIA_ROOT=directory.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.host = self.account("host")
        self.member = self.account("member")
        self.stranger = self.account("other")
        self.organizer = ChallengeHostTeam.objects.create(
            team_name="Organizer", created_by=self.host
        )
        ChallengeHost.objects.create(
            user=self.host,
            team_name=self.organizer,
            status=ChallengeHost.SELF,
            permissions=ChallengeHost.ADMIN,
        )
        self.team = ParticipantTeam.objects.create(
            team_name="Northstar",
            created_by=self.member,
        )
        Participant.objects.create(
            user=self.member, team=self.team, status=Participant.SELF
        )
        self.start = timezone.now() - timedelta(days=1)
        self.end = timezone.now() + timedelta(days=7)
        self.challenge = Challenge.objects.create(
            title="New challenge",
            creator=self.organizer,
            description="Overview",
            start_date=self.start,
            end_date=self.end,
            terms_and_conditions="Terms",
            submission_guidelines="Upload predictions",
            published=True,
            approved_by_admin=True,
            manual_participant_approval=True,
        )
        self.challenge.participant_teams.add(self.team)
        self.phase = self.new_phase("Development")
        self.url = f"/api/next/challenges/{self.challenge.pk}/"
        self.client.force_authenticate(self.member)

    def account(self, username):
        user = User.objects.create_user(
            username=username, email=username + "@example.com"
        )
        EmailAddress.objects.create(
            user=user, email=user.email, primary=True, verified=True
        )
        return user

    def new_phase(self, name):
        return ChallengePhase.objects.create(
            challenge=self.challenge,
            name=name,
            codename=name.lower(),
            description="Upload",
            start_date=self.start,
            end_date=self.end,
            max_submissions_per_day=10,
            max_submissions_per_month=20,
            max_submissions=50,
            is_public=True,
            leaderboard_public=True,
        )

    def submit(self, data=b"[1,0,1,1]", phase=None, public=True):
        return Submission.objects.create(
            challenge_phase=phase or self.phase,
            participant_team=self.team,
            created_by=self.member,
            input_file=SimpleUploadedFile("predictions.json", data),
            is_public=public,
        )


class ChallengeCase(ChallengeSetup, APITestCase):
    pass
