from django.conf import settings
from django.core.files.storage import get_storage_class
from django.db import models


def worker_annotation_url(phase):
    """Read multipart annotations privately while keeping regular media unchanged."""
    annotation = phase.test_annotation
    if not annotation:
        return None
    backend = getattr(settings, "SUBMISSION_FILE_STORAGE", None)
    if backend:
        return get_storage_class(backend)().url(annotation.name)
    return annotation.url


class SubmissionFileField(models.FileField):
    """Keep submissions on private storage without changing public media."""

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
