"""SSRF-safe validation and pinned HTTPS pooling for endpoint evaluations."""

import ipaddress
import re
import socket
import ssl
from collections import namedtuple
from contextlib import closing, contextmanager
from urllib.parse import unquote, urlsplit

import urllib3

_HTTPS_PORT = 443
_MAX_URL_LENGTH = 2048
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

EndpointTarget = namedtuple(
    "EndpointTarget", ("host", "port", "address", "path")
)


def is_public_ip(ip):
    """Return True only for globally routable unicast IP addresses."""
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    if ip.version == 6:
        return (
            not ip.is_site_local
            and not ip.ipv4_mapped
            and not ip.sixtofour
            and not ip.teredo
        )
    return True


def _is_ip_literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def host_matches_allowlist(host, allowed_hosts):
    """Return True when host satisfies the optional domain allowlist."""
    if not allowed_hosts:
        return True
    normalized_host = host.lower()
    for entry in allowed_hosts:
        pattern = entry.lower()
        if pattern.startswith("*."):
            suffix = pattern[2:]
            if normalized_host.endswith("." + suffix):
                return True
        elif normalized_host == pattern:
            return True
    return False


def _normalize_path(raw_path, path_suffix):
    if "//" in raw_path:
        raise ValueError("Invalid endpoint path")
    decoded = unquote(raw_path)
    if "\\" in decoded or "//" in decoded:
        raise ValueError("Invalid endpoint path")
    for candidate in (raw_path, decoded):
        segments = candidate.split("/")
        if any(seg in (".", "..") for seg in segments):
            raise ValueError("Invalid endpoint path")

    base = raw_path.rstrip("/")
    suffix = path_suffix if path_suffix.startswith("/") else "/" + path_suffix
    suffix = suffix.rstrip("/")
    if suffix and base.endswith(suffix):
        return base
    return base + suffix


def resolve_endpoint_target(
    url,
    *,
    allowed_hosts=None,
    path_suffix="/chat/completions",
):
    """Validate an HTTPS API endpoint URL and pin it to a public IP."""
    if (
        not isinstance(url, str)
        or not url
        or len(url) > _MAX_URL_LENGTH
        or not url.isascii()
        or not url.isprintable()
        or any(ch.isspace() for ch in url)
        or "\\" in url
    ):
        raise ValueError("Invalid endpoint URL")

    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise ValueError("Endpoint URL must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Endpoint URL must not include credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("Endpoint URL must not include query or fragment")
    if parsed.netloc.lower() not in (host, "{}:{}".format(host, _HTTPS_PORT)):
        raise ValueError("Endpoint URL must use port 443")
    if (
        not 1 <= len(host) <= 253
        or "." not in host
        or _is_ip_literal(host)
        or not all(_LABEL.fullmatch(label) for label in host.split("."))
    ):
        raise ValueError("Invalid endpoint host")
    if not host_matches_allowlist(host, allowed_hosts):
        raise ValueError("Endpoint host is not allowed by challenge config")

    path = _normalize_path(parsed.path, path_suffix)

    answers = socket.getaddrinfo(host, _HTTPS_PORT, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(answer[4][0]) for answer in answers]
    if not addresses or not all(is_public_ip(ip) for ip in addresses):
        raise ValueError("Invalid endpoint destination")

    return EndpointTarget(
        host=host,
        port=_HTTPS_PORT,
        address=str(addresses[0]),
        path=path,
    )


def validate_endpoint_url(
    url,
    *,
    allowed_hosts=None,
    path_suffix="/chat/completions",
):
    """Validate an endpoint URL and return its pinned EndpointTarget."""
    return resolve_endpoint_target(
        url,
        allowed_hosts=allowed_hosts,
        path_suffix=path_suffix,
    )


def is_endpoint_url_valid(
    url,
    *,
    allowed_hosts=None,
    path_suffix="/chat/completions",
):
    """Return True if url passes validation and resolves to public IPs."""
    try:
        resolve_endpoint_target(
            url,
            allowed_hosts=allowed_hosts,
            path_suffix=path_suffix,
        )
    except (ValueError, OSError):
        return False
    return True


@contextmanager
def open_pinned_https_pool(target):
    """Open an HTTPSConnectionPool pinned to target.address with TLS checks.

    Because the pool connects directly to target.address, callers must pass
    headers={"Host": target.host, ...} and retries=False, redirect=False on
    pool.urlopen(...) (matching apps/jobs/downloads.py).
    """
    pool = urllib3.HTTPSConnectionPool(
        target.address,
        port=target.port,
        server_hostname=target.host,
        assert_hostname=target.host,
        cert_reqs=ssl.CERT_REQUIRED,
    )
    with closing(pool):
        yield pool
