"""Scoring workers check that they are talking to the real database."""

import re
from pathlib import Path

from challenges.constants import SUPPORTED_WORKER_PYTHON_VERSIONS
from django.test import SimpleTestCase

IMAGES = Path(__file__).resolve().parents[3] / "docker" / "prod"


class TestWorkerDatabaseCertificate(SimpleTestCase):
    def test_every_worker_image_has_the_certificates_it_names(self):
        added = set()
        for version in SUPPORTED_WORKER_PYTHON_VERSIONS:
            folder = "worker_py%s" % version.replace(".", "_")
            text = (IMAGES / folder / "Dockerfile").read_text()
            # Only the last stage becomes the image.
            image = text[text.rindex("\nFROM ") :]
            with self.subTest(version=version):
                (path,) = re.findall(
                    r"^ENV RDS_SSL_ROOT_CERT=(\S+)$", image, re.M
                )
                (add,) = re.findall(
                    r"^ADD (--checksum=sha256:[0-9a-f]{64} --chmod=0444) \\\n"
                    r"\s+(https://truststore\.pki\.rds\.amazonaws\.com/\S+) \\\n"
                    r"\s+%s$" % re.escape(path),
                    image,
                    re.M,
                )
                added.add(add)
                # ADD would give a new folder the same mode, closing it.
                self.assertEqual(path.rpartition("/")[0], "/etc")
        self.assertEqual(len(added), 1)
