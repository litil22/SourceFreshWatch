# Validation for SourceFreshWatch 0.1.0

This release was built and tested locally on Linux. All test data and mocked HTTP responses are synthetic; no live endpoint, production feed or external service was queried as part of validation.

| Check | Observed result |
| --- | --- |
| Ruff 0.17.8 format and lint | Pass |
| Python 3.12.16 unit suite | 38 passed |
| Python 3.10.22 installed-wheel unit suite | 38 passed |
| Wheel and source distribution | Built successfully |
| Clean, offline wheel installation | Successful on Python 3.10 and 3.12 |
| Installed console command | Version, configuration validation and local RSS/JSON snapshot inspection succeeded |
| Runtime dependencies | None declared |

Verified regressions include unsafe URL authorities/credentials, private and mixed DNS answers, IPv6 mapping/transition cases, numeric IP pinning and SNI, conditional request headers, redirects, malformed/oversize/chunked response framing, missing and timezone-aware dates, XML DTD refusal, alternate item dates, distinct observation/retrieval timestamps, 304 semantics, exponential and Retry-After backoff, state consistency, exclusive writer lock, and CLI status/inspection.

The GitHub Actions workflow is configured for Python 3.10 and 3.12 on Linux and Windows, but these hosted runs, Windows execution and actual public-server TLS behavior have not been verified. Network tests use injected transport/socket mocks; OS-level routing and DNS behavior depend on the operator's environment. The CLI is intended only for local trusted configurations, not a multi-tenant service.
