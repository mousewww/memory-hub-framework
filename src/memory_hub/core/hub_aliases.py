#!/usr/bin/env python3
"""Entity alias table: map alternate names (suffix-stripped, observed typos) to a canonical name.

Aliases are seeded deterministically from current memory_states values plus optional
user-supplied mappings. Query expansion turns a query mention of any alias into the
canonical + sibling aliases.
"""
import json
import re
import sqlite3
import time
from pathlib import Path

_WS = re.compile(r"\s+")
_SUFFIXES = ("股份有限公司", "有限责任公司", "有限公司", "软件代理商", "软件代理", "代理商",
             "信息技术", "网络科技", "科技公司", "科技", "软件", "公司", "集团", "工作室")


def norm(s):
    return _WS.sub("", str(s or "").strip().lower())


def ensure_schema(db, commit=False):
    db.execute("""CREATE TABLE IF NOT EXISTS entity_aliases (
        alias TEXT NOT NULL, canonical TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'auto', updated_at REAL,
        PRIMARY KEY(alias, canonical))""")
    if commit:
        db.commit()


def add_alias(db, alias, canonical, source="auto"):
    ensure_schema(db)
    a, c = str(alias or "").strip(), str(canonical or "").strip()
    if len(a) < 2 or len(c) < 2 or norm(a) == norm(c):
        return False
    cur = db.execute("insert or ignore into entity_aliases(alias,canonical,source,updated_at) values(?,?,?,?)",
                     (a, c, source[:40], time.time()))
    return bool(cur.rowcount)


def _candidates(name):
    out = []
    cur = name
    for suf in _SUFFIXES:
        if cur.endswith(suf) and len(cur) - len(suf) >= 2:
            cur = cur[: -len(suf)]
            out.append(cur)
    return out


def expand_query(db, query, limit=16):
    """Return related canonical/alias terms for entities mentioned in the query."""
    qn = norm(query)
    if not qn:
        return []
    try:
        rows = db.execute("select alias,canonical from entity_aliases").fetchall()
    except sqlite3.Error:
        return []
    groups = {}
    for r in rows:
        a = r["alias"] if hasattr(r, "keys") else r[0]
        c = r["canonical"] if hasattr(r, "keys") else r[1]
        groups.setdefault(norm(c), set()).add(a)
        groups.setdefault(norm(c), set()).add(c)
    out = []
    for key, names in groups.items():
        hit = any(norm(n) in qn for n in names if len(n) >= 2)
        if not hit:
            continue
        for n in (key, *names):
            # only expand phrases of reasonable length
            if 2 <= len(n) <= 12 and n not in out:
                out.append(n)
    return out[:limit]
