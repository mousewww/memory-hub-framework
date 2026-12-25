#!/usr/bin/env python3
"""Memory Hub health probe (stdlib only).

Checks the background service, the HTTP API, the freshness of the daily
backup, free disk space and failed systemd units. Exit code 0 means healthy.

On failure it appends to alerts.log, prints the reason to stderr (the journal
captures it) and, when MEMORY_HUB_ALERT_WEBHOOK is set (in the environment or
.env), pushes a short message: a Bark-style GET for api.day.app URLs, else a
POST with {"text": ...}.
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from memory_hub import hub_config
DB = hub_config.DB_PATH
BACKUP_DIR = hub_config.BACKUP_DAILY_DIR
ALERT_LOG = hub_config.ALERT_LOG
MAX_BACKUP_AGE_H = 26
MIN_FREE_GB = 2
UNITS = hub_config.SYSTEMD_UNITS


def load_env():
    env = {}
    p = hub_config.ENV_FILE
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def check_api(env):
    token = os.environ.get("MEMORY_HUB_TOKEN") or env.get("MEMORY_HUB_TOKEN", "")
    port = os.environ.get("MEMORY_HUB_PORT") or env.get("MEMORY_HUB_PORT", "8765")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/health",
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read(200000))
    if resp.status != 200 or not body.get("ok"):
        raise RuntimeError(f"api unhealthy: {resp.status}")


def check_backup():
    if not BACKUP_DIR.is_dir():
        raise RuntimeError("backup directory missing")
    files = sorted(BACKUP_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        raise RuntimeError("no daily backup found")
    age_h = (time.time() - files[0].stat().st_mtime) / 3600
    if age_h > MAX_BACKUP_AGE_H:
        raise RuntimeError(f"latest backup is {age_h:.1f}h old")


def check_disk():
    free_gb = shutil.disk_usage(hub_config.BASE_DIR).free / 1024 ** 3
    if free_gb < MIN_FREE_GB:
        raise RuntimeError(f"only {free_gb:.1f} GB free")


def check_units():
    if not hub_config.has_systemd() or not UNITS:
        return
    for unit in UNITS:
        out = subprocess.run(
            ["systemctl", "is-failed", unit], capture_output=True, text=True, timeout=10
        ).stdout.strip()
        if out == "failed":
            raise RuntimeError(f"{unit} is failed")


def notify(msg):
    url = os.environ.get("MEMORY_HUB_ALERT_WEBHOOK", "") or hub_config.ALERT_WEBHOOK
    if not url:
        return "no_webhook"
    try:
        if "api.day.app" in url:
            target = url.rstrip("/") + "/" + urllib.parse.quote(msg)
            urllib.request.urlopen(target, timeout=10).read(200)
        else:
            data = json.dumps({"text": msg}).encode()
            req = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"}, method="POST"
            )
            urllib.request.urlopen(req, timeout=10).read(200)
        return "sent"
    except Exception as e:  # notification failure must not mask the real alert
        return f"error:{type(e).__name__}"


def main() -> int:
    env = load_env()
    failures = []
    for name, fn in [("api", lambda: check_api(env)), ("backup", check_backup),
                     ("disk", check_disk), ("units", check_units)]:
        try:
            fn()
        except Exception as e:
            failures.append(f"{name}: {e}")
    if not failures:
        print(json.dumps({"ok": True, "ts": int(time.time())}))
        return 0
    msg = "Memory Hub 异常: " + "; ".join(failures)
    with ALERT_LOG.open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    ALERT_LOG.chmod(0o600)
    print(msg, file=sys.stderr)
    print(json.dumps({"ok": False, "failures": failures, "notify": notify(msg)}, ensure_ascii=False))
    return 1


if __name__ == "__main__":
    sys.exit(main())
