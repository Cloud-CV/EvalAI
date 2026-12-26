"""Only send fields used in search, lists and host cards."""

from challenges.models import Challenge
from django.db import connection
from django.test.utils import CaptureQueriesContext

from .base import ChallengeCase


class SearchSummaries(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.path = "/api/next/catalog/"
        self.challenge.description = "Large evaluation details " * 3000
        self.challenge.featured = True
        self.challenge.is_approval_requested = True
        self.challenge.save()

    def test_search_returns_the_same_public_ids_without_details_or_host_fields(
        self,
    ):
        self.client.force_authenticate(self.host)
        old = self.client.get("/api/challenges/challenge/all/approved/public")
        new = self.client.get(self.path)
        self.assertEqual(new.status_code, 200)
        for key in ("count", "next", "previous"):
            self.assertEqual(new.data[key], old.data[key])
        row = new.data["results"][0]
        self.assertEqual(row["id"], self.challenge.pk)
        self.assertEqual(
            row["creator"],
            {"id": self.organizer.pk, "team_name": self.organizer.team_name},
        )
        for name in (
            "title",
            "start_date",
            "end_date",
            "list_tags",
            "domain_name",
            "short_description",
            "has_prize",
            "image",
        ):
            self.assertEqual(row[name], old.data["results"][0][name])
        for name in (
            "description",
            "submission_guidelines",
            "evaluation_details",
            "queue",
            "banned_email_ids",
            "is_approval_requested",
        ):
            self.assertNotIn(name, row)
        self.assertLess(len(new.content), len(old.content) // 10)
        managed = self.client.get("/api/next/hosted/").data["results"][0]
        self.assertTrue(managed["is_approval_requested"])
        self.assertNotIn("queue", managed)
        self.assertNotIn("description", managed)

    def test_featured_and_public_visibility_stay_in_sync(self):
        self.client.force_authenticate(None)
        for url in (self.path, self.path + "featured/"):
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.get(url).data["count"], 1)
        Challenge.objects.update(featured=False)
        self.assertEqual(
            self.client.get(self.path + "featured/").data["count"], 0
        )
        for update in (
            {"approved_by_admin": False},
            {"published": False},
            {"is_disabled": True},
        ):
            Challenge.objects.update(
                approved_by_admin=True,
                published=True,
                is_disabled=False,
                featured=True,
            )
            Challenge.objects.update(**update)
            for url in (self.path, self.path + "featured/"):
                self.assertEqual(self.client.get(url).data["count"], 0)

    def test_organizer_and_cards_have_bounded_queries_in_a_large_catalog(self):
        self.client.force_authenticate(None)
        Challenge.objects.bulk_create(
            [
                Challenge(
                    creator=self.organizer,
                    title=f"Extra {i}",
                    start_date=self.start,
                    end_date=self.end,
                    approved_by_admin=True,
                    published=True,
                )
                for i in range(165)
            ]
        )
        with CaptureQueriesContext(connection) as ctx:
            result = self.client.get(self.path)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data["count"], 166)
        self.assertEqual(len(result.data["results"]), 150)
        self.assertLessEqual(len(ctx), 3)
        last = self.client.get(self.path + "?page=2")
        self.assertEqual(len(last.data["results"]), 16)
        self.assertIsNone(last.data["next"])
