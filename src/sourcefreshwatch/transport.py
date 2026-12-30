"""Public-only, direct HTTPS transport with pinned DNS answers and bounded reads."""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from .config import Source, validate_url

_TRANSITION_NETS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "2002::/16",
        "2001::/32",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
    )
)


class FetchError(RuntimeError):
    """Network, security, or response validation failure."""


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = b""
    etag: str | None = None
    last_modified: str | None = None
    retry_after: str | None = None


def public_address(value: str) -> bool:
    """Allow only globally routable unicast addresses, excluding transition encodings."""
    if "%" in value:
        return False
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if (
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_private
    ):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None or ip.is_site_local:
            return False
        if any(ip in net for net in _TRANSITION_NETS):
            return False
    return True


def resolve_public(host: str, resolver=socket.getaddrinfo):
    """Resolve once, fail closed if any answer is non-public, and pin socket addresses."""
    try:
        answers = resolver(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise FetchError("DNS resolution failed") from exc
    if len(answers) > 64:
        raise FetchError("DNS returned too many answers")
    pinned = []
    for family, _socktype, _proto, _canonical, sockaddr in answers:
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise FetchError("DNS returned an unsupported address family")
        if not sockaddr or len(sockaddr) < 2 or sockaddr[1] != 443:
            raise FetchError("DNS returned an invalid socket address")
        if family == socket.AF_INET and len(sockaddr) != 2:
            raise FetchError("DNS returned an invalid IPv4 socket address")
        if family == socket.AF_INET6 and (len(sockaddr) != 4 or sockaddr[3] != 0):
            raise FetchError("Scoped IPv6 addresses are not allowed")
        if not public_address(sockaddr[0]):
            raise FetchError("DNS returned a non-public address")
        expected_version = 4 if family == socket.AF_INET else 6
        if ipaddress.ip_address(sockaddr[0]).version != expected_version:
            raise FetchError("DNS returned an address-family mismatch")
        entry = (family, sockaddr)
        if entry not in pinned:
            pinned.append(entry)
    if not pinned:
        raise FetchError("DNS returned no public addresses")
    return pinned


def safe_header(value: str | None) -> str | None:
    if value is None or not isinstance(value, str) or not 1 <= len(value) <= 512:
        return None
    return value if re.fullmatch(r"[ -~]+", value) else None


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect directly to validated IPs; TLS verification and SNI use the original host."""

    def __init__(self, host, pinned, timeout, *, context=None):
        # Do not honor HTTP_PROXY, HTTPS_PROXY, or caller-supplied credentials.
        super().__init__(
            host, port=443, timeout=timeout, context=context or ssl.create_default_context()
        )
        self._pinned = pinned
        self._deadline = time.monotonic() + timeout

    def connect(self):
        last_error = None
        for family, address in self._pinned:
            raw = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
            try:
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Connection deadline exceeded")
                raw.settimeout(remaining)
                raw.connect(address)
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("TLS deadline exceeded")
                raw.settimeout(remaining)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError as exc:
                raw.close()
                last_error = exc
        raise FetchError("HTTPS connection failed") from last_error


def _single_header(response, name):
    values = [value for key, value in response.getheaders() if key.lower() == name.lower()]
    if len(values) > 1:
        raise FetchError(f"Multiple {name} headers are not supported")
    return values[0] if values else None


def _read_limited(response, max_bytes: int) -> bytes:
    encoding = _single_header(response, "Content-Encoding")
    if encoding is not None and encoding.strip().lower() != "identity":
        raise FetchError("Compressed responses are not supported")
    declared = _single_header(response, "Content-Length")
    expected = None
    if declared is not None:
        if not re.fullmatch(r"[0-9]{1,12}", declared.strip()):
            raise FetchError("Invalid Content-Length header")
        expected = int(declared.strip())
        if expected > max_bytes:
            raise FetchError("Response exceeds byte limit")
    transfer = _single_header(response, "Transfer-Encoding")
    if transfer is not None and transfer.strip().lower() != "chunked":
        raise FetchError("Unsupported Transfer-Encoding")
    if declared is not None and transfer is not None:
        raise FetchError("Ambiguous response framing")
    chunks = bytearray()
    while True:
        block = response.read1(min(65536, max_bytes + 1 - len(chunks)))
        if not block:
            break
        chunks.extend(block)
        if len(chunks) > max_bytes:
            raise FetchError("Response exceeds byte limit")
    if expected is not None and len(chunks) != expected:
        raise FetchError("Response body length does not match Content-Length")
    return bytes(chunks)


def fetch(source: Source, etag: str | None = None, last_modified: str | None = None) -> Response:
    """One GET against precisely the configured public endpoint; never follow redirects.

    The network deadline covers TCP/TLS and subsequent headers/body. OS DNS resolution
    may take longer than this deadline because getaddrinfo has no portable timeout;
    an over-deadline resolution is rejected before opening any socket.
    """
    if (
        source.kind not in ("rss", "atom", "json")
        or type(source.timeout_seconds) is not int
        or not 1 <= source.timeout_seconds <= 120
        or type(source.max_bytes) is not int
        or not 1024 <= source.max_bytes <= 4 * 1024 * 1024
    ):
        raise FetchError("Invalid transport configuration bounds")
    parts = urlsplit(validate_url(source.url))
    started = time.monotonic()
    pinned = resolve_public(parts.hostname)
    remaining = source.timeout_seconds - (time.monotonic() - started)
    if remaining <= 0:
        raise FetchError("DNS resolution exceeded the request deadline")
    conn = PinnedHTTPSConnection(parts.hostname, pinned, remaining)
    timer = None
    response = None
    try:
        conn.connect()
        remaining = source.timeout_seconds - (time.monotonic() - started)
        if remaining <= 0:
            raise FetchError("Connection exceeded the request deadline")
        conn.sock.settimeout(remaining)

        # A finite timer shuts down the actual connected socket if a server trickles
        # headers/body. It exists only for this synchronous call and is always joined.
        connected = conn.sock

        def abort():
            try:
                connected.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(remaining, abort)
        timer.daemon = True
        timer.start()
        path = parts.path + ("?" + parts.query if parts.query else "")
        headers = {
            "Accept": {
                "rss": "application/rss+xml, application/xml;q=0.9",
                "atom": "application/atom+xml, application/xml;q=0.9",
                "json": "application/json",
            }[source.kind],
            "Accept-Encoding": "identity",
            "User-Agent": "SourceFreshWatch/0.1 (+local public feed freshness check)",
            "Connection": "close",
        }
        if (clean := safe_header(etag)) is not None:
            headers["If-None-Match"] = clean
        if (clean := safe_header(last_modified)) is not None:
            headers["If-Modified-Since"] = clean
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        status = response.status
        if 300 <= status < 400 and status != 304:
            raise FetchError("Redirects are disabled; configure the final public HTTPS endpoint")
        if status not in (200, 304):
            return Response(
                status=status, retry_after=safe_header(response.getheader("Retry-After"))
            )
        body = _read_limited(response, source.max_bytes) if status == 200 else b""
        if time.monotonic() - started >= source.timeout_seconds:
            raise FetchError("Request exceeded the deadline")
        return Response(
            status=status,
            body=body,
            etag=safe_header(response.getheader("ETag")),
            last_modified=safe_header(response.getheader("Last-Modified")),
        )
    except FetchError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise FetchError("HTTPS request failed or timed out") from exc
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        if response is not None:
            response.close()
        conn.close()
