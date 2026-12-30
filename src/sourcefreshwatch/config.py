"""Strict, explicit source configuration and URL validation."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlunsplit

MAX_CONFIG_BYTES = 256 * 1024
MAX_SOURCES = 50


class ConfigError(ValueError):
    """Configuration contains unsupported or unsafe input."""


class DuplicateKey(ValueError):
    """JSON contained a repeated key."""


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKey(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def validate_url(url: str) -> str:
    """Validate public HTTPS URL syntax; DNS addresses are checked at connection time."""
    if not isinstance(url, str) or not (1 <= len(url) <= 4096):
        raise ConfigError("URL must be a string of at most 4096 characters")
    if any(ord(c) < 33 or ord(c) > 126 or c == "\\" for c in url):
        raise ConfigError("URL must use printable ASCII without spaces or backslashes")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ConfigError("Invalid URL syntax") from exc
    if parts.scheme != "https" or not host:
        raise ConfigError("Only HTTPS endpoints are allowed")
    if parts.username is not None or parts.password is not None or parts.fragment or "#" in url:
        raise ConfigError("URL credentials and fragments are not allowed")
    if port not in (None, 443):
        raise ConfigError("Only the standard HTTPS port (443) is allowed")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ConfigError("Use a public DNS hostname, not an IP literal")
    labels = host.split(".")
    if (
        len(host) > 253
        or len(labels) < 2
        or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        or labels[-1].isdigit()
        or host.endswith((".localhost", ".local", ".internal", ".home.arpa"))
    ):
        raise ConfigError("Use a fully qualified public DNS hostname")
    if parts.netloc.lower() not in (host, f"{host}:443"):
        raise ConfigError("Invalid or ambiguous host authority")
    if re.search(r"%(?![0-9a-fA-F]{2})", parts.path + parts.query):
        raise ConfigError("Invalid percent encoding in URL")
    # Credential-bearing query parameters are not a supported configuration
    # surface. This catches common names, not every possible custom secret.
    sensitive = {
        "access_token",
        "api_key",
        "apikey",
        "auth",
        "authorization",
        "client_secret",
        "key",
        "password",
        "secret",
        "signature",
        "token",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
    }
    try:
        query_pairs = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=100)
    except ValueError as exc:
        raise ConfigError("URL query has too many parameters") from exc
    if any(name.lower() in sensitive for name, _value in query_pairs):
        raise ConfigError("Credential-like query parameters are not supported")
    path = parts.path or "/"
    if not path.startswith("/") or path.startswith("//"):
        raise ConfigError("URL path must be an origin-relative path")
    return urlunsplit(("https", host, path, parts.query, ""))


def _integer(data, name, default, low, high):
    value = data.get(name, default)
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"{name} must be an integer in [{low}, {high}]")
    return value


def _path(data, name, *, allow_empty):
    value = data.get(name)
    if not isinstance(value, list) or (not allow_empty and not value):
        raise ConfigError(f"{name} must be a list of object keys")
    if len(value) > 12 or any(
        not isinstance(part, str) or not 1 <= len(part) <= 100 for part in value
    ):
        raise ConfigError(f"{name} has invalid or too many keys")
    return tuple(value)


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    kind: str
    stale_after_seconds: int = 86400
    min_interval_seconds: int = 300
    timeout_seconds: int = 15
    max_bytes: int = 262144
    items_path: tuple[str, ...] = ()
    timestamp_path: tuple[str, ...] = ()

    @property
    def fingerprint(self) -> str:
        identity = [self.url, self.kind, self.items_path, self.timestamp_path]
        return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def load_config(path: Path) -> list[Source]:
    """Load bounded JSON configuration, rejecting unknown and duplicate keys."""
    try:
        with path.open("rb") as file:
            raw = file.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigError("Configuration exceeds size limit")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError(f"Unable to read configuration: {exc.__class__.__name__}") from exc
    if not isinstance(data, dict) or set(data) != {"sources"}:
        raise ConfigError("Configuration must contain only a 'sources' list")
    sources = data["sources"]
    if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
        raise ConfigError(f"Configure 1 to {MAX_SOURCES} sources")
    names = set()
    urls = set()
    result = []
    allowed = {
        "name",
        "url",
        "kind",
        "stale_after_seconds",
        "min_interval_seconds",
        "timeout_seconds",
        "max_bytes",
        "items_path",
        "timestamp_path",
    }
    for item in sources:
        if not isinstance(item, dict) or set(item) - allowed:
            raise ConfigError("A source contains unsupported keys or is not an object")
        name = item.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
            raise ConfigError("Source name must use 1–64 letters, digits, '.', '-' or '_'")
        if name in names:
            raise ConfigError(f"Duplicate source name: {name}")
        url = validate_url(item.get("url"))
        if url in urls:
            raise ConfigError(f"Duplicate configured endpoint: {name}")
        kind = item.get("kind")
        if kind not in ("rss", "atom", "json"):
            raise ConfigError(f"{name}: kind must be rss, atom or json")
        paths = {}
        if kind == "json":
            paths["items_path"] = _path(item, "items_path", allow_empty=True)
            paths["timestamp_path"] = _path(item, "timestamp_path", allow_empty=False)
        elif {"items_path", "timestamp_path"} & item.keys():
            raise ConfigError("JSON path options are valid only for JSON sources")
        result.append(
            Source(
                name=name,
                url=url,
                kind=kind,
                stale_after_seconds=_integer(item, "stale_after_seconds", 86400, 60, 31 * 86400),
                min_interval_seconds=_integer(item, "min_interval_seconds", 300, 60, 86400),
                timeout_seconds=_integer(item, "timeout_seconds", 15, 1, 120),
                max_bytes=_integer(item, "max_bytes", 262144, 1024, 4 * 1024 * 1024),
                **paths,
            )
        )
        names.add(name)
        urls.add(url)
    return result
