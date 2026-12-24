import importlib
import io
import os
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from botocore.credentials import Credentials
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, override_settings
from jobs.s3_retention import attach_artifact_retention_tags

ROLE = Credentials("role-id", "role-secret", "role-session-token")


@override_settings(
    AWS_STORAGE_BUCKET_NAME="evalai",
    AWS_ACCESS_KEY_ID=None,
    AWS_SECRET_ACCESS_KEY=None,
    AWS_S3_REGION_NAME="us-east-1",
    AWS_S3_SIGNATURE_VERSION="s3v4",
    AWS_S3_CUSTOM_DOMAIN="cdn.example.org",
)
class CustomStoragesTest(SimpleTestCase):
    def setUp(self):
        environment = {"SECRET_KEY": "a-unique-secret-key-used-only-by-tests"}
        patches = [
            mock.patch.dict(os.environ, environment),
            # Stands in for the temporary credentials of the server's role.
            mock.patch(
                "botocore.session.Session.get_credentials", return_value=ROLE
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            os.environ.pop(name, None)
        # django-storages reads settings when its classes are defined.
        for name in (
            "settings.common",
            "settings.prod",
            "storages.backends.s3boto3",
            "settings.custom_storages",
        ):
            module = importlib.reload(importlib.import_module(name))
        self.storages = module

    def save(self, storage, content):
        sent = {}

        def upload(_, params):
            sent.update(params, Body=params["Body"].read())
            return mock.Mock(status_code=200), {}

        with mock.patch(
            "botocore.client.BaseClient._make_request",
            side_effect=lambda model, request, context: upload(
                model,
                {
                    "Body": request["body"],
                    "Url": request["url"],
                    "Headers": request["headers"],
                },
            ),
        ):
            storage.save("folder/file.txt", content)
        return sent

    def test_uploads_use_the_server_role(self):
        sent = self.save(self.storages.MediaStorage(), ContentFile(b"hello"))

        self.assertEqual(
            sent["Url"],
            "https://evalai.s3.amazonaws.com/media/folder/file.txt",
        )
        self.assertEqual(sent["Headers"]["x-amz-acl"], "public-read")

    def test_submissions_are_uploaded_without_an_acl(self):
        sent = self.save(
            self.storages.SubmissionStorage(), ContentFile(b"hello")
        )

        self.assertNotIn("x-amz-acl", sent["Headers"])

    def test_text_is_uploaded_as_utf8(self):
        content = ContentFile('{"team": "Zoë"}')

        sent = self.save(self.storages.SubmissionStorage(), content)

        self.assertIn('{"team": "Zoë"}'.encode("utf-8"), sent["Body"])
        content.seek(0)
        self.assertEqual(content.read(), '{"team": "Zoë"}')

    def test_retention_tags_are_part_of_the_upload(self):
        shared = self.storages.SubmissionStorage()
        field = SimpleNamespace(storage=shared)
        with mock.patch.multiple(
            "jobs.s3_retention",
            should_tag_submission_artifacts=lambda submission: True,
            build_submission_artifact_s3_tags=lambda submission: {
                "retention-tier": "14_days"
            },
        ):
            attach_artifact_retention_tags(None, field)

        sent = self.save(field.storage, ContentFile(b"hello"))

        self.assertEqual(
            sent["Headers"]["x-amz-tagging"], "retention-tier=14_days"
        )
        self.assertEqual(shared.object_parameters, {})

    def test_an_uploaded_file_can_be_read_again(self):
        source = io.BytesIO(b"hello")
        content = ContentFile(b"")
        content.file = source

        self.save(self.storages.SubmissionStorage(), content)

        source.seek(0)
        self.assertEqual(source.read(), b"hello")

    def test_submission_links_are_signed_and_downloaded_as_files(self):
        url = urlsplit(self.storages.SubmissionStorage().url("a/b.json"))
        query = {key: value[0] for key, value in parse_qs(url.query).items()}

        self.assertEqual(url.netloc, "evalai.s3.amazonaws.com")
        self.assertEqual(url.path, "/media/a/b.json")
        self.assertEqual(query["X-Amz-Expires"], "300")
        self.assertEqual(query["X-Amz-Security-Token"], "role-session-token")
        self.assertEqual(query["response-content-disposition"], "attachment")
        self.assertEqual(query["response-cache-control"], "private, no-store")

    def test_media_uses_the_cdn(self):
        self.assertEqual(
            self.storages.MediaStorage().url("a b.png"),
            "https://cdn.example.org/media/a%20b.png",
        )
