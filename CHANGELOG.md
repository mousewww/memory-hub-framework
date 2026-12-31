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
- Deployment adapters: systemd + Windows Task Scheduler, backup pruning with dry-run and manifest.
- Offline unit/regression tests and Mermaid architecture/business/runtime diagrams.

### Notes
- Ships no user data, database, API keys or personal vocabulary.

## [Unreleased]

### Changed (portability and default setup)
- Default `MEMORY_HUB_LLM_BACKEND` is now `api` (any OpenAI-compatible endpoint); the opencode CLI is an optional adapter configured explicitly.
- Finance bridge tools (`finance_record`, `memory_finance_snapshot`) moved out of the core catalog into `FINANCE_TOOLS`; they appear only when their respective env switches are enabled (15 core tools, +2 optional).
- Added `Dockerfile`, `docker-compose.yml` and `.dockerignore` for one-command startup (`docker compose up -d`), with data persisted under `./data`.

- The finance MCP tool now requires an operation ID, type and date. Preserve IDs across retries. See docs/FEATURES.md for units and the legacy Python fallback.
- Tool discovery follows configured finance capabilities and relay permissions. Historical memory never authorizes a ledger operation.
- Pending reviews prioritize unseen evidence and back off unchanged requests. Current reads separate conflicting records, historical summaries and pending changes.
- Auto runs preserve concurrent wake requests. Failed and stalled work returns a nonzero status. Check scheduler retry policies before upgrading.
- Back up the database and cursor files together before schema upgrades. Restore that matched backup with the previous application when rolling back.


### Added (event progress repair, schema version 2)
- Additive schema only: `event_index` gains stable `event_uid` plus `lifecycle` (`active` / `superseded` / `withdrawn`), `superseded_by`, `superseded_at`; `event_versions` keeps every published extraction version; `event_change_log` is an append-only trigger-backed change feed with a non-reused `seq`; `event_conv_state` gains `version_id`; `state_change_log` gains `evidence_event_uid`; `memory_states` gains `source_event_id` / `source_event_uid`.
- `event_store.build` now publishes atomically and never deletes prior rows: older versions are marked superseded/withdrawn and remain traceable by row id and `event_uid`. Any failed extraction chunk keeps the previous published version untouched and does not advance `event_conv_state` / `event_attempts`, so backlog retries (auto-ops/re-extract) pick the conversation up again automatically. Re-extracting identical evidence is idempotent (no duplicate rows, versions, state changes or confirmations).
- `state_maint` incremental progress now follows `event_change_log.seq` (`last_state_change_seq`) instead of the reusable `event_index.id` / global `last_state_event_id`; changes are validated against `event_uid` so an old reference can never silently resolve to a different event. Withdrawn or content-changed evidence closes derived current states, logs a `conflict` change and queues one deduplicated review item (`pending_confirmations.kind='conflict'`); late-arriving older conversations cannot override newer current states by insertion order.
- Migration for existing v1 databases: `python mh.py migrate` / `hub_schema.ensure_schema` only adds columns, tables, indexes and triggers; it does not rewrite historical rows, does not auto-apply state changes to old events, and preserves existing `last_state_event_id` / `event_conv_state` rows. On the first maintenance pass only legacy events after the old marker are seeded lazily into the change feed (no per-round full replay).

### Changed (governance pass, phase 3)
- Split `llm/hub_llm.py` (1079 → 399 lines) into `llm_prompts`, `llm_transcript`, `llm_checkpoint`, `llm_distill`, with `hub_llm` kept as the engine + facade so existing imports and monkeypatch points stay intact.
- Split `events/event_build.py` (882 → 26 lines) into `event_store` and `event_search` behind a thin facade; extracted `server/tools_catalog.py` from `mcp_server.py` (910 → 502 lines).
- All 70 source modules are now ≤600 lines; CI enforces the file-size guard and facade compatibility is covered by regression tests.

### Changed (governance pass, phase 2)
- Wrapped all remaining source lines to ≤160 chars (43 → 0), including TOOLS descriptions and dense legacy dicts, with tool catalog values verified unchanged.
- Documented the style contract (line length, error handling, type annotations for new/modified functions) in `CONTRIBUTING.md`; CI now enforces the line-length guard.

### Changed (governance pass, phase 0+1)
- Removed redundant `sys.path.insert` bootstraps and expanded multi-statement lines.
- Replaced 39 silent `except Exception: pass` handlers with tagged stderr warnings (`hub_errors.warn`) or durable `alerts.log` alerts plus explicit failure (`hub_errors.alert`), including confirmation writeback, critic apply, growth digest, and schema bootstrap.
- Fixed a real hidden import bug in `pipeline.auto_ops` (`import hub_profile, ...` → package imports) that had been masked by silent exception swallowing.
- CI now gates against new `except Exception: pass` handlers.

### Fixed (from external code review)
- `secret-scan` and `growth` CLI commands after package reorganization (`hub_config` import paths).
- Wheel now ships all 4 role prompt files under `memory_hub/llm/prompts/`; added the missing 3 role cards.
- `hub_ingest.migrate` string comparison (`is not` → `<>`).
- HTTP/stdio MCP error responses no longer echo raw exception text; CORS origin is opt-in via `MEMORY_HUB_CORS_ORIGIN`.
- MCP `initialize` negotiates protocol version; `serverInfo.version` unified with package version `0.1.0`.
- `hub_schema.ensure_schema` raises on critical DDL failure instead of silently writing `schema_meta.version`.
- Finance write bridge uses exact account matching and validates type/category/date.
- `MEMORY_HUB_ALLOWED_SOURCES` now controls `hub_ingest.ALLOWED`; coordinator only clears its own lease marker.
- Documentation consistency (tool counts, test counts, `review --answer`, Mermaid-only diagrams).
- CI now runs CLI smoke checks and verifies prompt files inside the built wheel.
