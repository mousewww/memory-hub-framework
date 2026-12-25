#!/usr/bin/env python3
"""Unified run-id observability across MCP, coordinator, critic and growth."""
from __future__ import annotations

import contextlib
import contextvars
import json
import time
import uuid

from memory_hub import hub_config
from memory_hub.core import hub_errors

SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    ms REAL,
    at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ops_run ON ops_events(run_id, at);
CREATE INDEX IF NOT EXISTS idx_ops_at ON ops_events(at DESC);
"""

_ctx = contextvars.ContextVar("mh_run", default=("", ""))


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def current_run_id() -> tuple[str, str]:
    return _ctx.get()


@contextlib.contextmanager
def run_context(run_id: str | None = None, stage: str = ""):
    rid = run_id or new_run_id()
    token = _ctx.set((rid, stage))
    try:
        yield rid
    finally:
        _ctx.reset(token)


def ensure_schema(db, commit: bool = False) -> None:
    db.executescript(SCHEMA)
    if commit:
        db.commit()


def emit(db, stage: str, event: str, detail=None, *, run_id: str | None = None,
         ms: float | None = None) -> None:
    """Best-effort structured event; never breaks the caller."""
    if not hub_config.OBS_ENABLED:
        return
    try:
        ensure_schema(db)
        rid = run_id or current_run_id()[0]
        text = detail if isinstance(detail, str) else json.dumps(detail or {}, ensure_ascii=False, default=str)
        db.execute(
            "insert into ops_events(run_id,stage,event,detail,ms,at) values(?,?,?,?,?,?)",
            (rid, stage, event, text[:1000], ms, time.time()),
        )
        db.commit()
    except Exception as e:
        hub_errors.warn("obs.emit", e)


def recent(db, limit: int = 30, run_id: str | None = None) -> list[dict]:
    try:
        ensure_schema(db)
        if run_id:
            rows = db.execute(
                "select run_id,stage,event,detail,ms,at from ops_events where run_id=? order by id desc limit ?",
                (run_id, limit),
            ).fetchall()
        else:
            rows = db.execute(
                "select run_id,stage,event,detail,ms,at from ops_events order by id desc limit ?", (limit,)
            ).fetchall()
        return [{"run_id": r[0], "stage": r[1], "event": r[2],
                 "detail": r[3], "ms": r[4], "at": r[5]} for r in rows]
    except Exception:
        return []
