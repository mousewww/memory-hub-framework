# Memory Hub Framework

[中文文档](README.zh.md)

A **portable, zero-runtime-dependency** personal memory hub framework. It stores
L0 profile / L1 topics / L2 digests / L3 raw messages and a structured event
ledger in a single SQLite file, serves them over HTTP + MCP, and lets you plug
in **your own** model backend (an OpenAI-compatible API by default, a local
model, or the optional opencode CLI adapter).

The same codebase runs on Windows desktops and Linux servers. This repository
ships **no user content, credentials, or personal vocabulary**.

- Pure Python standard library (≥ 3.10); Windows / Linux parity
- Fact integrity: verbatim quote checks, `user-only` attribution, three-layer
  time semantics, AI analysis never written as user fact
- Layered memory + event ledger + pyramid navigation + retrieval feedback +
  dual-provenance endorsements + human confirmation write-back
- Three managers, two profile layers, zero-effort growth, single-owner lease,
  unified `run_id` observability
- 15 core MCP tools (+2 optional finance-bridge tools when enabled), subject to
  configuration and relay permissions · offline unit & regression tests · MIT license

## 5-minute Quickstart

```bash
git clone <your-repo-url> memory-hub-framework
cd memory-hub-framework
python examples/quickstart.py        # offline demo: ingest → impact grade → MCP calls (no keys needed)
python mh.py --init                  # create data/ and show resolved config
cp .env.example .env                 # configure your own model, port and token
python mh.py serve                   # HTTP + MCP on 127.0.0.1:8765
python -m unittest discover -s tests -v
```

Install as a command: `pip install --no-deps -e .` → `memory-hub --help`.

### Run with Docker Compose

```bash
cp .env.example .env           # set MEMORY_HUB_TOKEN and your model endpoint/key
docker compose up -d           # HTTP + MCP on 127.0.0.1:8765, data persisted in ./data
curl -H "Authorization: Bearer $MEMORY_HUB_TOKEN" http://127.0.0.1:8765/health
```

## Documentation

| Topic | Link |
|---|---|
| Features & configuration (model backends, managers, growth, coordination, finance bridge, MCP) | [docs/FEATURES.md](docs/FEATURES.md) |
| Architecture & module boundaries | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Business architecture diagram | [Mermaid](docs/business-architecture.mmd) |
| Runtime flow diagram | [Mermaid](docs/runtime-flow.mmd) |
| Code architecture diagram | [Mermaid](docs/architecture.mmd) |
| Deployment on Linux (systemd) | [docs/DEPLOY_LINUX.md](docs/DEPLOY_LINUX.md) |
| Deployment on Windows (Task Scheduler) | [deploy/windows/README.md](deploy/windows/README.md) |
| Config template / local LLM / MCP examples | [.env.example](.env.example) · [examples/](examples/) |
| Contributing / Security / Changelog | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md) |

## Package layout

```
mh.py                      thin CLI entry (systemd / direct run)
pyproject.toml             package metadata & memory-hub command
src/memory_hub/
  hub_config.py  hub_schema.py  cli.py    config, additive schema, CLI
  core/          SQLite L0-L3, ingest, retrieval, pyramid, vectors, feedback
  llm/           LLM adapters, on-demand host, role prompts, budget
  events/        event extraction & search
  server/        HTTP + MCP server, snapshot receivers
  managers/      profile grading, critic, review, write-back, growth, coordination, observability
  pipeline/      auto-ops, batch jobs, backups, health, reports
deploy/          systemd / windows / opencode templates
docs/  examples/  tests/
```

## License

MIT — see [LICENSE](LICENSE).
