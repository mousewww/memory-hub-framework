#!/usr/bin/env python3
"""Single-owner task coordinator for Memory Hub managers A/B/C.

Goal: correctness over throughput. At most one manager holds the batch lease at
a time (serialized across processes and both ends), with heartbeat/TTL recovery
for crashed runs, idempotent trigger consumption and an audit trail.

Stages: ingest -> distill (A) -> profile/critic (B/C) -> review (human)
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import time
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors

SCHEMA = """
CREATE TABLE IF NOT EXISTS coord_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stage TEXT NOT NULL,
    event TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_coord_at ON coord_events(at DESC);
"""


class LeaseBusy(RuntimeError):
    """Another manager currently holds the lease."""


def _lock_path() -> Path:
    return hub_config.COORD_LOCK


def _owner_path() -> Path:
    return hub_config.COORD_OWNER


def ensure_schema(db, commit: bool = False) -> None:
    db.executescript(SCHEMA)
    if commit:
        db.commit()


def _log(stage: str, event: str, owner: str = "", detail: str = "") -> None:
    try:
        from memory_hub.core.hub_core import open_db
        from contextlib import closing

        with closing(open_db(hub_config.DB_PATH)) as db:
            ensure_schema(db)
            db.execute(
                "insert into coord_events(stage,event,owner,detail,at) values(?,?,?,?,?)",
                (stage, event, owner or "", (detail or "")[:500], time.time()),
            )
            db.commit()
    except Exception as e:
        hub_errors.warn("coord.log", e)


def _read_owner() -> dict | None:
    try:
        obj = json.loads(_owner_path().read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _write_owner(rec: dict) -> None:
    _owner_path().parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(_owner_path()) + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, _owner_path())


def _clear_owner(owner: str | None = None) -> None:
    """Only release our own lease; never remove a successor's owner marker."""
    if owner is not None:
        cur = _read_owner()
        if not cur or cur.get("owner") != owner:
            return
    _owner_path().unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel = ctypes.windll.kernel32
            handle = kernel.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            code = ctypes.c_ulong()
            ok = kernel.GetExitCodeProcess(handle, ctypes.byref(code))
            kernel.CloseHandle(handle)
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _stale(rec: dict) -> bool:
    if time.time() > float(rec.get("expires_at") or 0):
        return True
    hb = float(rec.get("heartbeat_at") or 0)
    if hb and time.time() - hb > 900:
        return True
    return not _pid_alive(int(rec.get("pid") or 0))


def active_owner() -> dict | None:
    """Return current owner if alive and unexpired, else None."""
    rec = _read_owner()
    if rec and not _stale(rec):
        return rec
    return None


class Lease:
    """Handle returned by batch_lease for heartbeat and metadata."""

    def __init__(self, rec: dict):
        self.rec = rec

    @property
    def stage(self) -> str:
        return self.rec.get("stage", "")

    @property
    def owner(self) -> str:
        return self.rec.get("owner", "")

    def heartbeat(self, ttl_s: int = 3600) -> None:
        rec = _read_owner()
        if not rec or rec.get("owner") != self.owner:
            return
        rec["heartbeat_at"] = time.time()
        rec["expires_at"] = time.time() + ttl_s
        _write_owner(rec)


@contextlib.contextmanager
def batch_lease(stage: str, ttl_s: int = 3600, owner: str | None = None):
    """Acquire the single global manager lease; never waits, never overlaps."""
    who = owner or f"{socket.gethostname()}:{os.getpid()}"
    try:
        lock = hub_config.file_lock(_lock_path(), blocking=False)
        lock.__enter__()
    except BlockingIOError:
        raise LeaseBusy(f"busy: {active_owner()}") from None

    try:
        current = _read_owner()
        if current and not _stale(current):
            raise LeaseBusy(f"busy: {current}")
        if current:
            _log(stage, "stale_recovered", who, json.dumps(current, ensure_ascii=False))
        rec = {
            "owner": who, "pid": os.getpid(), "stage": stage,
            "started_at": time.time(), "heartbeat_at": time.time(),
            "expires_at": time.time() + ttl_s,
        }
        _write_owner(rec)
        _log(stage, "acquired", who)
        from memory_hub.managers import hub_obs
        from memory_hub.core.hub_core import open_db
        from contextlib import closing

        with hub_obs.run_context(hub_obs.new_run_id(), stage) as rid, \
             closing(open_db(hub_config.DB_PATH)) as obs_db:
            hub_obs.emit(obs_db, stage, "lease_acquired", {"owner": who}, run_id=rid)
            try:
                yield Lease(rec)
            finally:
                _clear_owner(who)
                _log(stage, "released", who)
                hub_obs.emit(obs_db, stage, "lease_released", {"owner": who}, run_id=rid)
    finally:
        lock.__exit__(None, None, None)


def should_run(stage: str) -> bool:
    """True if no conflicting manager is active (or the same stage holds the lease)."""
    cur = active_owner()
    return cur is None or cur.get("stage") == stage


def consume_trigger() -> dict | None:
    """Consume the ingest trigger once, under the coordinator lock."""
    from memory_hub.managers import hub_wake

    try:
        lock = hub_config.file_lock(_lock_path(), blocking=False)
        lock.__enter__()
    except BlockingIOError:
        return None
    try:
        rec = hub_wake.consume()
        if rec:
            _log("ingest", "trigger_consumed", "", json.dumps(rec, ensure_ascii=False))
        return rec
    finally:
        lock.__exit__(None, None, None)


def recent_events(limit: int = 30) -> list[dict]:
    try:
        from memory_hub.core.hub_core import open_db
        from contextlib import closing

        with closing(open_db(hub_config.DB_PATH)) as db:
            ensure_schema(db)
            return [dict(r) for r in db.execute(
                "select stage,event,owner,detail,at from coord_events order by id desc limit ?", (limit,)
            )]
    except Exception:
        return []
