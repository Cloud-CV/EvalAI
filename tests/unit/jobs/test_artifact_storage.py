from django.core.files.storage import FileSystemStorage, default_storage
from django.test import SimpleTestCase, override_settings
from jobs.models import Submission
from jobs.s3_retention import SUBMISSION_ARTIFACT_FIELDS


class TestPrivateStorage(FileSystemStorage):
    __test__ = False


class ArtifactStorageTests(SimpleTestCase):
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
