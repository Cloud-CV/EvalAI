from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.storage import FileSystemStorage, default_storage
from django.core.signing import BadSignature
from django.test import SimpleTestCase, override_settings
from jobs.annotations import worker_annotation_url, worker_file_url
from jobs.artifacts import multipart_signer
from jobs.models import Submission
from jobs.s3_retention import SUBMISSION_ARTIFACT_FIELDS


class TestPrivateStorage(FileSystemStorage):
    __test__ = False


class ArtifactStorageTests(SimpleTestCase):
    def test_private_upload_confirmation_is_bound_to_the_submission_and_file(
        self,
    ):
        first = Submission(pk=10, input_file="one.txt")
        signed_id = multipart_signer(first).sign("upload")
        self.assertEqual(multipart_signer(first).unsign(signed_id), "upload")
        for other in (
            Submission(pk=11, input_file="one.txt"),
            Submission(pk=10, input_file="two.txt"),
        ):
            with self.assertRaises(BadSignature):
                multipart_signer(other).unsign(signed_id)

    @override_settings(
        SUBMISSION_FILE_STORAGE=__name__ + ".TestPrivateStorage"
    )
    def test_worker_annotation_uses_configured_private_storage(self):
        phase = SimpleNamespace(
            test_annotation=SimpleNamespace(name="phase/labels.txt")
        )
        with patch.object(
            TestPrivateStorage, "url", return_value="download"
        ) as url:
            self.assertEqual(worker_annotation_url(phase), "download")
            url.assert_called_once_with("phase/labels.txt")
            phase.test_annotation = None
            self.assertIsNone(worker_annotation_url(phase))

    def test_worker_reads_evaluation_scripts_from_private_storage(self):
        script = SimpleNamespace(name="scripts/a.zip", url="public")
        self.assertEqual(worker_file_url(script), "public")
        with override_settings(
            SUBMISSION_FILE_STORAGE=__name__ + ".TestPrivateStorage"
        ), patch.object(TestPrivateStorage, "url", return_value="signed"):
            self.assertEqual(worker_file_url(script), "signed")

    @override_settings(
        SUBMISSION_FILE_STORAGE=__name__ + ".TestPrivateStorage"
    )
    def test_each_submission_file_uses_the_configured_storage(self):
        for name in SUBMISSION_ARTIFACT_FIELDS:
            with self.subTest(name=name):
                # Reconstruct fields just as Django does when loading a migration.
                field = Submission._meta.get_field(name).clone()
                self.assertIsInstance(field.storage, TestPrivateStorage)
                self.assertNotIn("storage", field.deconstruct()[3])
        self.assertNotIsInstance(default_storage, TestPrivateStorage)
