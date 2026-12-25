#!/usr/bin/env python3
"""Incremental sync of Claude Code transcripts into the hub.

Only real human user prompts and assistant text replies are indexed into
``messages``. Tool calls, tool results, thinking blocks and raw JSONL lines are
intentionally not persisted.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import time
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors, hub_ingest
from memory_hub.pipeline import secret_scan

SOURCE = "claude-code"
CURSOR_KEY = "claude-code"
MAX_LINE_BYTES = 20 * 1024 * 1024


def projects_dir() -> Path:
    override = hub_config.env("MEMORY_HUB_CC_PROJECTS", "")
    if override:
        return Path(override).expanduser()
    config_dir = Path(hub_config.env("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))).expanduser()
    return config_dir / "projects"


def redact(text: str) -> str:
    """Replace credential-shaped substrings before anything is persisted."""
    for pattern in secret_scan.PATTERNS.values():
        text = pattern.sub("[REDACTED]", text)
    return text


def _iso_epoch(raw) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.timestamp()
    except ValueError:
        return None


def _blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict)]


def extract_message(record: dict) -> tuple[str, str, float | None, str] | None:
    """Return (external_id, role, epoch_ts, redacted_text) for dialogue records only."""
    if not isinstance(record, dict):
        return None
    rtype = record.get("type")
    if rtype not in ("user", "assistant") or record.get("isMeta"):
        return None
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    blocks = _blocks(message.get("content"))
    if rtype == "user" and any(b.get("type") == "tool_result" for b in blocks):
        return None
    parts = [str(b.get("text") or "") for b in blocks if b.get("type") == "text"]
    body = redact("\n\n".join(p for p in parts if p.strip())).strip()
    if not body:
        return None
    mid = record.get("uuid")
    if not isinstance(mid, str) or not mid:
        mid = "sha:" + hashlib.sha256(json.dumps(record, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:32]
    return mid, rtype, _iso_epoch(record.get("timestamp")), body


def _load_cursor(db) -> dict:
    row = db.execute("select cursor_val from sync_cursors where source=?", (CURSOR_KEY,)).fetchone()
    if not row:
        return {}
    try:
        data = json.loads(row[0])
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _save_cursor(db, cursor: dict) -> None:
    db.execute("insert or replace into sync_cursors(source,cursor_val,updated_at) values(?,?,?)",
               (CURSOR_KEY, json.dumps(cursor), time.time()))


def sync_file(db, path: Path, cursor: dict, stats: dict) -> None:
    if not path.is_file():
        return
    key = str(path.resolve())
    state = cursor.get(key) or {}
    offset = int(state.get("offset") or 0)
    size = path.stat().st_size
    if offset > size:
        # File was truncated or rotated: re-read from the beginning, merge is idempotent.
        offset = 0
    if offset == size:
        return
    with path.open("rb") as fh:
        fh.seek(offset)
        data = fh.read(size - offset)
    end = data.rfind(b"\n")
    if end < 0:
        return
    complete = data[:end + 1]
    new_offset = offset + len(complete)

    session = path.stem
    msgs = []
    title = ""
    seen = set()
    for line in complete.splitlines():
        if not line.strip():
            continue
        if len(line) > MAX_LINE_BYTES:
            hub_errors.warn("cc_sync.oversized_line", ValueError(f"{key} line > {MAX_LINE_BYTES}"))
            continue
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(record, dict) and isinstance(record.get("sessionId"), str) and record["sessionId"]:
            session = record["sessionId"]
        extracted = extract_message(record)
        if extracted is None:
            continue
        mid, role, stamp, body = extracted
        if mid in seen:
            continue
        seen.add(mid)
        if not title and role == "user":
            title = body[:80].replace("\n", " ")
        msgs.append((mid, len(msgs), role, stamp, body))

    if msgs:
        stamps = [m[3] for m in msgs if m[3] is not None]
        batch = f"cc:{session}:{new_offset}"
        hub_ingest.merge(db, SOURCE, session, title or "(untitled)",
                         min(stamps, default=None), max(stamps, default=None),
                         msgs, batch, stats)
    cursor[key] = {"offset": new_offset, "size": size}
    stats["files_synced"] += 1


def run(*, projects: Path | None = None, db=None) -> dict:
    root = projects or projects_dir()
    base = root.resolve()
    stats = {"files_synced": 0, "new_sessions": 0, "new_rows": 0, "same": 0,
             "conflicts": 0, "changed_sessions": 0}
    if not base.is_dir():
        return stats
    own_db = db is None
    if own_db:
        hub_config.ensure_dirs()
        db = hub_ingest.connect()
    try:
        with db:
            db.execute("begin immediate")
            cursor = _load_cursor(db)
            for path in sorted(base.glob("*/*.jsonl")):
                try:
                    sync_file(db, path, cursor, stats)
                except Exception as e:
                    raise RuntimeError(f"cc_sync failed for {path.name}: {e}") from e
            _save_cursor(db, cursor)
        return stats
    finally:
        if own_db:
            db.close()


def main() -> None:
    print(json.dumps(run(), ensure_ascii=False))


if __name__ == "__main__":
    main()
