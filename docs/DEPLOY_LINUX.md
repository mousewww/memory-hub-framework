# Linux Deployment (systemd)

Runs as a normal user service or system service on any Linux distro with
Python 3.10+ and systemd. No database server, Node.js, or third-party packages
are required (unless you choose the opencode CLI model backend).

## 1. Install

```bash
sudo mkdir -p /opt/memory-hub-framework
sudo chown "$USER":"$USER" /opt/memory-hub-framework
cd /opt/memory-hub-framework

# Clone or copy the repository here, then:
cp .env.example .env
chmod 600 .env
python3 mh.py --init
```

Edit `.env` to configure your model backend and server token:

```ini
MEMORY_HUB_HOST=127.0.0.1
MEMORY_HUB_PORT=8765
MEMORY_HUB_TOKEN=<generate with: python3 -c "import secrets;print(secrets.token_urlsafe(32))">
```

Model backend choices (see `examples/local-llm.env.example`):

| Backend | `.env` settings |
|---|---|
| Local model (Ollama / vLLM) | `MEMORY_HUB_LLM_BACKEND=api`, `MEMORY_LLM_BASE=http://127.0.0.1:11434/v1`, `MEMORY_LLM_KEY=ollama`, `MEMORY_LLM_MODEL=<local-model>` |
| Your own OpenAI-compatible API | same, with your endpoint/key/model |
| opencode CLI | `MEMORY_HUB_LLM_BACKEND=opencode`, `MEMORY_HUB_MODEL=<model configured in opencode>` |

Only expose `MEMORY_HUB_HOST=0.0.0.0` behind TLS/firewall with a strong token.

## 2. Additive schema bootstrap

```bash
python3 mh.py migrate
```

Creates missing tables and records `schema_meta.version`. Existing rows are
never dropped or rewritten.

## 3. Install systemd units

```bash
sudo ROOT=/opt/memory-hub-framework ./deploy/systemd/install.sh
```

This substitutes `@MEMORY_HUB_ROOT@` in `deploy/systemd/units/*`, enables
`memory-hub.service`, all timers (sync 10m / tree 10m / embed 30m / health 30m /
backup daily / auto 3h), and `memory-hub-wake.path` (wakes maintenance when a
new ingest trigger appears).

> Note: the default data directory is `$ROOT/data`. If you override
> `MEMORY_HUB_DATA`, update `PathExists=` in the installed
> `memory-hub-wake.path` accordingly. Avoid old `ProtectHome=tmpfs` drop-ins
> pointing at a different root.

## 4. Verify

```bash
systemctl status memory-hub.service
systemctl list-timers 'memory-hub*'
curl -s -H "Authorization: Bearer $MEMORY_HUB_TOKEN" http://127.0.0.1:8765/health
python3 mh.py review --collect
python3 mh.py growth
python3 mh.py backup-check
```

## 5. Daily operations

```bash
python3 mh.py review                       # human confirmation queue
python3 mh.py review --answer 1 confirm          # apply a decision (or reject/expire)
python3 mh.py critic                       # manager C re-verification
python3 mh.py profile                      # core_profile + time-windowed recent_focus
python3 mh.py backup-prune                 # dry-run; add --apply to delete
python3 mh.py secret-scan                  # credential pattern summary
```

## 6. Stop / uninstall

```bash
sudo systemctl disable --now memory-hub.service memory-hub-wake.path \
  memory-hub-sync.timer memory-hub-tree.timer memory-hub-embed.timer \
  memory-hub-health.timer memory-hub-backup.timer memory-hub-v21-auto.timer
sudo rm -f /etc/systemd/system/memory-hub*.service \
           /etc/systemd/system/memory-hub*.timer \
           /etc/systemd/system/memory-hub-wake.path
sudo systemctl daemon-reload
```

The SQLite database lives in `$ROOT/data` (or `MEMORY_HUB_DATA`); remove it
only after taking a backup.
