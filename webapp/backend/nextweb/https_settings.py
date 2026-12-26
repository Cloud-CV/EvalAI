"""HTTPS rehearsal only. Uses the same isolated database, outbox and evaluator."""

from .local_settings import *  # noqa: F403

NEXTWEB_ORIGIN = EVALAI_API_SERVER = "https://web.evalai.test"
NEXTWEB_STAFF_ORIGIN = "https://staff.evalai.test"
ALLOWED_HOSTS = ["django", "staff.evalai.test", "web.evalai.test", "localhost"]
# Only the two internal proxies can connect. Both replace this header and
# the Docker profile publishes no port for Django, nginx or the web process.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_REFERRER_POLICY = "same-origin"
