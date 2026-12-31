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
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors
DB = hub_config.DB_PATH
_DEFAULT_DB = DB
BACKUP_DIR = hub_config.BACKUP_DAILY_DIR
ALERT_LOG = hub_config.ALERT_LOG
_DEFAULT_ALERT_LOG = ALERT_LOG
AUTO_OPS_STATE = hub_config.PROFILES_DIR / "v21_auto_ops_state.json"
_DEFAULT_AUTO_OPS_STATE = AUTO_OPS_STATE
MAX_BACKUP_AGE_H = 26
MIN_FREE_GB = 2
ZERO_PROGRESS_ALERT_RUNS = 2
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


def _auto_ops_state_path(state_path: Path | None = None) -> Path:
    if state_path is not None:
        return Path(state_path)
    if Path(AUTO_OPS_STATE) != Path(_DEFAULT_AUTO_OPS_STATE):
        return Path(AUTO_OPS_STATE)
    return hub_config.PROFILES_DIR / "v21_auto_ops_state.json"


def _db_path() -> Path:
    if Path(DB) != Path(_DEFAULT_DB):
        return Path(DB)
    return Path(hub_config.DB_PATH)


def _db_has_backlog() -> bool:
    path = _db_path()
    if not path.is_file():
        return False
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        family = hub_config.model_family_sql("d.model")
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            row = db.execute(
                "select count(*) from conversations c left join l2_digests d on d.conversation_id=c.id "
                "where c.source<>'manual' and coalesce(d.model,'')<>'manual' and ("
                "d.conversation_id is null or d.distill_mode='stale' "
                f"or not (d.distill_mode='llm' and {family}) or d.source_hash<>c.content_hash)"
            ).fetchone()
            if row and int(row[0] or 0) > 0:
                return True
            event_row = db.execute(
                "select count(*) from conversations c left join event_conv_state s on s.cid=c.id "
                "where c.source<>'manual' and c.msg_count>0 "
                "and (s.cid is null or s.content_hash<>c.content_hash)"
            ).fetchone()
            return bool(event_row and int(event_row[0] or 0) > 0)
    except (sqlite3.Error, OSError):
        return False


def check_backlog(state_path: Path | None = None) -> None:
    """Report backlog that keeps surviving consecutive zero-progress auto-ops runs."""
    path = _auto_ops_state_path(state_path)
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        hub_errors.warn("health.auto_ops_state", exc)
        return
    if not isinstance(data, dict):
        return
    if data.get("maintenance_error"):
        raise RuntimeError("state or review maintenance failed, see local run summary")
    pending = 0
    for key in ("l2_pending_after", "event_pending_after"):
        try:
            pending += int(data.get(key) or 0)
        except (TypeError, ValueError):
            pending += 0
    explicit = any(k in data for k in ("backlog_remaining", "l2_pending_after", "event_pending_after",
                                       "status", "zero_progress"))
    if explicit:
        backlog = (bool(data.get("backlog_remaining")) or data.get("status") == "no_progress"
                   or data.get("zero_progress") is True or pending > 0)
    else:
        backlog = _db_has_backlog()
    streak = 0
    for key in ("consecutive_zero_progress", "zero_progress_streak", "no_progress_streak"):
        try:
            streak = max(streak, int(data.get(key) or 0))
        except (TypeError, ValueError):
            streak = max(streak, 0)
    if data.get("zero_progress") is True and streak == 0:
        streak = 1
    if backlog and streak >= ZERO_PROGRESS_ALERT_RUNS:
        raise RuntimeError(
            "backlog remains with %d consecutive zero-progress runs (l2=%s, events=%s)"
            % (streak, data.get("l2_pending_after"), data.get("event_pending_after")))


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


def _alert_log_path() -> Path:
    if Path(ALERT_LOG) != Path(_DEFAULT_ALERT_LOG):
        return Path(ALERT_LOG)
    return Path(hub_config.ALERT_LOG)


def main() -> int:
    env = load_env()
    failures = []
    for name, fn in [("api", lambda: check_api(env)), ("backup", check_backup),
                     ("disk", check_disk), ("units", check_units), ("backlog", check_backlog)]:
        try:
            fn()
        except Exception as e:
            failures.append(f"{name}: {e}")
    if not failures:
        print(json.dumps({"ok": True, "ts": int(time.time())}))
        return 0
    msg = "Memory Hub 异常: " + "; ".join(failures)
    alert_log = _alert_log_path()
    with alert_log.open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    alert_log.chmod(0o600)
    print(msg, file=sys.stderr)
    print(json.dumps({"ok": False, "failures": failures, "notify": notify(msg)}, ensure_ascii=False))
    return 1


if __name__ == "__main__":
    sys.exit(main())
