from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth.models import User
from django.test import TestCase
from local.bootstrap import secure_demo_admin


class DemoSecurity(TestCase):
    def test_replaces_default_staff_password_once_and_never_resets_a_custom_password(
        self,
    ):
        user = User.objects.create_superuser(
            username="admin", email="admin@example.com", password="password"
        )
        with TemporaryDirectory() as root:
            target = Path(root) / "login"
            secure_demo_admin(target)
            user.refresh_from_db()
            self.assertFalse(user.check_password("password"))
            self.assertTrue(user.check_password(target.read_text().strip()))
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            user.set_unusable_password()
            user.save()
            target.unlink()
            secure_demo_admin(target)
            self.assertFalse(target.exists())
            user.refresh_from_db()
            self.assertFalse(user.has_usable_password())
