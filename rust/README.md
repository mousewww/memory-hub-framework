# Memory Hub Rust sidecar (P0)

Incremental Rust rewrite of IO-bound/CLI infrastructure. Rust binaries read the
same environment/`.env` configuration and the same SQLite database as the
Python implementation, and expose matching CLI output contracts.

## Workspace

- `hub-common` — configuration/path resolution mirroring `memory_hub.hub_config`
- `hub-cli` — the `hub-rs` binary

## Migrated commands (P0)

| `hub-rs` command | Python reference | Status |
|---|---|---|
| `hub-rs health` | `memory_hub.pipeline.health_check` | implemented, parity-tested |
| `hub-rs secret-scan [--db PATH]` | `memory_hub.pipeline.secret_scan` | implemented, parity-tested |

Use `MEMORY_HUB_IMPL=rust` to route `mh.py health` and `mh.py secret-scan` to
`hub-rs` when the binary exists (`rust/target/release/hub-rs` or
`rust/target/debug/hub-rs`, or `MEMORY_HUB_RUST_BIN`); otherwise the Python
implementation runs as before.

## Build and test

```bash
cargo build --manifest-path rust/Cargo.toml
cargo test --manifest-path rust/Cargo.toml
PYTHONPATH=src python -I -m unittest discover -s tests -p "test_rust_cli_parity.py" -v
```

The parity tests run the Python reference and `hub-rs` on identical temporary
SQLite databases / HTTP fixtures and compare JSON output and exit codes.

## Known P0 limitations

- `health` webhook delivery supports `http://` URLs only (no TLS yet).
- `health` API probe is a minimal HTTP/1.1 client for `http://127.0.0.1:<port>/health`.
- Next (P1): `sync-cc` / `sync` / `upload-cc` data-plane sidecar commands.
