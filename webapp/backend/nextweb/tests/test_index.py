from challenges.models import StarChallenge

from .base import ChallengeCase


class IndexTest(ChallengeCase):
    def test_public_statistics_are_separate_from_personal_saved_and_joined_state(
        self,
    ):
        self.submit()
        StarChallenge.objects.create(
            user=self.member, challenge=self.challenge, is_starred=True
        )
        url = "/api/next/index/"
        first = self.client.get(url).data[str(self.challenge.pk)]
        self.assertTrue(first["joined"] and first["starred"])
        self.assertEqual(first["team_count"], 1)
        self.assertEqual(first["submission_count"], 1)
        self.client.force_authenticate(None)
        other = self.client.get(url).data[str(self.challenge.pk)]
        self.assertFalse(other["joined"] or other["starred"])
        self.challenge.published = False
        self.challenge.save()
        self.assertNotIn(str(self.challenge.pk), self.client.get(url).data)
