import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from sourcefreshwatch.config import ConfigError, Source, load_config, validate_url
from sourcefreshwatch.feed import FeedError, parse_snapshot, timestamp

UTC = timezone.utc


class ConfigTests(unittest.TestCase):
    def test_normalize_public_endpoint(self):
        self.assertEqual(
            validate_url("https://Example.COM:443/feed?a=1"), "https://example.com/feed?a=1"
        )

    def test_invalid_endpoints(self):
        for value in (
            "http://example.org/feed",
            "https://user:pass@example.org",
            "https://127.0.0.1/",
            "https://[::1]/",
            "https://example.org:444/",
            "https://example.org#secret",
            "https://localhost/",
            "https://foo.local/",
            "https://example.org\\@private.test/",
            "https://example.org/a b",
            "https://example.org/a%xx",
            "https://example.org//other",
            "https://127.1/",
            "https://example.org\n",
            "https://example.org.",
            "https://example.org:/",
            "https://example.org/feed?api_key=x",
            "https://example.org/feed?%74oken=x",
        ):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                validate_url(value)

    def _load(self, raw):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.json"
            path.write_text(raw)
            return load_config(path)

    def test_json_paths_and_defaults(self):
        result = self._load(
            json.dumps(
                {
                    "sources": [
                        {
                            "name": "sample",
                            "url": "https://example.org/api",
                            "kind": "json",
                            "items_path": ["payload", "records"],
                            "timestamp_path": ["observed_at"],
                        }
                    ]
                }
            )
        )
        self.assertEqual(result[0].items_path, ("payload", "records"))
        self.assertEqual(result[0].min_interval_seconds, 300)

    def test_bad_configurations(self):
        valid = {"name": "a", "url": "https://example.org", "kind": "rss"}
        cases = [
            {"sources": []},
            {"sources": [valid, valid]},
            {"sources": [valid, {**valid, "name": "b"}]},
            {"sources": [{**valid, "min_interval_seconds": 1}]},
            {"sources": [{**valid, "timeout_seconds": True}]},
            {"sources": [{**valid, "kind": "json"}]},
            {"sources": [{**valid, "token": "secret"}]},
            {"sources": [{**valid, "timestamp_path": ["x"]}]},
            {"sources": [{**valid, "name": "../escape"}]},
        ]
        for data in cases:
            with self.subTest(data=data), self.assertRaises(ConfigError):
                self._load(json.dumps(data))

    def test_duplicate_json_key_rejected(self):
        with self.assertRaises(ConfigError):
            self._load('{"sources":[],"sources":[]}')


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.rss = Source("rss", "https://example.org/rss", "rss")
        self.atom = Source("atom", "https://example.org/atom", "atom")
        self.json = Source(
            "json",
            "https://example.org/json",
            "json",
            items_path=("data",),
            timestamp_path=("meta", "time"),
        )

    def test_rss_item_time_only_feed_level_ignored(self):
        raw = b"""<rss version="2.0"><channel><lastBuildDate>Thu, 01 Jan 2099 00:00:00 GMT</lastBuildDate>
        <item><title>not stored</title><pubDate>Wed, 30 Dec 2026 12:00:00 +0530</pubDate></item>
        <item><pubDate>Wed, 30 Dec 2026 10:00:00 +0000</pubDate></item>
        <item><title>missing date</title></item></channel></rss>"""
        result = parse_snapshot(raw, self.rss)
        self.assertEqual(
            (result.item_count, result.dated_count, result.missing_date_count), (3, 2, 1)
        )
        self.assertEqual(result.latest_observation, datetime(2026, 12, 30, 10, tzinfo=UTC))

    def test_atom_dates_and_empty_feed(self):
        raw = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <published>2026-12-30T08:00:00Z</published><updated>2026-12-30T10:00:00+01:00</updated>
        </entry></feed>"""
        self.assertEqual(
            parse_snapshot(raw, self.atom).latest_observation, datetime(2026, 12, 30, 9, tzinfo=UTC)
        )
        self.assertIsNone(
            parse_snapshot(
                b'<feed xmlns="http://www.w3.org/2005/Atom"/>', self.atom
            ).latest_observation
        )

    def test_nested_json_date_and_missing(self):
        raw = b'{"data":[{"meta":{"time":"2026-12-30T08:00:00Z"}},{"meta":{"time":"bad"}},{}]}'
        result = parse_snapshot(raw, self.json)
        self.assertEqual(
            (result.item_count, result.dated_count, result.missing_date_count), (3, 1, 2)
        )

    def test_invalid_payloads_rejected(self):
        for source, payload in (
            (self.rss, b"<html/>"),
            (self.atom, b"<rss/>"),
            (self.rss, b'<!DOCTYPE rss [<!ENTITY x "bad">]><rss><channel>&x;</channel></rss>'),
            (self.rss, "<rss/>".encode("utf-16")),
            (self.rss, b"<rss><channel>"),
            (self.json, b'{"data":{} }'),
            (self.json, b'{"data":[],"data":[]}'),
        ):
            with self.subTest(payload=payload), self.assertRaises(FeedError):
                parse_snapshot(payload, source)

    def test_invalid_primary_date_falls_back_to_alternate_date(self):
        raw = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><updated>invalid</updated><published>2026-12-30T10:00:00Z</published></entry></feed>'
        self.assertEqual(
            parse_snapshot(raw, self.atom).latest_observation,
            datetime(2026, 12, 30, 10, tzinfo=UTC),
        )

    def test_payload_limit(self):
        with self.assertRaises(FeedError):
            parse_snapshot(b"x" * 262145, self.rss)

    def test_naive_dates_rejected(self):
        self.assertIsNone(timestamp("2026-12-31T12:00:00"))
        self.assertIsNone(timestamp("2026-12-31"))
        self.assertIsNone(timestamp("Wed, 30 Dec 2026 10:00:00 -0000", allow_mail_date=True))
