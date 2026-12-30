import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from sourcefreshwatch.cli import main
from sourcefreshwatch.config import Source
from sourcefreshwatch.feed import iso
from sourcefreshwatch.monitor import check_source, freshness, record_for, status
from sourcefreshwatch.store import Record, StateError, load_state, save_state, writer_lock
from sourcefreshwatch.transport import FetchError, Response

UTC = timezone.utc
NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
RSS = b"""<rss version="2.0"><channel><item><title>KEEP OUT OF STATE</title>
<description>NOT STORED</description><pubDate>Wed, 30 Dec 2026 10:00:00 GMT</pubDate>
</item></channel></rss>"""


class Clock:
    def __init__(self):
        self.value = NOW

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.source = Source("public", "https://example.org/rss", "rss", min_interval_seconds=60)
        self.clock = Clock()
        self.record = Record(self.source.fingerprint)

    def test_initial_check_and_conditional_304_separate_observation_and_retrieval(self):
        transport = Mock(
            side_effect=[
                Response(200, RSS, etag='"v1"', last_modified="Wed, 30 Dec 2026 10:00:00 GMT"),
                Response(304),
            ]
        )
        self.assertEqual(
            check_source(self.source, self.record, transport=transport, clock=self.clock),
            "downloaded",
        )
        self.assertEqual(self.record.latest_observation, "2026-12-30T10:00:00Z")
        self.assertEqual(self.record.last_checked_at, iso(NOW))
        self.assertEqual(self.record.last_download_at, iso(NOW))
        self.clock.advance(59)
        self.assertEqual(
            check_source(self.source, self.record, transport=transport, clock=self.clock),
            "deferred",
        )
        self.assertEqual(transport.call_count, 1)
        self.clock.advance(1)
        self.assertEqual(
            check_source(self.source, self.record, transport=transport, clock=self.clock),
            "not_modified",
        )
        self.assertEqual(self.record.last_download_at, iso(NOW))
        self.assertEqual(self.record.last_checked_at, iso(self.clock()))
        self.assertEqual(self.record.latest_observation, "2026-12-30T10:00:00Z")
        self.assertEqual(
            transport.call_args.args, (self.source, '"v1"', "Wed, 30 Dec 2026 10:00:00 GMT")
        )
        self.assertNotIn("etag", status(self.source, self.record, self.clock()))

    def test_backoff_retains_previous_observation(self):
        transport = Mock(
            side_effect=[
                Response(200, RSS, etag='"v1"'),
                Response(429, retry_after="600"),
                FetchError("network"),
                Response(200, b"<rss><channel/></rss>"),
            ]
        )
        check_source(self.source, self.record, transport=transport, clock=self.clock)
        self.clock.advance(60)
        self.assertEqual(
            check_source(self.source, self.record, transport=transport, clock=self.clock), "error"
        )
        self.assertEqual(self.record.latest_observation, "2026-12-30T10:00:00Z")
        self.assertEqual(self.record.last_checked_at, iso(NOW))
        self.assertEqual(self.record.next_allowed_at, iso(self.clock() + timedelta(seconds=600)))
        self.clock.advance(599)
        self.assertEqual(
            check_source(self.source, self.record, transport=transport, clock=self.clock),
            "deferred",
        )
        self.clock.advance(1)
        self.assertEqual(
            check_source(self.source, self.record, transport=transport, clock=self.clock), "error"
        )
        self.assertEqual(self.record.next_allowed_at, iso(self.clock() + timedelta(seconds=120)))
        self.clock.advance(120)
        self.assertEqual(
            check_source(self.source, self.record, transport=transport, clock=self.clock),
            "downloaded",
        )
        self.assertIsNone(self.record.latest_observation)
        self.assertEqual(self.record.consecutive_failures, 0)

    def test_parse_failure_does_not_replace_snapshot(self):
        transport = Mock(side_effect=[Response(200, RSS), Response(200, b"<html/>")])
        check_source(self.source, self.record, transport=transport, clock=self.clock)
        self.clock.advance(60)
        self.assertEqual(
            check_source(self.source, self.record, transport=transport, clock=self.clock), "error"
        )
        self.assertEqual(self.record.item_count, 1)
        self.assertEqual(self.record.last_download_at, iso(NOW))

    def test_unexpected_304(self):
        self.assertEqual(
            check_source(
                self.source, self.record, transport=lambda *_: Response(304), clock=self.clock
            ),
            "error",
        )
        self.assertIsNone(self.record.last_checked_at)

    def test_changed_source_resets_conditional_state(self):
        self.record.etag = '"old"'
        changed = Source("public", "https://example.org/new", "rss")
        self.assertIsNone(record_for(changed, self.record).etag)
        self.assertIs(record_for(self.source, self.record), self.record)

    def test_status_classifications(self):
        self.assertEqual(freshness(None, NOW, 60), "unknown")
        self.assertEqual(freshness(iso(NOW), NOW, 60), "fresh")
        self.assertEqual(freshness(iso(NOW - timedelta(seconds=61)), NOW, 60), "stale")
        self.assertEqual(freshness(iso(NOW + timedelta(minutes=6)), NOW, 60), "future")

    def test_http_date_retry_after(self):
        result = check_source(
            self.source,
            self.record,
            transport=lambda *_: Response(503, retry_after="Wed, 30 Dec 2026 12:15:00 GMT"),
            clock=self.clock,
        )
        self.assertEqual(result, "error")
        self.assertEqual(self.record.next_allowed_at, "2026-12-30T12:15:00Z")


class StoreAndCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "sources.json"
        self.state = self.root / "state.json"
        self.config.write_text(
            json.dumps(
                {
                    "sources": [
                        {
                            "name": "public",
                            "url": "https://example.org/rss",
                            "kind": "rss",
                            "min_interval_seconds": 60,
                        }
                    ]
                }
            )
        )
        self.source = Source("public", "https://example.org/rss", "rss", min_interval_seconds=60)

    def test_atomic_state_contains_no_feed_items(self):
        record = Record(self.source.fingerprint)
        check_source(
            self.source,
            record,
            transport=lambda *_: Response(200, RSS, etag='"v1"'),
            clock=lambda: NOW,
        )
        save_state(self.state, {"public": record})
        self.assertNotIn("KEEP OUT OF STATE", self.state.read_text())
        self.assertNotIn("NOT STORED", self.state.read_text())
        self.assertEqual(load_state(self.state)["public"], record)

    def test_lock_exclusive_and_released(self):
        with writer_lock(self.state), self.assertRaises(StateError), writer_lock(self.state):
            self.fail("acquired second writer's lock")
        self.assertFalse(self.state.with_name("state.json.lock").exists())
        with writer_lock(self.state):
            pass

    def test_corrupt_state_fails_visibly(self):
        for text in (
            '{"version":2,"records":{}}',
            "{",
            '{"version":1,"records":{"x":{"fingerprint":"bad"}}}',
        ):
            self.state.write_text(text)
            with self.assertRaises(StateError):
                load_state(self.state)

    def _cli(self, *args):
        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = main(["--config", str(self.config), "--state", str(self.state), *args])
        return code, output.getvalue(), error.getvalue()

    def test_cli_inspect_and_validate_are_offline(self):
        sample = self.root / "example.xml"
        sample.write_bytes(RSS)
        with patch(
            "sourcefreshwatch.cli.check_source", side_effect=AssertionError("network called")
        ):
            code, out, _ = self._cli("validate")
            self.assertEqual(code, 0)
            code, out, _ = self._cli("inspect", "--source", "public", "--file", str(sample))
            self.assertEqual(json.loads(out)["retrieval"], "local_snapshot_only")
            self.assertEqual(code, 0)
            self.assertFalse(self.state.exists())

    def test_cli_status_and_refresh_persist_real_metadata_without_network(self):
        code, out, _ = self._cli("status", "--json", "--require-fresh")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)[0]["last_outcome"], "never_checked")

        def fake_check(source, record):
            return check_source(
                source, record, transport=lambda *_: Response(200, RSS), clock=lambda: NOW
            )

        with patch("sourcefreshwatch.cli.check_source", side_effect=fake_check):
            code, out, _ = self._cli("refresh", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["this_run"], "downloaded")
        self.assertEqual(
            load_state(self.state)["public"].latest_observation, "2026-12-30T10:00:00Z"
        )

    def test_cli_protects_config_from_state_overwrite(self):
        before = self.config.read_text()
        with contextlib.redirect_stderr(io.StringIO()):
            code = main(["--config", str(self.config), "--state", str(self.config), "refresh"])
        self.assertEqual(code, 2)
        self.assertEqual(self.config.read_text(), before)
