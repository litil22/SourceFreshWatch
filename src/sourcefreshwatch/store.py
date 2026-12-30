"""Atomic, versioned local metadata state with a single-writer lock."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import MAX_SOURCES, unique_pairs
from .feed import timestamp
from .transport import safe_header

MAX_STATE_BYTES = 2 * 1024 * 1024
VERSION = 1


class StateError(RuntimeError):
    """State cannot be safely read or updated."""


@dataclass
class Record:
    fingerprint: str
    last_attempt_at: str | None = None
    last_checked_at: str | None = None
    last_download_at: str | None = None
    latest_observation: str | None = None
    item_count: int | None = None
    dated_count: int | None = None
    missing_date_count: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    next_allowed_at: str | None = None
    consecutive_failures: int = 0
    last_outcome: str = "never_checked"
    last_error: str | None = None


def _validate_record(raw):
    if not isinstance(raw, dict) or set(raw) - Record.__dataclass_fields__.keys():
        raise StateError("Invalid state record")
    try:
        record = Record(**raw)
    except TypeError as exc:
        raise StateError("Incomplete state record") from exc
    if (
        not isinstance(record.fingerprint, str)
        or len(record.fingerprint) != 64
        or any(c not in "0123456789abcdef" for c in record.fingerprint)
    ):
        raise StateError("Invalid source fingerprint")
    for field in (
        "last_attempt_at",
        "last_checked_at",
        "last_download_at",
        "latest_observation",
        "next_allowed_at",
    ):
        value = getattr(record, field)
        if value is not None and timestamp(value) is None:
            raise StateError(f"Invalid state timestamp: {field}")
    for field in ("item_count", "dated_count", "missing_date_count"):
        value = getattr(record, field)
        if value is not None and (type(value) is not int or not 0 <= value <= 10000):
            raise StateError(f"Invalid state count: {field}")
    if (
        type(record.consecutive_failures) is not int
        or not 0 <= record.consecutive_failures <= 1000000
    ):
        raise StateError("Invalid failure count")
    if record.last_outcome not in ("never_checked", "downloaded", "not_modified", "error"):
        raise StateError("Invalid state outcome")
    if record.last_error is not None and (
        not isinstance(record.last_error, str)
        or len(record.last_error) > 200
        or any(ord(c) < 32 for c in record.last_error)
    ):
        raise StateError("Invalid state error")
    for field in ("etag", "last_modified"):
        value = getattr(record, field)
        if value is not None and safe_header(value) is None:
            raise StateError(f"Invalid conditional header: {field}")
    return record


def load_state(path: Path) -> dict[str, Record]:
    """Read state, failing visibly on corruption rather than resetting rate limits."""
    try:
        with path.open("rb") as file:
            raw = file.read(MAX_STATE_BYTES + 1)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise StateError("Unable to read state") from exc
    if len(raw) > MAX_STATE_BYTES:
        raise StateError("State exceeds size limit")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise StateError("State is not valid JSON") from exc
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "records"}
        or type(data["version"]) is not int
        or data["version"] != VERSION
        or not isinstance(data["records"], dict)
        or len(data["records"]) > MAX_SOURCES
    ):
        raise StateError("Unsupported state schema")
    records = {}
    for key, value in data["records"].items():
        if not isinstance(key, str) or not 1 <= len(key) <= 64:
            raise StateError("Invalid state source name")
        records[key] = _validate_record(value)
    return records


@contextmanager
def writer_lock(path: Path):
    """Acquire an exclusive lock file for refresh (no daemon or lock stealing)."""
    lock = path.with_name(path.name + ".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise StateError(
            "State is locked by another refresh or a previous interrupted refresh"
        ) from exc
    except OSError as exc:
        raise StateError("Unable to create state lock") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(f"pid={os.getpid()}\n")
        yield
    finally:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def save_state(path: Path, records: dict[str, Record]) -> None:
    """Atomically replace state with UTF-8 metadata; do not persist feed bodies."""
    payload = (
        json.dumps(
            {
                "version": VERSION,
                "records": {name: asdict(record) for name, record in records.items()},
            },
            sort_keys=True,
            indent=2,
            ensure_ascii=True,
        )
        + "\n"
    )
    if len(payload.encode("utf-8")) > MAX_STATE_BYTES:
        raise StateError("State exceeds size limit")
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as file:
            temporary = Path(file.name)
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise StateError("Unable to save state atomically") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
