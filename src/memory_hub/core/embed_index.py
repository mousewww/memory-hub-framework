#!/usr/bin/env python3
"""Maintain the L2 semantic vector index used by layered recall.

Vectors live in the l2_vectors table next to the digests they describe.
EMBED_BASE / EMBED_KEY / EMBED_MODEL come from embed.env (root, 600) or the
environment. Without a key the command reports no_key and exits 0, and recall
simply falls back to keyword search.

  embed_index.py            incremental update (only changed digests)
  embed_index.py --status   coverage report
  embed_index.py --reset    drop every vector and rebuild
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.request
from array import array
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
from memory_hub.core.hub_core import DEFAULT_HOT_DB, open_db  # noqa: E402
from memory_hub.core import hub_errors

SCHEMA = """
CREATE TABLE IF NOT EXISTS l2_vectors(
    conversation_id TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vec BLOB NOT NULL,
    text_hash TEXT NOT NULL,
    updated_at REAL NOT NULL
)
"""
BATCH = 10
RRF_K = 60
MIN_COSINE = 0.30
_ENV = None
_QUERY_CACHE = {}


def load_embed_env():
    env = {
        "EMBED_BASE": hub_config.EMBED_BASE,
        "EMBED_KEY": hub_config.EMBED_KEY,
        "EMBED_MODEL": hub_config.EMBED_MODEL,
    }
    p = hub_config.EMBED_ENV
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    for k in list(env):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def get_embed_env():
    global _ENV
    if _ENV is None:
        _ENV = load_embed_env()
    return _ENV


def embed_texts(env, texts):
    """Return one float32 vector per text (OpenAI-compatible embeddings API)."""
    url = env["EMBED_BASE"].rstrip("/") + "/compatible-mode/v1/embeddings"
    req = urllib.request.Request(
        url,
        data=json.dumps({"model": env["EMBED_MODEL"], "input": texts}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + env["EMBED_KEY"]},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.loads(r.read())
    data = sorted(body["data"], key=lambda d: d["index"])
    return [array("f", d["embedding"]) for d in data]


def digest_text(row):
    return "\n".join(
        [row["title"] or "", row["summary"] or "", row["decisions"] or "",
         row["entities"] or "", row["tags"] or ""]
    ).strip()


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def update(db, env, limit=0, reset=False):
    db.execute(SCHEMA)
    if reset:
        db.execute("DELETE FROM l2_vectors")
    have = {r["conversation_id"]: r["text_hash"] for r in db.execute("SELECT conversation_id, text_hash FROM l2_vectors")}
    rows = db.execute(
        "SELECT conversation_id, title, summary, decisions, entities, tags FROM l2_digests ORDER BY updated_at DESC"
    ).fetchall()
    todo = []
    for r in rows:
        text = digest_text(r)
        if len(text) < 10 or have.get(r["conversation_id"]) == text_hash(text):
            continue
        todo.append((r["conversation_id"], text))
    if limit:
        todo = todo[:limit]
    done = 0
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        vecs = embed_texts(env, [t for _, t in batch])
        now = time.time()
        for (cid, text), vec in zip(batch, vecs):
            db.execute(
                """INSERT INTO l2_vectors(conversation_id, model, dim, vec, text_hash, updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(conversation_id) DO UPDATE SET
                     model=excluded.model, dim=excluded.dim, vec=excluded.vec,
                     text_hash=excluded.text_hash, updated_at=excluded.updated_at""",
                (cid, env["EMBED_MODEL"], len(vec), vec.tobytes(), text_hash(text), now),
            )
        db.commit()
        done += len(batch)
        print(f"[embed] {done}/{len(todo)}", file=sys.stderr, flush=True)
    db.execute("DELETE FROM l2_vectors WHERE conversation_id NOT IN (SELECT conversation_id FROM l2_digests)")
    db.commit()
    return {"embedded": done, "pending": len(todo) - done}


_QEMB_SCHEMA = """CREATE TABLE IF NOT EXISTS query_embedding_cache(
    qkey TEXT PRIMARY KEY, model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL, created_at REAL NOT NULL)"""


def _qkey(env, text):
    return hashlib.sha256((str(env.get("EMBED_MODEL", "")) + "|" + text).encode("utf-8")).hexdigest()


def _qcache_get(db, key):
    try:
        row = db.execute("select vec from query_embedding_cache where qkey=?", (key,)).fetchone()
        if row is not None:
            return array("f", row[0])
    except Exception as e:
        hub_errors.warn("qcache.get", e)
    return None


def _qcache_put(db, env, key, vec):
    """Best-effort persistent query-vector cache; works even if db is read-only."""
    try:
        path = db.execute("pragma database_list").fetchone()[2]
        if not path:
            return
        con = sqlite3.connect(path, timeout=10)
        try:
            con.execute(_QEMB_SCHEMA)
            con.execute("insert or replace into query_embedding_cache(qkey,model,dim,vec,created_at) values(?,?,?,?,?)",
                        (key, env.get("EMBED_MODEL", ""), len(vec), vec.tobytes(), time.time()))
            if int(time.time()) % 50 == 0:
                con.execute("delete from query_embedding_cache where created_at < ?", (time.time() - 90 * 86400,))
            con.commit()
        finally:
            con.close()
    except Exception as e:
        hub_errors.warn("qcache.put", e)


def query_vector(env, text, db=None):
    hit = _QUERY_CACHE.get(text)
    if hit is not None:
        return hit
    key = _qkey(env, text)
    if db is not None:
        vec = _qcache_get(db, key)
        if vec is not None:
            _QUERY_CACHE[text] = vec
            return vec
    vec = embed_texts(env, [text])[0]
    if db is not None:
        _qcache_put(db, env, key, vec)
    if len(_QUERY_CACHE) >= 128:
        _QUERY_CACHE.clear()
    _QUERY_CACHE[text] = vec
    return vec


def load_vectors(db):
    try:
        rows = db.execute("SELECT conversation_id, vec FROM l2_vectors").fetchall()
    except Exception:
        return {}
    # Support both sqlite3.Row and plain tuple connections.
    return {r[0]: array("f", r[1]) for r in rows}


def cosine(a, b):
    if len(a) != len(b):
        return 0.0
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if not na or not nb:
        return 0.0
    return dot / ((na ** 0.5) * (nb ** 0.5))


def fuse_rrf(lexical_ids, vector_scores, k=RRF_K, limit=8, min_cosine=MIN_COSINE, weight=1.0):
    """Reciprocal rank fusion of the keyword order and the cosine ranking."""
    scores = {}
    for rank, cid in enumerate(lexical_ids):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank + 1)
    ranked = sorted(vector_scores.items(), key=lambda x: -x[1])
    for rank, (cid, cos) in enumerate(ranked):
        if cos < min_cosine:
            break
        scores[cid] = scores.get(cid, 0.0) + weight / (k + rank + 1)
    return [cid for cid, _ in sorted(scores.items(), key=lambda x: -x[1])][:limit]


def fuse_vectors(db, query, lexical_ids, limit=8):
    """Return a fused id order, or lexical_ids unchanged when unavailable."""
    env = get_embed_env()
    if not env["EMBED_KEY"] or not query.strip():
        return lexical_ids
    vectors = load_vectors(db)
    if not vectors:
        return lexical_ids
    qv = query_vector(env, query, db=db)
    sims = {cid: cosine(qv, v) for cid, v in vectors.items()}
    weight = float(os.environ.get("EMBED_VECTOR_WEIGHT", "0.5"))
    return fuse_rrf(lexical_ids, sims, limit=limit, weight=weight)


def main():
    ap = argparse.ArgumentParser(description="Memory Hub L2 vector index")
    ap.add_argument("--db", type=Path, default=DEFAULT_HOT_DB)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    env = load_embed_env()
    with open_db(args.db) as db:
        db.execute(SCHEMA)
        if args.status:
            total = db.execute("SELECT COUNT(*) FROM l2_digests").fetchone()[0]
            indexed = db.execute("SELECT COUNT(*) FROM l2_vectors").fetchone()[0]
            print(json.dumps({"digests": total, "indexed": indexed, "model": env["EMBED_MODEL"],
                              "has_key": bool(env["EMBED_KEY"])}))
            return 0
        if not env["EMBED_KEY"]:
            print(json.dumps({"status": "no_key"}))
            return 0
        print(json.dumps(update(db, env, limit=args.limit, reset=args.reset)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
