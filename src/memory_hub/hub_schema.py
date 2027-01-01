#!/usr/bin/env python3
"""Single additive schema bootstrap and version tracker for Memory Hub.

Collects the declarative schemas from the modules, runs idempotent dynamic
ensure_* helpers, and records SCHEMA_VERSION in schema_meta. Never drops or
rewrites existing tables/rows, so pointing the framework at an existing
production DB is safe and reversible.
"""
from __future__ import annotations

import importlib
import time

from memory_hub import hub_config
from memory_hub.core import hub_errors

SCHEMA_VERSION = 2

# (module, attribute) pairs of CREATE TABLE IF NOT EXISTS scripts
DECLARATIONS = [
    ("memory_hub.core.hub_core", "SCHEMA"),
    ("memory_hub.core.hub_ingest", "SCHEMA"),
    ("memory_hub.core.provenance", "SCHEMA"),
    ("memory_hub.core.hub_feedback", "SCHEMA"),
    ("memory_hub.managers.hub_review", "SCHEMA"),
    ("memory_hub.managers.hub_profile", "SCHEMA"),
    ("memory_hub.managers.hub_critic", "SCHEMA"),
    ("memory_hub.managers.hub_growth", "SCHEMA"),
    ("memory_hub.managers.hub_coord", "SCHEMA"),
    ("memory_hub.managers.hub_obs", "SCHEMA"),
    ("memory_hub.llm.budget", "SCHEMA"),
    ("memory_hub.pipeline.state_maint", "OPS_SCHEMA"),
    ("memory_hub.core.memory_tree", "LEAF_SUMMARY_SCHEMA"),
    ("memory_hub.core.embed_index", "SCHEMA"),
    ("memory_hub.core.embed_index", "_QEMB_SCHEMA"),
]


def current_version(db) -> int:
    try:
        row = db.execute("select value from schema_meta where key='version'").fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def ensure_schema(db, *, commit: bool = True) -> dict:
    before = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
    prev_version = current_version(db)

    failures = []
    for mod_name, attr in DECLARATIONS:
        try:
            mod = importlib.import_module(mod_name)
            sql = getattr(mod, attr, "")
            if sql:
                db.executescript(sql)
        except Exception as exc:
            failures.append(f"{mod_name}.{attr}: {type(exc).__name__}: {str(exc)[:200]}")
    if failures:
        raise RuntimeError("schema bootstrap failed: " + "; ".join(failures))

    # Dynamic schema builders (additive columns/indexes only)
    for mod_name, func_name in (
        ("memory_hub.events.event_build", "ensure_event_schema"),
        ("memory_hub.core.hub_noise", "ensure_noise_columns"),
        ("memory_hub.core.provenance", "ensure_schema"),
        ("memory_hub.core.hub_core", "ensure_l0_history"),
        ("memory_hub.managers.hub_critic", "ensure_schema"),
        ("memory_hub.core.hub_feedback", "ensure_schema"),
        ("memory_hub.managers.hub_review", "ensure_schema"),
        ("memory_hub.pipeline.state_maint", "ensure_ops_schema"),
    ):
        try:
            mod = importlib.import_module(mod_name)
            fn = getattr(mod, func_name, None)
            if fn:
                fn(db)
        except Exception as e:
            hub_errors.alert(f"schema.dynamic.{mod_name}.{func_name}", e)
            failures.append(f"{mod_name}.{func_name}: {type(e).__name__}: {str(e)[:200]}")

    try:
        from memory_hub.pipeline import reextract

        db.executescript(reextract.STATE_SQL)
    except Exception as e:
        hub_errors.alert("schema.state_sql", e)
        failures.append(f"reextract.STATE_SQL: {type(e).__name__}: {str(e)[:200]}")
    if failures:
        raise RuntimeError("schema bootstrap failed: " + "; ".join(failures))

    db.executescript(
        "CREATE TABLE IF NOT EXISTS schema_meta("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL);"
    )
    db.execute(
        "insert into schema_meta(key,value,updated_at) values('version',?,?) "
        "on conflict(key) do update set value=excluded.value, updated_at=excluded.updated_at",
        (str(SCHEMA_VERSION), time.time()),
    )
    after = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
    if commit:
        db.commit()
    return {
        "version": SCHEMA_VERSION,
        "previous_version": prev_version,
        "tables": len(after),
        "new_tables": sorted(after - before),
        "db": str(hub_config.DB_PATH),
    }
