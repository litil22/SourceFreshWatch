# SourceFreshWatch

A small, local-first Python command-line tool for checking whether a **known public feed actually contains recent observations**. It separates when a source published a dated item from when your machine last checked the endpoint. A successful HTTP request alone does not mean that incoming data is fresh.

Useful for maintaining public open-data dashboards, monitoring a researcher’s published data feeds, and deciding when to flag a stale source rather than treating old figures as live. It saves only aggregate timestamp/count metadata and conditional HTTP headers; article text, headlines, measurements and complete responses are never persisted.

## Install and try offline

Python 3.10 or newer, no runtime dependencies. From this repository:

```sh
python -m pip install .
sourcefreshwatch --config examples/sources.json validate
sourcefreshwatch --config examples/sources.json inspect --source sample-weather-rss --file examples/sample.rss
sourcefreshwatch --config examples/sources.json inspect --source sample-observations-json --file examples/sample.json
```

Both sample feeds are **synthetic**. Their example.org URLs are placeholders, not live data sources. The `inspect` command never contacts those URLs, never writes state and does not report any successful network retrieval. Its timestamp freshness changes as the calendar advances.

## Check a real, permitted public endpoint

Create a JSON `sources.json` using the sample structure. Replace the placeholder URL with the exact final HTTPS URL of a feed you are permitted to retrieve. Do not configure credentials, access tokens, private/internal addresses, media downloads or endpoints requiring authentication.

For RSS/Atom:

```json
{
  "sources": [
    {
      "name": "weather-observations",
      "url": "https://example.org/replace-with-public-rss",
      "kind": "rss",
      "stale_after_seconds": 3600,
      "min_interval_seconds": 300,
      "timeout_seconds": 15,
      "max_bytes": 262144
    }
  ]
}
```

For JSON arrays nested in an object:

```json
{
  "sources": [
    {
      "name": "observations",
      "url": "https://example.org/replace-with-public-json",
      "kind": "json",
      "items_path": ["data", "records"],
      "timestamp_path": ["metadata", "observed_at"]
    }
  ]
}
```

Use an empty `items_path` array for a top-level JSON array. Paths are literal object keys, not JSONPath expressions. The timestamp field must be a timezone-aware ISO-8601 string (RSS additionally accepts an RFC 2822 date). Undated and invalid timestamps are counted, not guessed. Atom uses `updated` then `published`; RSS uses item `pubDate` then Dublin Core `date`. Feed-level publication/refresh metadata is **not** treated as an observation timestamp.

```sh
sourcefreshwatch --config sources.json --state freshness-state.json refresh
sourcefreshwatch --config sources.json --state freshness-state.json status --json
sourcefreshwatch --config sources.json --state freshness-state.json status --require-fresh
```

No background process is installed or scheduled. Run `refresh` explicitly when you want to check. It makes at most one GET for each due configured endpoint in a run (up to 50). It skips checks until the saved per-source interval expires, uses ETag and Last-Modified when available, and backs off after a failure, including HTTP 429/503. Server Retry-After is honored up to seven days; exponential client backoff is capped at one day. Endpoint or format/path changes reset that source's prior conditional state. Backoff does not replace the publisher's rate-limit requirements: choose a permitted rate and do not run multiple state files against the same endpoint.

### What the status means

| Field | Meaning |
|---|---|
| `latest_observation` | Latest valid UTC item timestamp in the last received snapshot. It may be missing even though the feed downloaded successfully. |
| `last_attempt_at` | Start of the most recent actual HTTP attempt. |
| `last_checked_at` | Most recent valid download (200) or successful conditional response (304). |
| `last_download_at` | Most recent 200 response that parsed correctly. A 304 does not advance this. |
| `last_outcome` | `never_checked`, `downloaded`, `not_modified`, or `error`. |
| `freshness` | `fresh`, `stale`, `future` (more than five minutes ahead of local clock), or `unknown`. |
| `this_run` | `downloaded`, `not_modified`, `deferred`, or `error` for this refresh only. |

A failed check preserves the previous snapshot metadata but records the error and next eligible attempt. This intentionally keeps retrieval and observation freshness independent. A 304 is valid only after a conditional snapshot exists. A valid 200 with no usable timestamps replaces the previous observation with unknown.

Exit codes: `0` for successful commands or a refresh with only successful/deferred checks; `1` for attempted retrieval failure or `status --require-fresh` when a source is non-fresh or its last check failed; `2` for invalid configuration, invalid local input, corrupt/locked state or usage errors. Deferred checks retain the prior error/status. A corrupt state is never silently reset. State updates use an exclusive lock file and atomic replacement; if a crashed process leaves a lock, confirm that no refresh process is active before removing the stale `<state>.lock`. The same state file should be used for subsequent refreshes.

## Network safety and limitations

- Only explicitly configured exact public DNS HTTPS endpoints on port 443. No IP literals, URL credentials, common credential-like query names, fragments, proxies, redirects, or arbitrary discovery. Custom secret names cannot be reliably detected; never put them in the URL. DNS resolves once per check; all returned addresses must be public unicast. The actual socket connects to a validated numeric address while TLS validates the original host and SNI. Mixed public/private, local, reserved, multicast, mapped and common IPv6 transition ranges are refused.
- TLS uses the operating system/Python trusted CA configuration and certificate verification. Responses are limited by `max_bytes` (1 KiB–4 MiB), a request deadline (1–120 seconds), 10,000 feed items, and UTF-8-only parsing. XML DTD/entity declarations, unsupported compressed content, ambiguous HTTP framing and malformed responses are refused.
- OS DNS lookup can take longer than the request deadline; Python's portable `getaddrinfo` cannot be interrupted safely. A result arriving after the deadline is refused before opening a socket. The direct transport cannot guarantee how an administrator's routing/NAT or trust store is configured. Use on trusted hosts and keep normal network egress controls.
- No authenticated feeds, pagination, archive crawling, scraping or news content retention. This is not an arbitrary remote URL service, nor a hardened multi-tenant proxy. It is **local command-line tooling** for trusted configuration authors. Never expose it as an API accepting remote user-provided URLs.
- Timestamp freshness is only a signal based on publisher-provided dates, not a measurement of completeness, truth, scarcity or demand. Publishers may backdate, omit, mislabel or publish future dates. Not a warning system or safety-critical alerting tool.
- No live source claims: automated tests use synthetic feed snapshots and mock network transports. Test real endpoints yourself only where retrieval is allowed by the publisher.

## Development

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python -m pip install build
python -m build
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). MIT licensed.
