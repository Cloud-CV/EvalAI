import re
from pathlib import Path
from unittest import TestCase

PRODUCTION_IMAGES = Path(__file__).resolve().parents[3] / "docker" / "prod"


class ProductionImageUpdatesTest(TestCase):
    def test_final_image_installs_system_security_updates(self):
        dockerfiles = sorted(PRODUCTION_IMAGES.glob("*/Dockerfile"))
        self.assertTrue(dockerfiles)
        for dockerfile in dockerfiles:
            with self.subTest(image=dockerfile.parent.name):
                # Only the last stage ships, so an update in an earlier one
                # does not count.
                final_stage = dockerfile.read_text().split("\nFROM ")[-1]
                command = (
                    "apk upgrade"
                    if "alpine" in final_stage.splitlines()[0]
                    else "apt-get upgrade -y"
                )
                # A commented-out step must not count as an update.
                active = re.sub(r"^\s*#.*\n", "", final_stage, flags=re.M)
                steps = re.findall(r"^RUN (?:.*\\\n)*.*", active, re.M)
                self.assertTrue(
                    any(command in step for step in steps),
                    "%s is not run" % command,
                )
