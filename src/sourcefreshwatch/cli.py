"""CLI: configure, inspect local snapshots, refresh once, or read cached status."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, load_config
from .feed import FeedError
from .monitor import check_source, inspect_snapshot, record_for, status, utcnow
from .store import StateError, load_state, save_state, writer_lock


def _parser():
    parser = argparse.ArgumentParser(
        prog="sourcefreshwatch", description="Local one-shot public-feed freshness monitor"
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path, default=Path("sources.json"))
    parser.add_argument("--state", type=Path, default=Path("freshness-state.json"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="Validate configuration without DNS or network requests")
    refresh = sub.add_parser("refresh", help="Perform one conditional public GET per due source")
    refresh.add_argument("--json", action="store_true")
    report = sub.add_parser(
        "status", help="Show cached freshness and retrieval status (no network)"
    )
    report.add_argument("--json", action="store_true")
    report.add_argument(
        "--require-fresh",
        action="store_true",
        help="Exit 1 if any source is not fresh or its last retrieval failed",
    )
    inspect = sub.add_parser(
        "inspect", help="Inspect a local feed snapshot using source configuration"
    )
    inspect.add_argument("--source", required=True)
    inspect.add_argument("--file", type=Path, required=True)
    return parser


def _print_rows(rows, json_output):
    if json_output:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return
    for row in rows:
        print(
            f"{row['source']}: {row['freshness']} | "
            f"observation={row['latest_observation'] or '-'} | "
            f"checked={row['last_checked_at'] or '-'} | "
            f"downloaded={row['last_download_at'] or '-'} | "
            f"result={row.get('this_run', row['last_outcome'])}"
        )
        if row["last_error"]:
            print(f"  Last error: {row['last_error']}; next check {row['next_allowed_at']}")


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        sources = load_config(args.config)
        if args.command == "validate":
            print(f"Valid configuration: {len(sources)} public HTTPS source(s)")
            return 0
        if args.command == "inspect":
            source = next((entry for entry in sources if entry.name == args.source), None)
            if source is None:
                raise ConfigError("Unknown source")
            with args.file.open("rb") as file:
                body = file.read(source.max_bytes + 1)
            print(json.dumps(inspect_snapshot(source, body, utcnow()), indent=2, sort_keys=True))
            return 0
        if args.config.resolve() == args.state.resolve():
            raise ConfigError("State path must differ from configuration path")
        if args.command == "status":
            previous = load_state(args.state)
            now = utcnow()
            rows = [status(s, record_for(s, previous.get(s.name)), now) for s in sources]
            _print_rows(rows, args.json)
            return int(
                args.require_fresh
                and any(
                    row["freshness"] != "fresh" or row["last_outcome"] == "error" for row in rows
                )
            )
        rows = []
        with writer_lock(args.state):
            previous = load_state(args.state)
            records = {s.name: record_for(s, previous.get(s.name)) for s in sources}
            for source in sources:
                record = records[source.name]
                outcome = check_source(source, record)
                # Persist after each check so interrupted batches retain rate history.
                save_state(args.state, records)
                rows.append(status(source, record, utcnow(), outcome))
        _print_rows(rows, args.json)
        return int(any(row["this_run"] == "error" for row in rows))
    except (ConfigError, FeedError, StateError, OSError) as exc:
        print(f"sourcefreshwatch: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
