# Security

This is a local, single-user command-line tool for trusted source configuration authors, not a hosted URL fetching API. Do not put secrets in configurations or URLs. Do not configure private or authenticated endpoints.

Current maintained version: 0.1.x. If you find a potential SSRF, protocol parsing or state integrity issue, avoid testing against real internal services. Provide a synthetic/mocked reproduction and the version. Use the repository’s private vulnerability reporting feature if enabled, or ask maintainers for an appropriate private channel; do not publish real credentials or private endpoint details.

The code rejects redirects, private/mixed DNS answers, IP literals, unsupported encodings and unbounded response bodies. TLS is mandatory. OS DNS, routing, trust stores and endpoint permissions are still the operator's responsibility. This tool is not intended for untrusted multi-tenant deployment. No background service is installed.
