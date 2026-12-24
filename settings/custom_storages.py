import io

from storages.backends.s3boto3 import S3Boto3Storage

from .prod import MEDIAFILES_LOCATION, STATICFILES_LOCATION

# In order to make sure that both static and media files are stored in
# different directories


class _KeepOpen:
    """Pass a file to boto3 without letting it close the file."""

    def __init__(self, content):
        self._content = content

    def __getattr__(self, name):
        return getattr(self._content, name)

    def close(self):
        pass


class S3Storage(S3Boto3Storage):
    def _save_content(self, obj, content, parameters):
        # boto3 uploads only bytes, but Django also stores text.
        if isinstance(content, io.TextIOBase):
            content.seek(0)
            content = io.BytesIO(content.read().encode("utf-8"))
        # boto3 closes a file once it has uploaded it. The caller still owns
        # the file, and may read it again or save it a second time.
        super()._save_content(obj, _KeepOpen(content), parameters)


class StaticStorage(S3Storage):
    location = STATICFILES_LOCATION


class MediaStorage(S3Storage):
    location = MEDIAFILES_LOCATION


class SubmissionStorage(MediaStorage):
    # Omitting the ACL also works on buckets with object ownership enforced.
    default_acl = None
    bucket_acl = None
    custom_domain = None
    querystring_auth = True
    querystring_expire = 300

    def url(self, name):
        return super().url(
            name,
            parameters={
                "ResponseContentDisposition": "attachment",
                "ResponseContentType": "application/octet-stream",
                "ResponseCacheControl": "private, no-store",
            },
        )
