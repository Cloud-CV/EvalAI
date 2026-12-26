from unittest.mock import patch

from base.fields import PrivateFileField
from challenges.models import (
    Challenge,
    ChallengeConfiguration,
    ChallengeEvaluationCluster,
    ChallengePhase,
    ChallengeTemplate,
)
from challenges.serializers import (
    ChallengeConfigSerializer,
    ChallengePhaseCreateSerializer,
    ZipChallengeSerializer,
)
from django.apps import apps
from django.core.files.storage import FileSystemStorage, default_storage
from django.db import models
from django.test import SimpleTestCase, override_settings

CHALLENGE_FILES = (
    (Challenge, "evaluation_script"),
    (ChallengePhase, "test_annotation"),
    (ChallengeTemplate, "template_file"),
    (ChallengeConfiguration, "zip_configuration"),
    (ChallengeConfiguration, "stdout_file"),
    (ChallengeConfiguration, "stderr_file"),
    (ChallengeEvaluationCluster, "cluster_yaml"),
    (ChallengeEvaluationCluster, "kube_config"),
)

# The bucket policy in deploy/website/README.md lets anyone read these.
PUBLIC_FOLDERS = {
    "logos",
    "headshots",
    "bg-images",
    "templates/preview-images/",
}


class TestPrivateStorage(FileSystemStorage):
    __test__ = False

    def url(self, name):
        return "https://files.invalid/%s?signed" % name


class PrivateFileTests(SimpleTestCase):
    @override_settings(
        SUBMISSION_FILE_STORAGE=__name__ + ".TestPrivateStorage"
    )
    def test_challenge_files_use_the_private_storage(self):
        for model, name in CHALLENGE_FILES:
            with self.subTest(model=model.__name__, name=name):
                # Reconstruct fields just as Django does for a migration.
                field = model._meta.get_field(name).clone()
                self.assertIsInstance(field.storage, TestPrivateStorage)
                self.assertNotIn("storage", field.deconstruct()[3])
        self.assertNotIsInstance(default_storage, TestPrivateStorage)

    def test_only_the_documented_folders_are_public(self):
        folders = {
            getattr(field.upload_to, "path", field.upload_to)
            for model in apps.get_models()
            for field in model._meta.get_fields()
            if isinstance(field, models.FileField)
            and not isinstance(field, PrivateFileField)
        }
        self.assertEqual(folders, PUBLIC_FOLDERS)

    def test_hosts_and_their_workers_get_signed_links(self):
        for serializer, model, name in (
            (ZipChallengeSerializer, Challenge, "evaluation_script"),
            (
                ChallengePhaseCreateSerializer,
                ChallengePhase,
                "test_annotation",
            ),
            (
                ChallengeConfigSerializer,
                ChallengeConfiguration,
                "zip_configuration",
            ),
        ):
            field = model._meta.get_field(name)
            with self.subTest(name), patch.object(
                field, "storage", TestPrivateStorage()
            ):
                shown = serializer().fields[name]
                file = getattr(model(**{name: "a.zip"}), name)
                self.assertEqual(
                    shown.to_representation(file),
                    "https://files.invalid/a.zip?signed",
                )
