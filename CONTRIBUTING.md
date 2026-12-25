# Contributing

Thanks for helping improve Memory Hub Framework.

## Development setup

Python 3.10+ is the only runtime requirement (standard library only).

```bash
git clone <your-fork-url>
cd memory-hub-framework
cp .env.example .env
python mh.py --init
python -m unittest discover -s tests -v
```

No database, credentials or personal memory content should ever be committed.

## Project layout

- `src/memory_hub/` — Python package (config, schema, engine, MCP, CLI, pipeline, adapters)
- `tests/` — offline unit/regression tests using throw-away SQLite databases
- `docs/` — architecture, business and runtime diagrams (Mermaid)
- `deploy/` — systemd units, Windows Task Scheduler and optional CLI agent templates
- `examples/` — client configuration snippets

## Guidelines

1. **Never weaken fact grounding**: user-only attribution, verbatim quote checks and time semantics are core invariants. Changes to them require explicit tests.
2. **All machine-specific values go through `hub_config`** (env / `.env`), never hardcoded paths or tokens.
3. **Schema changes are additive**: update `hub_schema.SCHEMA_VERSION`, add a migration note in `CHANGELOG.md`, and never drop or rewrite existing rows.
4. **Add tests with each change**; keep them offline and deterministic (mock HTTP/subprocess, temp SQLite).
5. **No personal content in code, prompts, fixtures or examples** — use synthetic samples only.
6. Keep commits focused; describe why, not just what.
7. **Style contract**: lines ≤160 chars, no `except Exception: pass` outside `core/hub_errors.py` (use `hub_errors.warn` for best-effort paths and `hub_errors.alert` + propagate for critical ones), and type annotations on new or modified functions (Python 3.10+ union syntax). Legacy modules are being converged incrementally; do not reformat unrelated code in a change.

## Before opening a PR

```bash
python -m unittest discover -s tests -v
python -m compileall -q src tests
git status --short   # confirm no *.db, .env or key files
```
