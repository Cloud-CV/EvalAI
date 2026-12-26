"""Adapt the checkout copied into the Python 3.12 image. Never edit the host checkout."""

import re
from pathlib import Path

ROOT = Path("/code")
if not (ROOT / ".image-build").is_file():
    raise SystemExit("Run this during the isolated image build.")
if Path.cwd() != ROOT or (ROOT / ".git").exists():
    raise SystemExit("Expected a disposable image directory.")


def update(name, source, replacement, count=1):
    path = ROOT / name
    text = path.read_text()
    if text.count(source) != count:
        raise SystemExit(
            f"{name} changed. Review the Django 5.2 adaptation for {source!r}."
        )
    path.write_text(text.replace(source, replacement))


for app in (
    "accounts",
    "challenges",
    "hosts",
    "jobs",
    "participants",
    "web",
):
    update(
        f"apps/{app}/urls.py",
        "from django.conf.urls import url",
        "from django.urls import re_path as url",
    )
update(
    "evalai/urls.py",
    "from django.conf.urls import include, url",
    "from django.urls import include, re_path as url",
)

for app in ("challenges", "jobs"):
    update(
        f"apps/{app}/models.py",
        "from django.contrib.postgres.fields import ArrayField, JSONField",
        "from django.contrib.postgres.fields import ArrayField\nfrom django.db.models import JSONField",
    )
# Django 5 keeps the old PostgreSQL JSONField only as a stub for migrations.
# Both names use the same jsonb column. Name the supported field throughout, so
# EvalAI's migrations describe its models and no extra migrations are needed.
# The same goes for the empty filename set on evaluation_script below.
for path in sorted((ROOT / "apps").glob("*/migrations/*.py")):
    source = path.read_text()
    for old in ("fields.jsonb.JSONField", "fields.JSONField"):
        source = source.replace(
            "django.contrib.postgres." + old, "django.db.models.JSONField"
        )
    path.write_text(re.sub(r"(FileField\(\s*default=)False", r'\1""', source))

# dj-rest-auth maintains the REST endpoints originally provided by django-rest-auth.
update("evalai/urls.py", 'include("rest_auth.', 'include("dj_rest_auth.', 2)
update("apps/accounts/views.py", "from rest_auth.", "from dj_rest_auth.", 2)
update("apps/accounts/serializers.py", "from rest_auth.", "from dj_rest_auth.")
update(
    "apps/accounts/views.py",
    "from allauth.account.utils import send_email_confirmation",
    "from nextweb.mail import send_email_confirmation",
)
update(
    "apps/challenges/utils.py",
    '@mock_if_non_prod_aws("mock_ecr")\n@mock_if_non_prod_aws("mock_sts")',
    '@mock_if_non_prod_aws("mock_aws")',
)
update(
    "apps/accounts/admin.py",
    "from rest_framework.authtoken.models import Token",
    "from rest_framework.authtoken.models import TokenProxy as Token",
)
# Django's FileField now checks the name during save. An absent archive is an empty filename.
path = ROOT / "apps/challenges/models.py"
source, count = re.subn(
    r"(evaluation_script = (?:models\.|Private)FileField\(\s*default=)False",
    r'\1""',
    path.read_text(),
)
if count != 1:
    raise SystemExit("Review the default of evaluation_script.")
path.write_text(source)
# The SHA-256 reset token is longer than the old SHA-1 token.
update("evalai/urls.py", "[0-9A-Za-z]{1,20}", "[0-9A-Za-z]{1,64}")
# Password recovery validates *existing* addresses, including those that can
# no longer sign up. Keep the application's verified/active/bounce checks.
update(
    "apps/accounts/serializers.py",
    "from dj_rest_auth.serializers import (",
    "from django.contrib.auth.forms import PasswordResetForm\nfrom dj_rest_auth.serializers import (",
)
update(
    "apps/accounts/serializers.py",
    "    def _can_send_password_reset_email(self):",
    "    password_reset_form_class = PasswordResetForm\n\n    def _can_send_password_reset_email(self):",
)
# Modern ORM cascade collection uses deferred fields. Reading descriptors
# during construction would recursively re-fetch the same row.
update(
    "apps/challenges/models.py",
    "from django.db.models.signals import pre_save",
    "from django.db.models.signals import pre_save\nfrom nextweb.tracking import remember_loaded_fields, load_originals_for_save",
)
update(
    "apps/challenges/models.py",
    """        self._original_evaluation_script = self.evaluation_script
        self._original_approved_by_admin = self.approved_by_admin
        self._original_sqs_retention_period = self.sqs_retention_period
        self._original_end_date = self.end_date
        for field in (
            settings.EKS_NODEGROUP_IMMUTABLE_FIELDS
            + settings.EKS_NODEGROUP_SCALING_FIELDS
        ):
            setattr(self, "_original_{}".format(field), getattr(self, field))""",
    """        remember_loaded_fields(self, (
            "evaluation_script", "approved_by_admin", "sqs_retention_period", "end_date",
            *settings.EKS_NODEGROUP_IMMUTABLE_FIELDS,
            *settings.EKS_NODEGROUP_SCALING_FIELDS,
        ))""",
)
update(
    "apps/challenges/models.py",
    "        self._original_test_annotation = self.test_annotation",
    '        remember_loaded_fields(self, ("test_annotation",))',
)
update(
    "apps/challenges/models.py",
    'if getattr(settings, "ENABLE_WORKER_RESTART_SIGNALS", True):\n',
    """pre_save.connect(load_originals_for_save, sender=Challenge)
pre_save.connect(load_originals_for_save, sender=ChallengePhase)
if getattr(settings, "ENABLE_WORKER_RESTART_SIGNALS", True):
""",
)
# These two callbacks use anonymous closures with no stable dispatch_uid.
# Keep them in the compatibility suite. In local mode a fixed evaluator runs
# independently of script and annotation uploads, with no deployment calls.
update(
    "apps/challenges/models.py",
    "def post_save_connect(field_name, sender):\n",
    'def post_save_connect(field_name, sender):\n    if getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False):\n        return\n',
)
# Resolve the application through its registered module. Loading the same
# authenticator under the apps.accounts and accounts namespaces makes DRF
# generate two different components for the same token.
update(
    "apps/challenges/views.py",
    "from apps.accounts.authentication import",
    "from accounts.authentication import",
)
for app in ("analytics", "hosts", "jobs", "participants"):
    update(
        f"apps/{app}/views.py",
        "from apps.accounts.authentication import ExpiringTokenAuthentication",
        "from accounts.authentication import ExpiringTokenAuthentication",
    )
update(
    "settings/common.py",
    '"apps.accounts.authentication.ExpiringTokenAuthentication"',
    '"accounts.authentication.ExpiringTokenAuthentication"',
)
for field in ("is_profile_complete", "is_profile_fields_locked"):
    update(
        "apps/accounts/serializers.py",
        f"def get_{field}(self, obj):",
        f"def get_{field}(self, obj) -> bool:",
    )
# Django 5.1 removed get_storage_class. Every caller passes an import path.
callers = [
    path
    for path in Path("apps").glob("*/*.py")
    if "import get_storage_class" in path.read_text()
]
if not callers:
    raise SystemExit("Remove the get_storage_class change.")
for path in callers:
    update(
        str(path),
        "from django.core.files.storage import get_storage_class",
        "from django.utils.module_loading import import_string as get_storage_class",
    )
# Newer allauth expects the matching account or None, and also asks when no
# account matches. It then evens out the response time itself.
update(
    "apps/accounts/backends.py",
    """        if not _check_login_password(user, password):
            return False
        if self.user_can_authenticate(user):
            return True
        # Preserve allauth's inactive account flow.
        self._stash_user(user)
        return False""",
    """        if user is None:
            return None
        self._did_check_password = True
        if not _check_login_password(user, password):
            return None
        if self.user_can_authenticate(user):
            return user
        # Preserve allauth's inactive account flow.
        self._stash_user(user)
        return None""",
)
# Psycopg 3 renamed the PostgreSQL error code.
update(
    "apps/challenges/management/commands/worker_rollout.py",
    'getattr(error.__cause__, "pgcode", None)',
    'getattr(error.__cause__, "sqlstate", None)',
)
# django-storages stopped making uploads public by default. EvalAI serves
# challenge images straight from the bucket. SubmissionStorage stays private.
update(
    "settings/custom_storages.py",
    "class S3Storage(S3Boto3Storage):\n",
    'class S3Storage(S3Boto3Storage):\n    default_acl = "public-read"\n\n',
)
