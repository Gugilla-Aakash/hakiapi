# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Optional AI tool exports on sync/async clients: `as_openai_tools()` (Responses
  and Chat Completions formats) and `as_anthropic_tools()`.
- `to_mcp_server()` using the official MCP SDK, with stdio, Streamable HTTP, and
  ASGI deployment support. Existing clients retain ownership of authentication
  and request protections; server authentication is configured separately.
- Typed argument validation, endpoint/resource discovery, include/exclude
  selections, and sync/async tool dispatch with bounded pagination results.
- Separate `ai` and `mcp` extras; core imports and installations stay independent.
- Protocol tests with real MCP clients, stdio, and Streamable HTTP, plus optional
  dependency isolation checks and runnable AI/MCP examples.
- Lazy `async_paginate()` with shared sync/async page parsing and response cleanup.
- Explicit `allowed_methods` retry policy on both client constructors;
  sync clients also expose `max_retries` and `backoff_factor`.
- Automatic OAuth refresh and `allow_interactive=False` for background services.
- A `py.typed` marker and isolated wheel installation checks in CI.
- Regression tests for transport retries, concurrent recovery, cancellation,
  OAuth refresh lifecycle, and pagination parity.

### Changed
- Preserve existing retry defaults, including POST/PATCH. The new
  `allowed_methods=DEFAULT_RETRY_METHODS` option restricts retries to idempotent
  methods; `None` retains all supported methods, and an empty collection allows none.
- Both clients count one circuit failure per logical call after retries finish.
  HALF_OPEN admits one probe, releases abandoned probes, and ignores stale results.
- OAuth refresh failures preserve credentials except for a definitive
  `invalid_grant`; refresh calls through one flow instance are serialized.
- Link pagination resolves base paths correctly and rejects links outside the
  client's origin/base path. Invalid response bodies are no longer printed.
- Test suite: 573 passing on local Python 3.11, 3.12, and 3.14;
  95.39% coverage on Python 3.14.
- CI dependency auditing now installs async and optional AI/MCP dependencies.

### Fixed
- Declare the required `typing_extensions` runtime dependency.
- Prevent malformed refresh responses from overwriting saved credentials.
- Reject invalid initial OAuth responses before saving credentials, with typed errors.
- Enforce the async response-size guard against decoded bodies, including gzip.
- Reject encoded traversal segments in pagination links.
- Ignore local browser artifacts and include examples in lint/format checks.
- Preserve OAuthFlowError's positional and keyword exception constructor.
- Use SPDX license metadata supported by current build tools.

## [2.1.6] - 2026-09-21

### Added
- Quality pipeline (`.github/workflows/ci.yml`): 4 jobs — Ruff check + format,
  pytest matrix `3.10–3.14`, mypy type check, Bandit + pip-audit security scan.
- PyPI classifiers for Python `3.11–3.14`, MIT license, and typing.

### Fixed
- 27 Ruff violations (moderate set `E,F,I,UP,B,SIM`, line-length 88): E501
  reflows, SIM105 `contextlib.suppress`, B011 `pytest.raises`.
- 2 Bandit false positives suppressed with justification: `B311` retry
  jitter, `B105` public OAuth endpoint.

### Changed
- `pytest` now enforces coverage gate `>=85%` (370 tests, 86.94%).
- `mypy` runs on `hakiapi` (`warn_return_any=false` for `Any`-returning
  request helpers).
- Dev extra now includes `pytest-cov`, `mypy`, `bandit[toml]`, `pip-audit`.

## [2.1.5] - 2026-09-01

### Changed
- Renamed `hakiapi.core.governer` (typo) to `hakiapi.core.governor`.
  Old path still works via `DeprecationWarning` shim.

[2.1.6]: https://github.com/Gugilla-Aakash/hakiapi/compare/v2.1.5...v2.1.6
[2.1.5]: https://github.com/Gugilla-Aakash/hakiapi/releases/tag/v2.1.5
