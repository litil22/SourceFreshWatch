"""Parse only observation timestamps and counts, never retain item content."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .config import Source, unique_pairs

UTC = timezone.utc
MAX_ITEMS = 10000


class FeedError(ValueError):
    """Payload does not match the configured feed format."""


@dataclass(frozen=True)
class Snapshot:
    item_count: int
    dated_count: int
    missing_date_count: int
    latest_observation: datetime | None


def iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z") if value else None


def timestamp(value, *, allow_mail_date=False) -> datetime | None:
    """Accept only timezone-aware ISO-8601/RFC3339 or optional RFC2822 dates."""
    if not isinstance(value, str) or len(value) > 128:
        return None
    value = value.strip()
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        if not allow_mail_date:
            return None
        try:
            result = parsedate_to_datetime(value)
        except (ValueError, OverflowError, TypeError):
            return None
    if result.tzinfo is None or result.utcoffset() is None:
        return None
    try:
        return result.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _get_path(value, path):
    for part in path:
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _json_dates(text: str, source: Source):
    try:
        payload = json.loads(text, object_pairs_hook=unique_pairs)
    except (ValueError, RecursionError) as exc:
        raise FeedError("Invalid or ambiguous JSON payload") from exc
    entries = _get_path(payload, source.items_path)
    if not isinstance(entries, list):
        raise FeedError("Configured JSON items_path does not resolve to an array")
    if len(entries) > MAX_ITEMS:
        raise FeedError("Feed exceeds item-count limit")
    return [timestamp(_get_path(entry, source.timestamp_path)) for entry in entries]


def _date(element, tags, allow_mail_date):
    for tag in tags:
        date = timestamp(element.findtext(tag), allow_mail_date=allow_mail_date)
        if date is not None:
            return date
    return None


def _xml_dates(text: str, kind: str):
    # Reject DTDs/entities, including case variants, before invoking the parser.
    # Input has already been decoded as UTF-8, so alternate encodings cannot hide them.
    if "\x00" in text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise FeedError("XML DTD/entity declarations are not allowed")
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError, RecursionError) as exc:
        raise FeedError("Invalid XML feed") from exc
    if kind == "rss":
        if root.tag != "rss" or root.find("channel") is None:
            raise FeedError("Expected an RSS 2.0-style rss/channel document")
        entries = root.find("channel").findall("item")
        tags = ("pubDate", "{http://purl.org/dc/elements/1.1/}date")
        mail = True
    else:
        namespace = "{http://www.w3.org/2005/Atom}"
        if root.tag != namespace + "feed":
            raise FeedError("Expected an Atom 1.0 feed")
        entries = root.findall(namespace + "entry")
        tags = (namespace + "updated", namespace + "published")
        mail = False
    if len(entries) > MAX_ITEMS:
        raise FeedError("Feed exceeds item-count limit")
    return [_date(entry, tags, mail) for entry in entries]


def parse_snapshot(body: bytes, source: Source) -> Snapshot:
    """Summarize a bounded RSS, Atom or JSON response from its item timestamps."""
    if len(body) > source.max_bytes:
        raise FeedError("Payload exceeds configured byte limit")
    try:
        text = body.decode("utf-8-sig")
    except UnicodeError as exc:
        raise FeedError("Only UTF-8 feed snapshots are supported") from exc
    dates = _json_dates(text, source) if source.kind == "json" else _xml_dates(text, source.kind)
    valid = [date for date in dates if date is not None]
    return Snapshot(len(dates), len(valid), len(dates) - len(valid), max(valid, default=None))
