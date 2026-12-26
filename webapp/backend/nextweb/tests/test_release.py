"""The steps that a staging release runs on a copy of the database."""

from datetime import timedelta
from io import StringIO

from allauth.account.models import EmailAddress
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from nextweb.reopen import reopen_challenges

from .base import ChallengeCase


class ReleaseTests(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.end_of_setup = self.end

    def reopens(self, **changes):
        past = timezone.now() - timedelta(days=30)
        type(self.challenge).objects.filter(pk=self.challenge.pk).update(
            end_date=past, workers=None, **changes
        )
        type(self.phase).objects.filter(pk=self.phase.pk).update(end_date=past)
        with connection.cursor() as cursor:
            reopen_challenges(cursor)
        self.challenge.refresh_from_db()
        self.phase.refresh_from_db()
        return self.challenge.end_date > timezone.now()

    def test_a_public_challenge_and_its_phases_reopen(self):
        self.assertTrue(self.reopens())
        self.assertEqual(self.phase.end_date, self.challenge.end_date)

    def test_hidden_and_disabled_challenges_stay_as_they_are(self):
        for change in (
            {"published": False},
            {"published": True, "approved_by_admin": False},
            {"approved_by_admin": True, "is_disabled": True},
        ):
            with self.subTest(change):
                self.assertFalse(self.reopens(**change))
                self.assertLess(self.phase.end_date, timezone.now())

    def test_a_challenge_that_is_still_open_keeps_its_end(self):
        with connection.cursor() as cursor:
            reopen_challenges(cursor)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.end_date, self.end_of_setup)

    def test_repeated_addresses_are_settled_once(self):
        now = timezone.now()
        for user, last in ((self.member, now), (self.stranger, None)):
            user.last_login = last
            user.save(update_fields=["last_login"])
        EmailAddress.objects.create(
            user=self.stranger, email="Member@Example.com", verified=True
        )
        EmailAddress.objects.create(
            user=self.member, email="MEMBER@example.com"
        )
        out = StringIO()
        call_command("settle_emails", stdout=out)
        self.assertIn("Removed 1 repeated", out.getvalue())
        self.assertIn("1 must be verified again", out.getvalue())
        self.assertNotIn("@", out.getvalue())
        rows = EmailAddress.objects.filter(email__iexact="member@example.com")
        self.assertEqual(
            {(r.user_id, r.verified) for r in rows},
            {(self.member.pk, True), (self.stranger.pk, False)},
        )
        out = StringIO()
        call_command("settle_emails", stdout=out)
        self.assertIn("Removed 0", out.getvalue())
