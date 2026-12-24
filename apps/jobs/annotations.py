from django.conf import settings
from django.core.files.storage import get_storage_class


def worker_file_url(file):
    """A short-lived link where files are private, or the file's usual one."""
    backend = getattr(settings, "SUBMISSION_FILE_STORAGE", None)
    if backend:
        return get_storage_class(backend)().url(file.name)
    return file.url


def worker_annotation_url(phase):
    """Read multipart annotations privately while keeping regular media unchanged."""
    annotation = phase.test_annotation
    return worker_file_url(annotation) if annotation else None
