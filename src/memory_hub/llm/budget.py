#!/usr/bin/env python3
"""Optional per-role LLM call budget (prevents one role burning all quota)."""
from __future__ import annotations

import time
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors

SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_usage (
    day TEXT NOT NULL,
    role TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    calls INTEGER NOT NULL DEFAULT 0,
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    at REAL NOT NULL,
    PRIMARY KEY (day, role, model)
);
"""


def ensure_schema(db, commit: bool = False) -> None:
    db.executescript(SCHEMA)
    if commit:
        db.commit()


def role_limit(role: str) -> int:
    """Configured daily call cap for a role; 0 means unlimited."""
    from memory_hub import hub_config as cfg

    key = f"MEMORY_HUB_LLM_BUDGET_{role.upper().replace('-', '_')}"
    raw = cfg.env(key, "0")
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def used_today(db, role: str) -> int:
    day = time.strftime("%Y-%m-%d")
    try:
        ensure_schema(db)
        row = db.execute(
            "select coalesce(sum(calls),0) from llm_usage where day=? and role=?", (day, role)
        ).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def allow(db, role: str) -> bool:
    limit = role_limit(role)
    return limit == 0 or used_today(db, role) < limit


def record(db, role: str, model: str = "", prompt_chars: int = 0) -> None:
    day = time.strftime("%Y-%m-%d")
    try:
        ensure_schema(db)
        db.execute(
            "insert into llm_usage(day,role,model,calls,prompt_chars,at) values(?,?,?,1,?,?) "
            "on conflict(day,role,model) do update set calls=calls+1, prompt_chars=prompt_chars+excluded.prompt_chars, at=excluded.at",
            (day, role, model or "", int(prompt_chars or 0), time.time()),
        )
        db.commit()
    except Exception as e:
        hub_errors.warn("budget.record", e)


def usage_report(db) -> dict:
    try:
        ensure_schema(db)
        day = time.strftime("%Y-%m-%d")
        rows = db.execute(
            "select role,model,calls,prompt_chars from llm_usage where day=? order by role", (day,)
        ).fetchall()
        return {"day": day, "roles": [
            {"role": r[0], "model": r[1], "calls": r[2], "prompt_chars": r[3],
             "limit": role_limit(r[0])} for r in rows]}
    except Exception:
        return {"day": time.strftime("%Y-%m-%d"), "roles": []}
