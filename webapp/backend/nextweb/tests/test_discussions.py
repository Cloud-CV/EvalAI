from .base import ChallengeCase


class Discussions(ChallengeCase):
    def setUp(self):
        super().setUp()
        self.challenge.enable_forum = True
        self.challenge.save(update_fields=["enable_forum"])
        self.base = self.url + "topics/"
        self.question = {
            "title": "Labels",
            "body": "What is the expected format?",
            "phase": self.phase.pk,
        }

    def post(self, url, values):
        return self.client.post(url, values, format="json")

    def start_topic(self):
        topic = self.post(self.base, self.question)
        self.assertEqual(topic.status_code, 201)
        return self.base + str(topic.data["id"]) + "/"

    def test_search_answers_and_host_pin(self):
        topic = self.start_topic()
        reply = self.post(topic, {"body": "Try text."})
        self.assertEqual(reply.status_code, 201)
        self.assertEqual(
            self.client.patch(topic, {"pin": reply.data["id"]}).status_code,
            403,
        )
        self.client.force_authenticate(self.host)
        self.assertEqual(
            self.client.patch(topic, {"pin": reply.data["id"]}).status_code,
            404,
        )
        answer = self.post(topic, {"body": "Use JSON."})
        self.assertEqual(
            self.client.patch(topic, {"pin": answer.data["id"]}).status_code,
            200,
        )
        self.client.force_authenticate(self.member)
        listing = self.client.get(
            self.base, {"q": "json", "phase": self.phase.pk}
        )
        self.assertEqual(listing.data["count"], 1)
        self.assertEqual(listing.data["results"][0]["reply_count"], 2)
        self.assertEqual(
            self.client.get(self.base, {"q": "irrelevant"}).data["count"], 0
        )
        thread = self.client.get(topic)
        self.assertEqual(thread.data["replies"][0]["body"], "Use JSON.")
        self.assertTrue(thread.data["replies"][0]["pinned"])
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.delete(topic).status_code, 403)
        self.client.force_authenticate(self.host)
        self.assertEqual(self.client.delete(topic).status_code, 204)

    def test_hidden_phases_and_disabled_discussions_are_private(self):
        self.phase.is_public = False
        self.phase.save()
        self.assertEqual(self.post(self.base, self.question).status_code, 404)
        self.client.force_authenticate(self.host)
        topic = self.start_topic()
        self.client.force_authenticate(self.member)
        self.assertEqual(self.client.get(self.base).data["count"], 0)
        self.assertEqual(self.client.get(topic).status_code, 404)
        self.challenge.enable_forum = False
        self.challenge.save(update_fields=["enable_forum"])
        self.assertEqual(self.client.get(self.base).status_code, 404)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.base).status_code, 401)
