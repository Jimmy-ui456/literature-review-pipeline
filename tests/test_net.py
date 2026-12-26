from __future__ import annotations

import io
import socket
import ssl
import urllib.error
import unittest
from unittest.mock import Mock, patch

from litsearch.net import HttpClient, NetworkError, ResponseTooLarge, _public_connection, validate_public_http_url


class FakeResponse:
    def __init__(
        self,
        body: bytes,
        *,
        url: str = "https://example.org/data",
        content_type: str = "application/json",
        content_length: int | None = None,
    ) -> None:
        self._stream = io.BytesIO(body)
        self._url = url
        self.status = 200
        self.headers = {"Content-Type": content_type}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class SequencedOpener:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    def open(self, request: object, timeout: int) -> FakeResponse:
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome  # type: ignore[return-value]


class UrlSafetyTests(unittest.TestCase):
    def test_accepts_public_https(self) -> None:
        self.assertEqual(validate_public_http_url("https://example.org/a"), "https://example.org/a")

    def test_blocks_file_and_local_urls(self) -> None:
        for url in (
            "file:///etc/passwd",
            "http://localhost/a",
            "http://127.0.0.1/a",
            "http://169.254.169.254/latest/meta-data",
        ):
            with self.subTest(url=url), self.assertRaises(NetworkError):
                validate_public_http_url(url)


class HttpClientTests(unittest.TestCase):
    def test_exact_request_mode_does_not_follow_redirects_even_to_public_hosts(self):
        from urllib.request import HTTPRedirectHandler, Request
        client = HttpClient(email="", retries=0, allow_redirects=False)
        handler, = [h for h in client.opener.handlers if isinstance(h, HTTPRedirectHandler)]
        req = Request("https://api.crossref.org/works?query=example")
        for target in ("https://example.org/", "https://api.crossref.org/other"):
            self.assertIsNone(handler.redirect_request(req, None, 302, "Moved", {}, target))
        with self.assertRaises(ValueError):
            HttpClient(email="", allow_redirects=False, opener=object())

    def test_multiple_addresses_share_connect_timeout_and_restore_read_timeout(self):
        entries = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
                   for ip in ("1.1.1.1", "1.1.1.1", "8.8.8.8", "9.9.9.9")]
        elapsed = [0.0]
        attempts = []
        opened = []

        def make_socket(*args):
            conn = Mock()
            def connect(address):
                budget = conn.settimeout.call_args.args[0]
                attempts.append((address, budget))
                if address[0] != "9.9.9.9":
                    elapsed[0] += budget
                    raise TimeoutError()
            conn.connect.side_effect = connect
            opened.append(conn)
            return conn

        with patch("litsearch.net.socket.getaddrinfo", return_value=entries) as dns, \
                patch("litsearch.net.socket.socket", side_effect=make_socket), \
                patch("litsearch.net.time.monotonic", side_effect=lambda: elapsed[0]):
            conn = _public_connection(("example.org", 443), timeout=12)
        dns.assert_called_once()
        self.assertEqual([a[0] for a in attempts], [entries[i][-1] for i in (0, 2, 3)])
        self.assertLessEqual(sum(t for _, t in attempts), 12.001)
        self.assertTrue(all(t > 0 for _, t in attempts))
        for old in opened[:-1]:
            old.close.assert_called_once()
        conn.close.assert_not_called()
        self.assertEqual(conn.settimeout.call_args.args, (12,))

    def test_timeout_exhaustion_does_not_start_another_attempt(self):
        entries = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ("1.1.1.1", "8.8.8.8")]
        now = [0.0]
        def stall(_address):
            now[0] += 15
            raise TimeoutError()
        with patch("litsearch.net.socket.getaddrinfo", return_value=entries), \
                patch("litsearch.net.socket.socket") as factory, \
                patch("litsearch.net.time.monotonic", side_effect=lambda: now[0]):
            factory.return_value.connect.side_effect = stall
            with self.assertRaises(TimeoutError):
                _public_connection(("example.org", 443), timeout=10)
            factory.assert_called_once()
            factory.return_value.close.assert_called_once()

    def test_complete_json_syntax_cannot_override_partial_transport(self):
        for headers, status in (({"Content-Length": "12"}, 200), ({"Content-Length": "1"}, 200),
                                ({"Content-Length": "-1"}, 200), ({"Content-Length": "abc"}, 200),
                                ({"Content-Range": "bytes 0-1/9"}, 200), ({}, 206), ({}, 202)):
            with self.subTest(headers=headers, status=status):
                response = FakeResponse(b"{}")
                response.headers.update(headers)
                response.status = status
                client = HttpClient(email="", retries=0, opener=SequencedOpener([response]))
                with self.assertRaises(NetworkError):
                    client.get_json("https://example.org/metadata")
        valid = FakeResponse(b"{}", content_length=2)
        self.assertEqual(HttpClient(email="", opener=SequencedOpener([valid])).get_json("https://example.org/"), {})

    def test_transport_failure_class_does_not_expose_private_details(self):
        for reason, category in ((socket.gaierror("secret"), "dns"), (TimeoutError("secret"), "timeout"),
                                 (ssl.SSLError("secret"), "tls"), (ConnectionResetError("secret"), "connection")):
            with self.subTest(category=category):
                client = HttpClient(email="", retries=0, opener=SequencedOpener([urllib.error.URLError(reason)]))
                with self.assertRaises(NetworkError) as caught:
                    client.get_json("https://example.org/search?q=private")
                self.assertEqual(caught.exception.category, category)
                self.assertNotIn("secret", str(caught.exception))
                self.assertNotIn("private", str(caught.exception))

    def test_retries_429_then_succeeds(self) -> None:
        error = urllib.error.HTTPError(
            "https://example.org/data",
            429,
            "limited",
            {"Retry-After": "0"},
            None,
        )
        opener = SequencedOpener([error, FakeResponse(b'{"ok": true}')])
        sleeps: list[float] = []
        client = HttpClient(
            email="person@example.org",
            retries=1,
            sleeper=sleeps.append,
            opener=opener,
        )
        self.assertEqual(client.get_json("https://example.org/data"), {"ok": True})
        self.assertEqual(opener.calls, 2)
        self.assertEqual(sleeps, [0.0])

    def test_rejects_large_response_before_read(self) -> None:
        opener = SequencedOpener([FakeResponse(b"x", content_length=1_000)])
        client = HttpClient(email="person@example.org", opener=opener)
        with self.assertRaises(ResponseTooLarge):
            client.request("https://example.org/data", max_bytes=10)


if __name__ == "__main__":
    unittest.main()
