#!/usr/bin/env python3
"""Lightweight ingest hook: mark pending work and wake the batch runner.

Sync and snapshot receivers must stay fast and must never launch an LLM
pipeline inline. They only drop a small trigger file here; the wake mechanism
starts a bounded auto-ops batch (which opens and closes the on-demand
opencode host by itself).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors


def _lock_path() -> Path:
    return Path(str(hub_config.INGEST_TRIGGER) + ".lock")


def mark_pending(reason: str = "ingest", count: int = 0) -> dict:
    """Atomically write the 'work arrived' marker, propagating failures to on_ingest."""
    rec = {"at": time.time(), "reason": reason, "count": int(count or 0)}
    try:
        with hub_config.file_lock(_lock_path()):
            hub_config.INGEST_TRIGGER.parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(str(hub_config.INGEST_TRIGGER) + ".tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, hub_config.INGEST_TRIGGER)
    except Exception as e:
        hub_errors.alert("wake.mark_pending", e)
        raise
    return rec


def pending() -> dict | None:
    try:
        data = json.loads(hub_config.INGEST_TRIGGER.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def consume(*, expected: dict | None = None) -> dict | None:
    """Read and clear the marker under lock."""
    try:
        with hub_config.file_lock(_lock_path()):
            rec = pending()
            if expected is not None and rec != expected:
                return None
            hub_config.INGEST_TRIGGER.unlink(missing_ok=True)
            return rec
    except Exception:
        return None


def _detached_runner() -> bool:
    cmd = hub_config.cli_cmd("auto")
    try:
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(cmd, cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=flags, close_fds=True)
        else:
            subprocess.Popen(cmd, cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
        return True
    except Exception:
        return False


def wake_runner() -> bool:
    """Ask the scheduled batch runner to start now; never blocks on LLM work."""
    try:
        from memory_hub.managers import hub_coord
        if hub_coord.active_owner() is not None:
            hub_coord._log("wake", "skipped_active", "", "trigger kept for next run")
            return False
    except Exception as e:
        hub_errors.warn("wake.coord_check", e)
    try:
        if not hub_config.is_windows() and shutil.which("systemctl"):
            for unit in ("memory-hub-wake.service", "memory-hub-v21-auto.service"):
                try:
                    r = subprocess.run(
                        ["systemctl", "start", unit],
                        capture_output=True, text=True, timeout=10,
                    )
                    if r.returncode == 0:
                        return True
                except Exception:
                    continue
        if hub_config.is_windows() and shutil.which("schtasks"):
            r = subprocess.run(
                ["schtasks", "/Run", "/TN", "MemoryHub-Auto"],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode == 0:
                return True
    except Exception as e:
        hub_errors.warn("wake.scheduler_start", e)
    return _detached_runner()


def on_ingest(stats=None, reason: str = "ingest") -> bool:
    """Call from sync/receiver after a successful batch. Best-effort, non-blocking."""
    try:
        count = 0
        if isinstance(stats, dict):
            count = sum(v for v in stats.values() if isinstance(v, int) and not isinstance(v, bool))
        elif stats:
            count = int(getattr(stats, "total", 0) or 0)
        mark_pending(reason=reason, count=count)
        return wake_runner()
    except Exception:
        return False
