from django.conf import settings
from django.core.files.storage import get_storage_class


def worker_annotation_url(phase):
    """Read multipart annotations privately while keeping regular media unchanged."""
    annotation = phase.test_annotation
    if not annotation:
        return None
    backend = getattr(settings, "SUBMISSION_FILE_STORAGE", None)
    if backend:
        return get_storage_class(backend)().url(annotation.name)
    return annotation.url
