"""Message-level authorship provenance for Claude Code (CC) inputs.

CC JSONL records may carry non-sensitive routing metadata (promptSource,
turnOrigin, entrypoint).  Those fields describe where an input came from:
human UI, an SDK/CLI agent instruction, a system notification, or an unknown
legacy/bridge path.  They are persisted next to raw messages without changing
the original text, id, timestamp or sequence.

Classification priority (deterministic):
    system > explicit human (non sdk-cli/sdk-ts) > programmatic > unknown

Only explicitly human CC user messages count as personal evidence.  Non-CC
sources keep their historical role-based behaviour.  Programmatic inputs are
kept as task memory, never rewritten into the user's own statement.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time

HUMAN_EXPLICIT = "human_explicit"
PROGRAMMATIC = "programmatic"
SYSTEM = "system"
UNKNOWN = "unknown"
ASSISTANT = "assistant"

VALID = (HUMAN_EXPLICIT, PROGRAMMATIC, SYSTEM, UNKNOWN, ASSISTANT)
_EMPTY = ("", "missing", "none", "null", "unknown", "n/a", "na")

_SYSTEM_TOKENS = {
    "system", "task_notification", "task-notification", "peer", "system_reminder",
    "system-reminder", "hook", "notification", "local_command",
}
_HUMAN_TOKENS = {"human", "user", "explicit_human", "manual"}
# Explicit machine signals.  SDK alone is not enough when entrypoint is an
# ambiguous bridge such as remote_mobile; those remain unknown.
_MACHINE_TOKENS = {
    "sdk", "sdk-cli", "sdk-ts", "sdk_cli", "sdk_ts", "agent", "automation",
    "programmatic", "api",
}
_CLI_ENTRYPOINTS = {"sdk-cli", "sdk-ts", "sdk_cli", "sdk_ts"}
_AMBIGUOUS_ENTRYPOINTS = {
    "remote_mobile", "remote-mobile", "mobile", "bridge", "remote", "phone",
}

_PROVENANCE_COLUMNS = (
    ("provenance", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("provenance_source", "TEXT NOT NULL DEFAULT ''"),
    ("prompt_source", "TEXT NOT NULL DEFAULT ''"),
    ("turn_origin", "TEXT NOT NULL DEFAULT ''"),
    ("entrypoint", "TEXT NOT NULL DEFAULT ''"),
    ("transport", "TEXT NOT NULL DEFAULT ''"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS message_provenance_audit (
    conversation_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    message_id INTEGER,
    body_sha256 TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL DEFAULT 'unknown',
    provenance_source TEXT NOT NULL DEFAULT '',
    prompt_source TEXT NOT NULL DEFAULT '',
    turn_origin TEXT NOT NULL DEFAULT '',
    entrypoint TEXT NOT NULL DEFAULT '',
    transport TEXT NOT NULL DEFAULT '',
    prev_json TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL DEFAULT 'metadata',
    verified_at REAL NOT NULL,
    restored_at REAL,
    PRIMARY KEY (conversation_id, external_id)
);
"""


def _clean(value) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if s.lower() in _EMPTY:
        return ""
    return s[:80]


def _norm(value) -> str:
    return _clean(value).lower().replace(" ", "_")


def _first(mapping: dict, names: tuple) -> str:
    for name in names:
        value = mapping.get(name)
        if _clean(value):
            return _clean(value)
    return ""


def metadata_from_record(record: dict) -> dict:
    """Extract non-sensitive routing fields from one raw CC JSONL record."""
    if not isinstance(record, dict):
        return {"prompt_source": "", "turn_origin": "", "entrypoint": "", "transport": ""}
    # Some exporters nest metadata under message/metadata; accept both without
    # reading or copying any message content.
    sources = [record]
    for key in ("metadata", "meta", "context"):
        sub = record.get(key)
        if isinstance(sub, dict):
            sources.append(sub)
    msg = record.get("message")
    if isinstance(msg, dict):
        for key in ("metadata", "meta"):
            sub = msg.get(key)
            if isinstance(sub, dict):
                sources.append(sub)
        sources.append(msg)
    merged = {}
    for src in reversed(sources):
        for k in ("promptSource", "prompt_source", "turnOrigin", "turn_origin",
                  "entrypoint", "transport", "source", "querySource", "userType"):
            if k in src and _clean(src.get(k)):
                merged[k] = src.get(k)
    ps = _first(merged, ("promptSource", "prompt_source"))
    to = _first(merged, ("turnOrigin", "turn_origin"))
    ep = _first(merged, ("entrypoint", "transport"))
    transport = _first(merged, ("transport", "entrypoint"))
    # Do not let a generic record 'source' field masquerade as provenance.
    return {"prompt_source": ps, "turn_origin": to, "entrypoint": ep, "transport": transport}


def classify_values(prompt_source="", turn_origin="", entrypoint="", transport="") -> str:
    ps, to, ep, tr = _norm(prompt_source), _norm(turn_origin), _norm(entrypoint), _norm(transport)
    eps = {x for x in (ep, tr) if x}
    if ps in _SYSTEM_TOKENS or to in _SYSTEM_TOKENS or any("task_notification" in x or "task-notification" in x for x in eps):
        return SYSTEM
    # Explicit human: turnOrigin (or promptSource) says human and the routing
    # is not an SDK CLI/TS entrypoint.
    if (to in _HUMAN_TOKENS or ps in _HUMAN_TOKENS) and not (eps & _CLI_ENTRYPOINTS):
        return HUMAN_EXPLICIT
    # Mobile/bridge paths are plausibly the owner; without explicit human
    # metadata they must stay uncertain, never auto-labelled machine.
    if eps & _AMBIGUOUS_ENTRYPOINTS:
        return UNKNOWN
    if eps & _CLI_ENTRYPOINTS or ps in (_MACHINE_TOKENS - {"sdk"}) or to in (_MACHINE_TOKENS - {"sdk"}):
        return PROGRAMMATIC
    if to == "sdk" and "claude-vscode" in eps:
        return PROGRAMMATIC
    return UNKNOWN


def normalize_metadata(meta) -> dict:
    """Normalize an incoming metadata dict to the persisted shape."""
    if not isinstance(meta, dict):
        meta = {}
    ps = _clean(meta.get("prompt_source", meta.get("promptSource", "")))
    to = _clean(meta.get("turn_origin", meta.get("turnOrigin", "")))
    ep = _clean(meta.get("entrypoint", ""))
    tr = _clean(meta.get("transport", "")) or ep
    # Derive on the receiver from routing evidence; never trust an asserted label.
    prov = classify_values(ps, to, ep, tr)
    return {
        "provenance": prov,
        "prompt_source": ps,
        "turn_origin": to,
        "entrypoint": ep,
        "transport": tr,
    }


def default_for(role: str, source: str, has_metadata: bool = False) -> dict:
    """Default provenance when no metadata is supplied for a new message."""
    if role == "assistant":
        return {"provenance": ASSISTANT, "provenance_source": "role_assistant",
                "prompt_source": "", "turn_origin": "", "entrypoint": "", "transport": ""}
    if source == "claude-code":
        return {"provenance": UNKNOWN, "provenance_source": "legacy_unknown" if not has_metadata else "metadata",
                "prompt_source": "", "turn_origin": "", "entrypoint": "", "transport": ""}
    return {"provenance": HUMAN_EXPLICIT, "provenance_source": "non_cc_role",
            "prompt_source": "", "turn_origin": "", "entrypoint": "", "transport": ""}


def _backfill_existing_provenance(db: sqlite3.Connection) -> None:
    """Initialize pre-existing rows when the provenance column is first added."""
    tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
    if "conversations" in tables:
        db.execute("update messages set provenance='assistant', provenance_source='role_assistant' "
                   "where role='assistant'")
        db.execute("update messages set provenance='human_explicit', provenance_source='non_cc_role' "
                   "where role='user' and conversation_id in "
                   "(select id from conversations where source<>'claude-code')")
        db.execute("update messages set provenance='unknown', provenance_source='legacy_unknown' "
                   "where role='user' and conversation_id in "
                   "(select id from conversations where source='claude-code')")
    else:
        db.execute("update messages set provenance='assistant', provenance_source='role_assistant' "
                   "where role='assistant'")


def ensure_schema(db: sqlite3.Connection) -> None:
    """Add provenance columns/audit table and initialize pre-existing rows once."""
    try:
        cols = {r[1] for r in db.execute("pragma table_info(messages)")}
        if cols:
            added_provenance = "provenance" not in cols
            for name, ddl in _PROVENANCE_COLUMNS:
                if name not in cols:
                    db.execute(f"alter table messages add column {name} {ddl}")
            if added_provenance:
                _backfill_existing_provenance(db)
            db.execute("create index if not exists idx_msg_prov on messages(provenance)")
            db.execute("create index if not exists idx_msg_conv_prov on messages(conversation_id, provenance)")
        for statement in SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
    except sqlite3.OperationalError:
        # Read-only/legacy DB: callers fall back to PRAGMA-aware queries.
        pass


def message_label(provenance: str) -> str:
    return {
        HUMAN_EXPLICIT: "human_explicit（明确本人输入）",
        PROGRAMMATIC: "programmatic（程序/Agent任务指令，非本人陈述）",
        SYSTEM: "system（系统通知，非本人陈述）",
        UNKNOWN: "unknown（来源待核，不当作本人定论）",
        ASSISTANT: "assistant（AI回复，非本人输入）",
    }.get(provenance or UNKNOWN, f"{provenance or UNKNOWN}（非明确本人输入）")


def short_label(provenance: str) -> str:
    return {
        HUMAN_EXPLICIT: "human",
        PROGRAMMATIC: "programmatic(非本人陈述)",
        SYSTEM: "system(系统通知)",
        UNKNOWN: "unknown(来源待核)",
        ASSISTANT: "assistant",
    }.get(provenance or UNKNOWN, str(provenance or UNKNOWN))


def _row_get(row, key, default=""):
    try:
        value = row[key]
        return default if value is None else value
    except (KeyError, IndexError, TypeError):
        return default


def provenance_expr(db: sqlite3.Connection, alias: str = "m") -> str:
    """SQL expression for a message's provenance, safe on pre-migration DBs."""
    cols = {r[1] for r in db.execute("pragma table_info(messages)")}
    return f"coalesce({alias}.provenance,'')" if "provenance" in cols else "''"


def row_provenance(row) -> str:
    p = str(_row_get(row, "provenance", "") or "")
    if p in VALID:
        return p
    role = _row_get(row, "role", "")
    if role == "assistant":
        return ASSISTANT
    # Old DB without provenance columns: non-CC historical role=user keeps old
    # semantics; CC unknown is treated as unverified.  Callers with source use
    # message_provenance() instead.
    return HUMAN_EXPLICIT if role == "user" else UNKNOWN


def message_provenance(db: sqlite3.Connection, conversation_id: str, row_id: int) -> str:
    try:
        r = db.execute(
            "select m.role,m.provenance,c.source from messages m join conversations c on c.id=m.conversation_id "
            "where m.id=?", (row_id,)).fetchone()
    except sqlite3.Error:
        r = None
    if r is None:
        return UNKNOWN
    p = _row_get(r, "provenance", "")
    if p in VALID:
        return p
    if _row_get(r, "source", "") == "claude-code":
        return ASSISTANT if _row_get(r, "role", "") == "assistant" else UNKNOWN
    return HUMAN_EXPLICIT if _row_get(r, "role", "") == "user" else ASSISTANT


def conversation_summary(db: sqlite3.Connection, conversation_id: str) -> dict:
    """Counts and a user-facing provenance note for one conversation."""
    try:
        rows = db.execute(
            "select role,coalesce(provenance,'') provenance,count(*) n from messages "
            "where conversation_id=? group by role,coalesce(provenance,'')", (conversation_id,)).fetchall()
    except sqlite3.Error:
        try:
            rows = db.execute(
                "select role,'' provenance,count(*) n from messages where conversation_id=? group by role",
                (conversation_id,)).fetchall()
        except sqlite3.Error:
            rows = []
    counts = {HUMAN_EXPLICIT: 0, PROGRAMMATIC: 0, SYSTEM: 0, UNKNOWN: 0, ASSISTANT: 0}
    for r in rows:
        role = _row_get(r, "role", "")
        p = _row_get(r, "provenance", "")
        n = int(_row_get(r, "n", 0) or 0)
        if role == "assistant":
            counts[ASSISTANT] += n
        elif p in counts:
            counts[p] += n
        else:
            counts[UNKNOWN] += n
    flags = []
    if counts[PROGRAMMATIC]:
        flags.append(f"{counts[PROGRAMMATIC]} 条程序/Agent任务指令(非本人陈述)")
    if counts[SYSTEM]:
        flags.append(f"{counts[SYSTEM]} 条系统通知")
    if counts[UNKNOWN]:
        flags.append(f"{counts[UNKNOWN]} 条来源待核")
    note = "；".join(flags)
    human = counts[HUMAN_EXPLICIT]
    if human and flags:
        status = "mixed"
    elif human:
        status = "human"
    elif counts[PROGRAMMATIC]:
        status = "programmatic"
    elif counts[SYSTEM]:
        status = "system"
    elif counts[UNKNOWN]:
        status = "unknown"
    else:
        status = "assistant"
    return {"status": status, "counts": counts, "note": note,
            "label": "含非本人来源：" + note if note else "明确本人来源"}


def label_suffix(db: sqlite3.Connection, conversation_id: str, source: str = "claude-code") -> str:
    if source != "claude-code":
        return ""
    summary = conversation_summary(db, conversation_id)
    note = summary.get("note") or ""
    return ("【来源标注：" + note + "；任务指令/Agent结果不是本人事实】") if note else ""


def store_metadata(db: sqlite3.Connection, cid: str, mid: str, meta: dict, *,
                   body_sha256: str = "", source_kind: str = "metadata") -> bool:
    """Update provenance fields for an existing message without touching text/seq/hash.

    Returns True when a field actually changed.  Records a reversible audit row
    with the previous provenance state and the unchanged body hash.
    """
    normalized = normalize_metadata(meta)
    row = db.execute(
        "select id,provenance,provenance_source,prompt_source,turn_origin,entrypoint,transport,body "
        "from messages where conversation_id=? and external_id=?", (cid, mid)).fetchone()
    if row is None:
        return False
    role = db.execute("select role from messages where id=?", (row["id"],)).fetchone()
    role = role[0] if role else ""
    # Assistant replies are never treated as human input, even when routing
    # metadata inherits the request's promptSource.
    prov = ASSISTANT if role == "assistant" else normalized["provenance"]
    if role == "assistant":
        src = "role_assistant"
    else:
        src = "metadata"
    old_sha = hashlib.sha256((row["body"] or "").encode("utf-8", "ignore")).hexdigest()
    new = {
        "provenance": prov,
        "provenance_source": src,
        "prompt_source": normalized["prompt_source"],
        "turn_origin": normalized["turn_origin"],
        "entrypoint": normalized["entrypoint"],
        "transport": normalized["transport"],
    }
    old = {k: (row[k] if row[k] is not None else "") for k in new}
    if old == new:
        return False
    prev_json = json.dumps(old, ensure_ascii=False, sort_keys=True)
    audit_kind = source_kind
    try:
        prior = db.execute(
            "select prev_json,source_kind from message_provenance_audit "
            "where conversation_id=? and external_id=?", (cid, mid)).fetchone()
    except sqlite3.Error:
        prior = None
    if prior is not None:
        prior_prev = prior["prev_json"] if hasattr(prior, "keys") else prior[0]
        prior_kind = prior["source_kind"] if hasattr(prior, "keys") else prior[1]
        if str(prior_kind or "").startswith("migration_") and not str(source_kind).startswith("migration_"):
            if prior_prev and prior_prev != "{}":
                prev_json = prior_prev
                audit_kind = prior_kind
    db.execute(
        "update messages set provenance=?,provenance_source=?,prompt_source=?,turn_origin=?,"
        "entrypoint=?,transport=? where id=?",
        (new["provenance"], new["provenance_source"], new["prompt_source"], new["turn_origin"],
         new["entrypoint"], new["transport"], row["id"]))
    db.execute(
        "insert into message_provenance_audit(conversation_id,external_id,message_id,body_sha256,"
        "provenance,provenance_source,prompt_source,turn_origin,entrypoint,transport,prev_json,"
        "source_kind,verified_at,restored_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL) "
        "on conflict(conversation_id,external_id) do update set message_id=excluded.message_id,"
        "body_sha256=excluded.body_sha256,provenance=excluded.provenance,"
        "provenance_source=excluded.provenance_source,prompt_source=excluded.prompt_source,"
        "turn_origin=excluded.turn_origin,entrypoint=excluded.entrypoint,transport=excluded.transport,"
        "prev_json=excluded.prev_json,source_kind=excluded.source_kind,verified_at=excluded.verified_at,"
        "restored_at=NULL",
        (cid, mid, row["id"], body_sha256 or old_sha, new["provenance"], new["provenance_source"],
         new["prompt_source"], new["turn_origin"], new["entrypoint"], new["transport"],
         prev_json, audit_kind, time.time()))
    return True
