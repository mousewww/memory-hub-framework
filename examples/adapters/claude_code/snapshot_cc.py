#!/usr/bin/env python3
"""Upload local Claude Code conversations to a remote hub via the MH2D SSH channel.

The remote receiver (``receive_snapshot.py``) deduplicates by sha256 receipt, so
re-running this upload is idempotent. Connection details come from env/.env only.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import fast_read

HEADER = b"MH2D\n"
DEFAULT_USER = "root"
DEFAULT_REMOTE_CMD = "memory-hub-upload"


def build_payload(db_path: Path | None = None) -> dict:
    """Build a v2 batch from local ``claude-code`` conversations."""
    path = Path(db_path or hub_config.DB_PATH)
    with closing(fast_read.reader(path)) as db:
        convs = db.execute(
            "select id, external_id, title, created_at, updated_at from conversations "
            "where source='claude-code' order by id"
        ).fetchall()
        conversations = []
        provenance = {}
        mcols = {r[1] for r in db.execute("pragma table_info(messages)")}
        has_prov = {"provenance", "prompt_source", "turn_origin", "entrypoint", "transport"} <= mcols
        for c in convs:
            if has_prov:
                rows = db.execute(
                    "select external_id, seq, role, created_at, body, provenance, prompt_source, "
                    "turn_origin, entrypoint, transport from messages "
                    "where conversation_id=? order by seq, id", (c["id"],)
                ).fetchall()
            else:
                rows = db.execute(
                    "select external_id, seq, role, created_at, body from messages "
                    "where conversation_id=? order by seq, id", (c["id"],)
                ).fetchall()
            # Message arrays stay exactly 5 fields so an old receiver can ingest
            # them unchanged; provenance travels in the optional top-level map.
            msgs = [[r["external_id"], int(r["seq"]), r["role"], r["created_at"], r["body"]] for r in rows]
            if msgs:
                conversations.append(["claude-code", c["external_id"], c["title"],
                                      c["created_at"], c["updated_at"], msgs])
                if has_prov:
                    pmap = {}
                    for r in rows:
                        if r["role"] == "assistant":
                            continue
                        pmap[r["external_id"]] = {
                            "provenance": r["provenance"] or "unknown",
                            "prompt_source": r["prompt_source"] or "",
                            "turn_origin": r["turn_origin"] or "",
                            "entrypoint": r["entrypoint"] or "",
                            "transport": r["transport"] or "",
                        }
                    if pmap:
                        provenance[c["id"]] = pmap
        row = db.execute("select count(*) from messages").fetchone()
        total = int(row[0]) if row else 0
        latest = db.execute("select max(created_at) from messages").fetchone()
        coverage = {"claude-code": [max(1, total), latest[0] if latest else None]}
    payload = {"v": 2, "parent": "", "conversations": conversations, "coverage": coverage}
    if provenance:
        payload["provenance"] = provenance
    return payload


def encode(payload: dict) -> tuple[bytes, str]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = gzip.compress(raw, compresslevel=6, mtime=0)
    return body, hashlib.sha256(body).hexdigest()


def upload(payload: dict, *, host: str, key: str, user: str = DEFAULT_USER,
           remote_cmd: str = DEFAULT_REMOTE_CMD, connect_timeout: int = 15) -> dict:
    if not host or not key:
        raise ValueError("MEMORY_HUB_UPLOAD_HOST and MEMORY_HUB_UPLOAD_KEY must be set")
    body, sha = encode(payload)
    cmd = ["ssh", "-i", key, "-o", "BatchMode=yes",
           "-o", f"ConnectTimeout={connect_timeout}", f"{user}@{host}", remote_cmd]
    proc = subprocess.run(cmd, input=HEADER + body, capture_output=True, timeout=180)
    output = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"upload failed (rc={proc.returncode}): "
                           f"{proc.stderr.decode('utf-8', errors='replace').strip()[:300]}")
    result = json.loads(output.splitlines()[-1])
    if not result.get("ok") or result.get("sha256") != sha:
        raise RuntimeError(f"unexpected upload response: {result}")
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description="Upload local CC conversations over MH2D")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    payload = build_payload()
    body, sha = encode(payload)
    info = {"conversations": len(payload["conversations"]),
            "messages": sum(len(c[5]) for c in payload["conversations"]),
            "compressed_bytes": len(body), "sha256": sha}
    if args.dry_run:
        print(json.dumps({"dry_run": True, **info}, ensure_ascii=False))
        return
    result = upload(payload,
                    host=hub_config.env("MEMORY_HUB_UPLOAD_HOST", ""),
                    key=hub_config.env("MEMORY_HUB_UPLOAD_KEY", ""),
                    user=hub_config.env("MEMORY_HUB_UPLOAD_USER", DEFAULT_USER))
    print(json.dumps({"uploaded": True, **info, "stats": result.get("stats")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
