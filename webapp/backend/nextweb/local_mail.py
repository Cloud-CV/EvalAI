"""Only imported by local_settings. Never route a local email out of the sandbox."""

from .mail import SiteAccountAdapter


class LocalAccountAdapter(SiteAccountAdapter):
    def _domain_has_mx_records(self, domain):
        if domain in {"example.com", "example.test", "example.org"}:
            return True
        return super()._domain_has_mx_records(domain)
