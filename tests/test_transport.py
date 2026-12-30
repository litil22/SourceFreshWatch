import socket
import ssl
import unittest
from unittest.mock import Mock, patch

from sourcefreshwatch.config import Source
from sourcefreshwatch.transport import (
    FetchError,
    PinnedHTTPSConnection,
    _read_limited,
    fetch,
    public_address,
    resolve_public,
    safe_header,
)


def answer(ip):
    return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))


class FakeResponse:
    def __init__(self, status=200, chunks=(), headers=()):
        self.status = status
        self.headers = list(headers)
        self.chunks = list(chunks)
        self.closed = False

    def getheaders(self):
        return self.headers

    def getheader(self, name):
        return next((v for k, v in self.headers if k.lower() == name.lower()), None)

    def read1(self, count):
        if not self.chunks:
            return b""
        result = self.chunks.pop(0)
        if len(result) > count:
            self.chunks.insert(0, result[count:])
            result = result[:count]
        return result

    def close(self):
        self.closed = True


class DNSAndTLS(unittest.TestCase):
    def test_public_address_policy(self):
        for ip in ("8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"):
            self.assertTrue(public_address(ip), ip)
        for ip in (
            "127.0.0.1",
            "10.0.0.1",
            "192.168.0.10",
            "169.254.169.254",
            "100.64.0.1",
            "224.0.0.1",
            "240.0.0.1",
            "0.0.0.0",
            "192.0.2.1",
            "::1",
            "fc00::1",
            "fe80::1",
            "ff02::1",
            "::",
            "::ffff:8.8.8.8",
            "64:ff9b::a00:1",
            "2002:0a00:0001::1",
            "2001::1",
        ):
            self.assertFalse(public_address(ip), ip)

    def test_mixed_dns_answers_rejected(self):
        resolver = Mock(return_value=[answer("8.8.8.8"), answer("127.0.0.1")])
        with self.assertRaises(FetchError):
            resolve_public("example.org", resolver)
        resolver.assert_called_once_with(
            "example.org", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )

    def test_dns_deduplicates_public_addresses(self):
        result = resolve_public(
            "example.org", Mock(return_value=[answer("8.8.8.8"), answer("8.8.8.8")])
        )
        self.assertEqual(result, [(socket.AF_INET, ("8.8.8.8", 443))])

    def test_dns_address_family_mismatch_and_oversize(self):
        mismatch = (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("2606:4700:4700::1111", 443),
        )
        for answers in ([mismatch], [answer("8.8.8.8")] * 65):
            with self.assertRaises(FetchError):
                resolve_public("example.org", Mock(return_value=answers))

    def test_dns_empty_or_error(self):
        for resolver in (Mock(return_value=[]), Mock(side_effect=OSError("network"))):
            with self.assertRaises(FetchError):
                resolve_public("example.org", resolver)

    def test_socket_connect_uses_pinned_ip_and_tls_hostname(self):
        raw, wrapped = Mock(), Mock()
        real_context = ssl.create_default_context()
        self.assertTrue(real_context.check_hostname)
        self.assertEqual(real_context.verify_mode, ssl.CERT_REQUIRED)
        context = Mock(check_hostname=True, verify_mode=ssl.CERT_REQUIRED)
        context.wrap_socket.return_value = wrapped
        with patch("sourcefreshwatch.transport.socket.socket", return_value=raw):
            conn = PinnedHTTPSConnection(
                "example.org", [(socket.AF_INET, ("8.8.8.8", 443))], 5, context=context
            )
            conn.connect()
            raw.connect.assert_called_once_with(("8.8.8.8", 443))
            context.wrap_socket.assert_called_once_with(raw, server_hostname="example.org")
            self.assertIs(conn.sock, wrapped)
            conn.close()

    def test_header_control_chars_disallowed(self):
        self.assertEqual(safe_header('W/"abc"'), 'W/"abc"')
        for value in ("bad\r\nAuthorization: fake", "bad\t", "ą", "x" * 513, ""):
            self.assertIsNone(safe_header(value))


class ResponseTests(unittest.TestCase):
    def test_bounded_chunk_read(self):
        self.assertEqual(_read_limited(FakeResponse(chunks=[b"abc", b"de"]), 5), b"abcde")
        with self.assertRaises(FetchError):
            _read_limited(FakeResponse(chunks=[b"abcdef"]), 5)

    def test_bad_response_framing(self):
        for headers in (
            [("Content-Length", "99")],
            [("Content-Length", "5"), ("Transfer-Encoding", "chunked")],
            [("Content-Length", "NaN")],
            [("Content-Length", "5"), ("Content-Length", "5")],
            [("Content-Encoding", "gzip")],
            [("Transfer-Encoding", "gzip")],
            [("Content-Length", "4")],
        ):
            with self.subTest(headers=headers), self.assertRaises(FetchError):
                _read_limited(FakeResponse(chunks=[b"abc"], headers=headers), 5)

    def _fetch(self, response, etag=None, last_modified=None):
        source = Source("test", "https://example.org/feed?q=abc", "rss")
        conn = Mock()
        conn.getresponse.return_value = response
        with (
            patch(
                "sourcefreshwatch.transport.resolve_public",
                return_value=[(socket.AF_INET, ("8.8.8.8", 443))],
            ),
            patch("sourcefreshwatch.transport.PinnedHTTPSConnection", return_value=conn),
        ):
            result = fetch(source, etag, last_modified)
        return result, conn

    def test_conditional_headers_and_actual_path(self):
        response = FakeResponse(
            chunks=[b"abc"], headers=[("Content-Length", "3"), ("ETag", '"next"')]
        )
        result, conn = self._fetch(response, '"prev"', "Wed, 30 Dec 2026 12:00:00 GMT")
        args, kwargs = conn.request.call_args
        self.assertEqual(args, ("GET", "/feed?q=abc"))
        self.assertEqual(kwargs["headers"]["If-None-Match"], '"prev"')
        self.assertEqual(kwargs["headers"]["If-Modified-Since"], "Wed, 30 Dec 2026 12:00:00 GMT")
        self.assertEqual(result.body, b"abc")
        self.assertEqual(result.etag, '"next"')
        self.assertTrue(response.closed)

    def test_redirect_never_followed(self):
        response = FakeResponse(status=302, headers=[("Location", "http://127.0.0.1/")])
        with self.assertRaisesRegex(FetchError, "Redirects"):
            self._fetch(response)
        self.assertTrue(response.closed)

    def test_out_of_bounds_transport_rejected_before_dns(self):
        source = Source("test", "https://example.org/feed", "rss", max_bytes=-1)
        with patch("sourcefreshwatch.transport.resolve_public") as resolver:
            with self.assertRaises(FetchError):
                fetch(source)
            resolver.assert_not_called()

    def test_304_and_429_do_not_read_body(self):
        result, _ = self._fetch(FakeResponse(status=304, chunks=[b"ignore"]))
        self.assertEqual((result.status, result.body), (304, b""))
        result, _ = self._fetch(FakeResponse(status=429, headers=[("Retry-After", "600")]))
        self.assertEqual(result.retry_after, "600")
        self.assertEqual(result.body, b"")
