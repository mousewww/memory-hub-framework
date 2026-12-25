#!/usr/bin/env bash
# Install Memory Hub systemd units with a configurable project root.
# Usage: sudo ROOT=/opt/memory-hub-framework ./install.sh
set -euo pipefail
ROOT="${ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
if [ ! -f "$ROOT/.env" ]; then
  echo "Create $ROOT/.env from .env.example first" >&2
  exit 1
fi
for f in "$(dirname "$0")"/units/*; do
  sed "s|@MEMORY_HUB_ROOT@|$ROOT|g" "$f" > "/etc/systemd/system/$(basename "$f")"
done
python3 "$ROOT/mh.py" migrate
systemctl daemon-reload
systemctl enable --now memory-hub.service
for t in memory-hub-sync.timer memory-hub-tree.timer memory-hub-embed.timer \
         memory-hub-health.timer memory-hub-backup.timer memory-hub-v21-auto.timer; do
  systemctl enable --now "$t"
done
systemctl enable --now memory-hub-wake.path
echo "Installed Memory Hub units with ROOT=$ROOT"
