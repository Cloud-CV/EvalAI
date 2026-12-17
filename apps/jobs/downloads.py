"""The API preflight and task share one policy for submission URLs."""

import ipaddress
import os
import re
import socket
import ssl
import time
from contextlib import closing, contextmanager
from urllib.parse import unquote, urlsplit

import urllib3
from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.uploadedfile import TemporaryUploadedFile
from django.utils.text import get_valid_filename

_PORTS = {"http": 80, "https": 443}
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_CHUNK_SIZE = 64 * 1024
DOWNLOAD_TIMEOUT = 15 * 60


def _destination(url):
    if (
        not isinstance(url, str)
        or len(url) > 8192
        or not url.isascii()
        or not url.isprintable()
        or " " in url
        or "\\" in url
    ):
        raise ValueError("Invalid submission URL")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    port = _PORTS.get(parsed.scheme)
    if (
        not port
        or parsed.netloc.lower() not in (host, f"{host}:{port}")
        or not 1 <= len(host) <= 253
        or "." not in host
        or not all(_LABEL.fullmatch(label) for label in host.split("."))
        or parsed.fragment
        or not parsed.path.startswith("/")
        or parsed.path.startswith("//")
    ):
        raise ValueError("Invalid submission origin")
    try:
        filename = get_valid_filename(os.path.basename(unquote(parsed.path)))
    except SuspiciousFileOperation:
        # Newer Django patch releases raise for unusable names.
        raise ValueError("Missing filename") from None
    if filename in ("", ".", ".."):
        raise ValueError("Missing filename")

    # Check every answer and use an approved numeric address directly. The
    # queued task makes its own decision even after a successful preflight.
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(answer[4][0]) for answer in answers]
    if not addresses or not all(_public_address(ip) for ip in addresses):
        raise ValueError("Invalid submission destination")
    target = parsed.path + ("?" + parsed.query if parsed.query else "")
    return host, port, str(addresses[0]), target, filename


def _public_address(ip):
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    if ip.version == 6:
        return (
            not ip.is_site_local
            and not ip.ipv4_mapped
            and not ip.sixtofour
            and not ip.teredo
        )
    return True


@contextmanager
def _request(url, method):
    host, port, address, target, filename = _destination(url)
    if port == 443:
        pool = urllib3.HTTPSConnectionPool(
            address,
            port=port,
            server_hostname=host,
            assert_hostname=host,
            cert_reqs=ssl.CERT_REQUIRED,
        )
    else:
        pool = urllib3.HTTPConnectionPool(address, port=port)
    with closing(pool):
        response = pool.urlopen(
            method,
            target,
            headers={"Host": host, "Accept-Encoding": "identity"},
            timeout=urllib3.Timeout(connect=5, read=15),
            retries=False,
            redirect=False,
            preload_content=False,
            decode_content=False,
        )
        with closing(response):
            if response.status != 200:
                raise ValueError("Expected a direct download")
            if (
                response.headers.get("Content-Encoding", "identity")
                .strip()
                .lower()
                != "identity"
            ):
                raise ValueError("Expected an unencoded response")
            size = response.headers.get("Content-Length")
            if size is not None:
                size = int(size)
                if not 0 <= size <= settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
                    raise ValueError("Invalid submission size")
            yield response, filename, size


def is_url_valid(url):
    try:
        with _request(url, "HEAD"):
            return True
    except (ValueError, OSError, urllib3.exceptions.HTTPError):
        return False


@contextmanager
def get_file_from_url(url):
    """Stream into an automatically removed file, including on save errors."""
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    with _request(url, "GET") as (response, filename, expected):
        with TemporaryUploadedFile(
            filename, "application/octet-stream", 0, None
        ) as upload:
            for chunk in response.stream(_CHUNK_SIZE, decode_content=False):
                if time.monotonic() > deadline:
                    raise TimeoutError("Submission download timed out")
                upload.size += len(chunk)
                if upload.size > settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
                    raise ValueError("Submission too large")
                upload.write(chunk)
            if expected is not None and upload.size != expected:
                raise ValueError("Incomplete submission")
            upload.seek(0)
            yield upload
