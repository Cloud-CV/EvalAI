from django.conf import settings
from django.core.files.storage import get_storage_class
from django.db import models


class PrivateFileField(models.FileField):
    """Keep files on private storage, with short-lived links to read them."""

    def __init__(self, *args, **kwargs):
        backend = getattr(settings, "SUBMISSION_FILE_STORAGE", None)
        if backend:
            kwargs["storage"] = get_storage_class(backend)()
        super().__init__(*args, **kwargs)

    def deconstruct(self):
        # The backend is selected by the environment, including when migrating.
        name, path, args, kwargs = super().deconstruct()
        kwargs.pop("storage", None)
        return name, path, args, kwargs
