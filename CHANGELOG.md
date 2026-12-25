# Changelog

All notable changes to this project are documented here. Versions follow
[Semantic Versioning](https://semver.org/): `0.x` means schemas and MCP tool
contracts may still evolve; migration notes are provided for schema bumps.

## [0.1.0] - 2026-12-25

First open-source-ready release of the framework (no user content or credentials included).

### Added
- Portable core: `hub_config` (env/.env driven paths, OS-adaptive file locks, scheduler, memory/process probes), `hub_schema` (single additive schema bootstrap with `SCHEMA_VERSION`).
- Layered memory engine: SQLite L0-L3, event index with verbatim quote / user-only / time grounding checks, pyramid, feedback rules, aliases, noise filtering, optional vector channel.
- MCP server (17 tools) + stdlib HTTP server with Bearer auth; `memory_profile`, `memory_recall`, `memory_events`, `memory_review`, `memory_finance_snapshot`, `finance_record`, etc.
- Manager A/B/C: impact grading (`trivial / recent_focus / core_profile`), two-layer profile (`core_profile` + time-windowed `recent_focus`), read-only critic Agent escalation, human confirmation queue and unified write-back.
- Zero-effort growth layer: implicit signals from logs and natural user corrections, regression eval set, weekly digest, auto-expiring reviews.
- Single-owner task coordinator (`hub_coord`) with lease/heartbeat/stale recovery and audit trail.
- On-demand LLM host (`llm_session`) plus direct API backend with stable `x-opencode-session`; opencode CLI kept as fallback.
- Optional read-only finance bridge and structured idempotent ledger write bridge (both disabled by default).
- Deployment adapters: systemd + Windows Task Scheduler, reversible cloud cutover script, backup pruning with dry-run and manifest.
- 107 offline unit/regression tests, architecture/business/runtime diagrams (SVG/HTML/Mermaid).

### Notes
- Ships no user data, database, API keys or personal vocabulary.
