# Contributing

Contributions are welcome. Keep patches focused, add regression tests, and explain any behavior or compatibility changes.

- Prefer Python standard library and synthetic fixtures. Tests must not need network access, credentials or a paid service.
- Run `python -m unittest discover -s tests -v` and an actual installed-wheel CLI smoke test.
- Do not relax public HTTPS/DNS checks, time and size limits, or conditional retrieval policy without a documented, tested reason. Do not store feed bodies or personal data.
- Keep source format, observation timestamp, and retrieval timestamp distinct. Date parsing must never substitute local clock time for a missing publisher date.
- Clearly attribute third-party contributions and disclose AI assistance where relevant to review. Do not claim tests or live endpoints that were not verified.
- Security concerns should be reported privately when supported; see SECURITY.md.

Changes are under the project's MIT license.
