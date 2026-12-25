#!/usr/bin/env python3
"""Read-only credential pattern scan for the Memory Hub.

The report intentionally exposes only pattern names, counts, and conversation
ids -- never the matched secret.  Use it after rotating exposed credentials and
before deciding whether historical messages need a redaction pass.
"""
import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from memory_hub.core.fast_read import reader

PATTERNS = {
    "openssh_private_key": re.compile(r"-----BEGIN OPENSSH PRIVATE KEY-----"),
    "pem_private_key": re.compile(r"-----BEGIN (?:RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----"),
    "openai_style_key": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "bearer_token": re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{24,}", re.I),
    "api_key_assignment": re.compile(
        r"""(?i)(?:api[_-]?key|access[_-]?token|secret[_-]?key)[\"'\s:=]{1,8}[A-Za-z0-9_\-]{20,}"""
    ),
}


def scan(db_path: Path) -> dict:
    hits = {name: [] for name in PATTERNS}
    with closing(reader(db_path)) as db:
        rows = db.execute(
            """SELECT m.id, m.conversation_id, c.source, m.body
               FROM messages m JOIN conversations c ON c.id = m.conversation_id"""
        ).fetchall()
    for r in rows:
        body = r["body"]
        for name, pattern in PATTERNS.items():
            if pattern.search(body):
                hits[name].append((r["id"], r["conversation_id"], r["source"]))
    result = {}
    for name, found in hits.items():
        result[name] = {
            "messages": len(found),
            "conversations": len({h[1] for h in found}),
            "by_source": {
                src: sum(1 for h in found if h[2] == src)
                for src in sorted({h[2] for h in found})
            },
            "row_ids": [h[0] for h in found[:50]],
        }
    return result


def main():
    parser = argparse.ArgumentParser()
    from memory_hub import hub_config

    parser.add_argument("--db", type=Path, default=hub_config.DB_PATH)
    args = parser.parse_args()
    print(json.dumps(scan(args.db), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
