from storages.backends.s3boto import S3BotoStorage

from .prod import MEDIAFILES_LOCATION, STATICFILES_LOCATION

# In order to make sure that both static and media files are stored in
# different directories


class StaticStorage(S3BotoStorage):
    location = STATICFILES_LOCATION


class MediaStorage(S3BotoStorage):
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
            response_headers={
                "response-content-disposition": "attachment",
                "response-content-type": "application/octet-stream",
                "response-cache-control": "private, no-store",
            },
        )
