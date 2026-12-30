"""One-shot retrieval policy, freshness classification and conditional state."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta

from .config import Source
from .feed import UTC, FeedError, Snapshot, iso, parse_snapshot, timestamp
from .store import Record
from .transport import FetchError, fetch, safe_header

FUTURE_TOLERANCE = timedelta(minutes=5)
MAX_BACKOFF = 86400
MAX_RETRY_AFTER = 7 * 86400


def utcnow() -> datetime:
    return datetime.now(UTC)


def freshness(value: str | None, now: datetime, stale_after_seconds: int) -> str:
    observed = timestamp(value)
    if observed is None:
        return "unknown"
    age = now - observed
    if age < -FUTURE_TOLERANCE:
        return "future"
    return "stale" if age.total_seconds() > stale_after_seconds else "fresh"


def _retry_delay(value: str | None, now: datetime) -> int:
    if value is None:
        return 0
    if value.isascii() and value.isdigit() and len(value) <= 12:
        return min(MAX_RETRY_AFTER, int(value))
    date = timestamp(value, allow_mail_date=True)
    if date is None:
        return 0
    return max(0, min(MAX_RETRY_AFTER, int((date - now).total_seconds())))


def _backoff(source: Source, failures: int, retry_after: str | None, now: datetime) -> datetime:
    exponential = min(MAX_BACKOFF, source.min_interval_seconds * 2 ** min(failures - 1, 16))
    return now + timedelta(seconds=max(exponential, _retry_delay(retry_after, now)))


def record_for(source: Source, existing: Record | None) -> Record:
    return (
        existing
        if existing and existing.fingerprint == source.fingerprint
        else Record(source.fingerprint)
    )


def status(source: Source, record: Record, now: datetime, attempt: str | None = None) -> dict:
    result = {
        "source": source.name,
        "kind": source.kind,
        "freshness": freshness(record.latest_observation, now, source.stale_after_seconds),
        **asdict(record),
    }
    # Do not expose conditional metadata or endpoint identity in CLI output.
    for key in ("fingerprint", "etag", "last_modified"):
        result.pop(key)
    if attempt is not None:
        result["this_run"] = attempt
    return result


def inspect_snapshot(source: Source, body: bytes, now: datetime) -> dict:
    snap = parse_snapshot(body, source)
    observation = iso(snap.latest_observation)
    return {
        "source": source.name,
        "kind": source.kind,
        "item_count": snap.item_count,
        "dated_count": snap.dated_count,
        "missing_date_count": snap.missing_date_count,
        "latest_observation": observation,
        "freshness": freshness(observation, now, source.stale_after_seconds),
        "retrieval": "local_snapshot_only",
    }


def _store_snapshot(record: Record, snapshot: Snapshot) -> None:
    record.latest_observation = iso(snapshot.latest_observation)
    record.item_count = snapshot.item_count
    record.dated_count = snapshot.dated_count
    record.missing_date_count = snapshot.missing_date_count


def check_source(source: Source, record: Record, *, transport=fetch, clock=utcnow) -> str:
    """Refresh one source, honoring rate limits and retaining old metadata on errors."""
    start = clock()
    next_allowed = timestamp(record.next_allowed_at)
    if next_allowed is not None and start < next_allowed:
        return "deferred"
    record.last_attempt_at = iso(start)
    retry_after = None
    try:
        response = transport(source, record.etag, record.last_modified)
        retry_after = response.retry_after
        if response.status == 200:
            snapshot = parse_snapshot(response.body, source)
            finish = clock()
            _store_snapshot(record, snapshot)
            record.last_download_at = iso(finish)
            record.etag = safe_header(response.etag)
            record.last_modified = safe_header(response.last_modified)
            outcome = "downloaded"
        elif response.status == 304:
            if record.last_download_at is None or not (record.etag or record.last_modified):
                raise FetchError("Unexpected 304 without a previous conditional snapshot")
            finish = clock()
            record.etag = safe_header(response.etag) or record.etag
            record.last_modified = safe_header(response.last_modified) or record.last_modified
            outcome = "not_modified"
        else:
            raise FetchError(f"HTTP {response.status}")
        record.last_checked_at = iso(finish)
        record.next_allowed_at = iso(finish + timedelta(seconds=source.min_interval_seconds))
        record.last_outcome = outcome
        record.consecutive_failures = 0
        record.last_error = None
        return outcome
    except (FeedError, FetchError) as exc:
        finish = clock()
        record.consecutive_failures = min(1000000, record.consecutive_failures + 1)
        record.last_outcome = "error"
        record.last_error = "".join(c if ord(c) >= 32 else " " for c in str(exc))[:200]
        record.next_allowed_at = iso(
            _backoff(source, record.consecutive_failures, retry_after, finish)
        )
        return "error"
