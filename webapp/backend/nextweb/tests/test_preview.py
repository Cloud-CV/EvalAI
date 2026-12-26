"""A shared challenge link shows a card with the challenge's own title."""

from io import BytesIO

from PIL import Image

from nextweb.preview import draw_title

from .base import ChallengeCase


class PreviewCards(ChallengeCase):
    def test_a_public_challenge_has_a_card_that_follows_its_title(self):
        path = f"/api/next/challenges/{self.challenge.pk}/card/"
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first["Content-Type"], "image/jpeg")
        with Image.open(BytesIO(first.content)) as image:
            self.assertEqual(
                (image.format, image.size), ("JPEG", (2400, 1260))
            )
        self.challenge.title = "Another title"
        self.challenge.save()
        self.assertNotEqual(self.client.get(path).content, first.content)
        for hidden in ("published", "approved_by_admin"):
            setattr(self.challenge, hidden, False)
            self.challenge.save()
            self.assertEqual(self.client.get(path).status_code, 404)
            setattr(self.challenge, hidden, True)

    def test_titles_fit_or_have_no_card(self):
        long = "Egocentric scene reconstruction and understanding " * 2
        for title in ("A", "Défi d’été – 2027™", long):
            self.assertTrue(draw_title(title), title)
        for title in ("", "\u4e2d\u6587\u6311\u6218", "x" * 100):
            self.assertIsNone(draw_title(title), title)
