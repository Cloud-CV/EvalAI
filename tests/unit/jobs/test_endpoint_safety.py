import socket
import ssl
import unittest
from unittest.mock import patch

from jobs.endpoint_safety import (
    EndpointTarget,
    host_matches_allowlist,
    is_endpoint_url_valid,
    open_pinned_https_pool,
    resolve_endpoint_target,
    validate_endpoint_url,
)


class EndpointSafetyTests(unittest.TestCase):
    public_ip = "93.184.216.34"

    def setUp(self):
        resolver = patch("jobs.endpoint_safety.socket.getaddrinfo")
        self.resolve = resolver.start()
        self.addCleanup(resolver.stop)
        self.resolve.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (self.public_ip, 443))
        ]

    def test_valid_https_endpoints_and_path_normalization(self):
        cases = (
            ("https://api.example.org/v1", "/v1/chat/completions"),
            ("https://api.example.org/v1/", "/v1/chat/completions"),
            (
                "https://api.example.org/v1/chat/completions",
                "/v1/chat/completions",
            ),
            ("https://api.example.org", "/chat/completions"),
            ("https://api.example.org/", "/chat/completions"),
            ("https://API.Example.ORG:443/v1", "/v1/chat/completions"),
        )
        for url, expected_path in cases:
            with self.subTest(url=url):
                target = resolve_endpoint_target(url)
                self.assertEqual(target.host, "api.example.org")
                self.assertEqual(target.port, 443)
                self.assertEqual(target.address, self.public_ip)
                self.assertEqual(target.path, expected_path)
                self.assertEqual(validate_endpoint_url(url), target)
                self.assertTrue(is_endpoint_url_valid(url))

    def test_rejects_invalid_urls_without_dns_lookup(self):
        invalid = (
            None,
            123,
            "",
            "not-a-url",
            "https://api.example.org/v1 ",
            "https://api.example.org\\v1",
            "http://api.example.org/v1",
            "ftp://api.example.org/v1",
            "https://api.example.org:8443/v1",
            "https://user:pass@api.example.org/v1",
            "https://api.example.org/v1?foo=bar",
            "https://api.example.org/v1#frag",
            "https://127.0.0.1/v1",
            "https://93.184.216.34/v1",
            "https://[::1]/v1",
            "https://localhost/v1",
            "https://api.example.org/v1/../admin",
            "https://api.example.org/v1/%2e%2e/admin",
            "https://api.example.org/v1//chat",
            "https://api.example.org/./v1",
        )
        for url in invalid:
            with self.subTest(url=url):
                self.assertFalse(is_endpoint_url_valid(url))
                with self.assertRaises(ValueError):
                    resolve_endpoint_target(url)
        self.resolve.assert_not_called()

    def test_rejects_non_public_and_mixed_dns_answers(self):
        bad_ips = (
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "127.0.0.1",
            "169.254.169.254",
            "192.0.2.1",
            "::1",
            "::ffff:127.0.0.1",
            "fc00::1",
            "fe80::1",
        )
        for ip in bad_ips:
            with self.subTest(ip=ip):
                self.resolve.return_value = [
                    (None, None, None, None, (ip, 443))
                ]
                self.assertFalse(
                    is_endpoint_url_valid("https://api.example.org/v1")
                )
                with self.assertRaises(ValueError):
                    resolve_endpoint_target("https://api.example.org/v1")

        # Mixed public + private answers must fail closed.
        self.resolve.return_value = [
            (None, None, None, None, (self.public_ip, 443)),
            (None, None, None, None, ("10.0.0.5", 443)),
        ]
        self.assertFalse(is_endpoint_url_valid("https://api.example.org/v1"))

        self.resolve.return_value = []
        self.assertFalse(is_endpoint_url_valid("https://api.example.org/v1"))

        self.resolve.side_effect = socket.gaierror("NXDOMAIN")
        self.assertFalse(is_endpoint_url_valid("https://api.example.org/v1"))

    def test_allowlist_matching(self):
        self.assertTrue(host_matches_allowlist("any.example.org", None))
        self.assertTrue(host_matches_allowlist("any.example.org", []))
        self.assertTrue(
            host_matches_allowlist("API.Example.ORG", ["api.example.org"])
        )
        self.assertTrue(
            host_matches_allowlist("sub.example.org", ["*.example.org"])
        )
        self.assertFalse(
            host_matches_allowlist("example.org", ["*.example.org"])
        )
        self.assertFalse(
            host_matches_allowlist("evil-example.org", ["*.example.org"])
        )
        with self.assertRaises(ValueError):
            resolve_endpoint_target(
                "https://evil-example.org/v1",
                allowed_hosts=["*.example.org"],
            )
        self.resolve.assert_not_called()

    @patch("jobs.endpoint_safety.urllib3.HTTPSConnectionPool")
    def test_open_pinned_https_pool(self, pool_cls):
        target = EndpointTarget(
            host="api.example.org",
            port=443,
            address=self.public_ip,
            path="/v1/chat/completions",
        )
        with open_pinned_https_pool(target) as pool:
            self.assertIs(pool, pool_cls.return_value)
        pool_cls.assert_called_once_with(
            self.public_ip,
            port=443,
            server_hostname="api.example.org",
            assert_hostname="api.example.org",
            cert_reqs=ssl.CERT_REQUIRED,
        )
        pool_cls.return_value.close.assert_called_once()
