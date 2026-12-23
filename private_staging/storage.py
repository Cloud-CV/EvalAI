"""No credential providers or storage clients in private staging."""

from django.core.exceptions import PermissionDenied
from django.core.files.storage import Storage


class MediaStorage(Storage):
    """Fail before any file access, including checks and signed URL creation."""

    def _blocked(self, *args, **kwargs):
        raise PermissionDenied("File access is paused in private staging.")

    open = save = delete = exists = listdir = size = url = path = _blocked
    _open = _save = _blocked


class SubmissionStorage(MediaStorage):
    """Keep submissions separate so future media access cannot enable them."""
