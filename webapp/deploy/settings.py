"""The staging server's settings.

The image build installs this file as settings/staging.py, and keeps EvalAI's own
settings for that server beside it as settings/staging_site.py.
"""

from nextweb.upgrade import adapt

from .staging_site import *  # noqa: F403

# The web server calls Django by this name. nginx refuses it from outside.
ALLOWED_HOSTS = [*ALLOWED_HOSTS, "django"]  # noqa: F405
DATABASES["default"]["ENGINE"] = "django.db.backends.postgresql"  # noqa: F405
STORAGES = {
    "default": {"BACKEND": "settings.custom_storages.MediaStorage"},
    "staticfiles": {"BACKEND": "settings.custom_storages.StaticStorage"},
}
CACHES["default"].update(  # noqa: F405
    BACKEND="django.core.cache.backends.memcached.PyMemcacheCache",
    # As before, a cache that is down must not take the website down.
    OPTIONS={"ignore_exc": True, "connect_timeout": 1, "timeout": 1},
)
CACHES["throttling"] = {  # noqa: F405
    **CACHES["default"],  # noqa: F405
    "KEY_PREFIX": "throttling",
}
# The containers run as an ordinary user, who can write here.
LOGGING["handlers"]["logfile"]["filename"] = (  # noqa: F405
    "/var/lib/nextweb/django.log"
)
# Without this, an error on a page leaves nothing in the container's log.
LOGGING["handlers"]["console"].pop("filters", None)  # noqa: F405
CORS_ALLOW_ALL_ORIGINS = False
ACCOUNT_ADAPTER = "nextweb.mail.SiteAccountAdapter"
# Off: the example scorers, the local mail folder and local approval.
NEXTWEB_LOCAL_EVALUATOR = False
NEXTWEB_ORIGIN = NEXTWEB_STAFF_ORIGIN = EVALAI_API_SERVER  # noqa: F405
adapt(globals())
# A page of the new website makes about six requests. Sign-in, registration and
# email keep their own, lower limits.
REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["user"] = "180/minute"  # noqa: F405
