#!/usr/bin/env python3
"""Retrieval feedback store and ranking rules ("learning from corrections").

Users / assistant record whether returned memories were right:
- verdict='good'    -> boost those events/conversations on the same or similar query
- verdict='bad'     -> suppress/demote them for that query
- verdict='partial' -> logged only (no ranking change)
- corrected_fact    -> shown as a confirmed-answer block on matching future queries

Matching is exact normalized query (weight 1.0) or high keyword-term overlap
(weight 0.6), so "我目前公司的产品" and "目前公司的产品有哪些" share feedback,
while unrelated queries are unaffected. Rules are additive, bounded and auditable.
"""
import re
import sqlite3
import time
from memory_hub.core import hub_errors

_WS = re.compile(r"\s+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS retrieval_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    query TEXT NOT NULL,
    qnorm TEXT NOT NULL,
    tool TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT 'query',
    target_id TEXT NOT NULL DEFAULT '',
    target_event_id INTEGER,
    target_conversation_id TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    corrected_fact TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'mcp'
);
CREATE INDEX IF NOT EXISTS idx_feedback_qnorm ON retrieval_feedback(qnorm, active);
CREATE INDEX IF NOT EXISTS idx_feedback_target ON retrieval_feedback(target_type, target_id, active);
"""


def qnorm(q):
    return _WS.sub("", str(q or "").strip().lower())


def ensure_schema(db, commit=False):
    db.execute("""CREATE TABLE IF NOT EXISTS retrieval_feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at REAL NOT NULL, query TEXT NOT NULL, qnorm TEXT NOT NULL,
        tool TEXT NOT NULL DEFAULT '', verdict TEXT NOT NULL,
        target_type TEXT NOT NULL DEFAULT 'query', target_id TEXT NOT NULL DEFAULT '',
        target_event_id INTEGER, target_conversation_id TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '', corrected_fact TEXT NOT NULL DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1, source TEXT NOT NULL DEFAULT 'mcp')""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_feedback_qnorm ON retrieval_feedback(qnorm, active)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_feedback_target ON retrieval_feedback(target_type, target_id, active)")
    if commit:
        db.commit()


def _row_get(row, key, idx):
    try:
        return row[key]
    except Exception:
        return row[idx]


def record(db, query, verdict, *, tool="", event_ids=(), conversation_ids=(), row_ids=(),
           note="", corrected_fact=""):
    ensure_schema(db)
    q = str(query or "").strip()
    qn = qnorm(q)
    if not qn:
        raise ValueError("query required")
    v = str(verdict or "").strip().lower()
    if v not in ("good", "bad", "partial"):
        raise ValueError("verdict must be good/bad/partial")
    rows = []
    for eid in event_ids or []:
        try:
            eid = int(eid)
        except (TypeError, ValueError):
            raise ValueError(f"bad event id: {eid!r}")
        ev = db.execute("select id,conversation_id from event_index where id=?", (eid,)).fetchone()
        if not ev:
            raise ValueError(f"unknown event_id {eid}")
        rows.append(("event", str(eid), eid, _row_get(ev, "conversation_id", 1) or ""))
    for cid in conversation_ids or []:
        cid = str(cid or "").strip()
        if not cid:
            continue
        c = db.execute("select id from conversations where id=?", (cid,)).fetchone()
        if not c:
            raise ValueError(f"unknown conversation_id {cid}")
        rows.append(("conversation", cid, None, cid))
    for rid in row_ids or []:
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            raise ValueError(f"bad row id: {rid!r}")
        m = db.execute("select id,conversation_id from messages where id=?", (rid,)).fetchone()
        if not m:
            raise ValueError(f"unknown row_id {rid}")
        rows.append(("message", str(rid), None, _row_get(m, "conversation_id", 1) or ""))
    if not rows:
        rows = [("query", "", None, "")]
    now = time.time()
    ids = []
    for tt, tid, eid, conv in rows:
        cur = db.execute(
            """insert into retrieval_feedback(at,query,qnorm,tool,verdict,target_type,target_id,
                 target_event_id,target_conversation_id,note,corrected_fact,active,source)
               values(?,?,?,?,?,?,?,?,?,?,?,1,'mcp')""",
            (now, q[:1000], qn, str(tool or "")[:40], v, tt, tid[:200], eid, conv or "",
             str(note or "")[:2000], str(corrected_fact or "")[:4000]),
        )
        ids.append(cur.lastrowid)
    db.commit()
    return {"saved": len(ids), "ids": ids, "qnorm": qn, "verdict": v}


def _terms(query):
    try:
        from memory_hub.core.hub_recall import query_terms
        return {t for t in query_terms(query, synonyms=False) if len(t) >= 2}
    except Exception:
        return set()


def load_rules(db, query):
    """Return weighted feedback rules applicable to this query."""
    empty = {"good_events": {}, "bad_events": {}, "good_convs": {}, "bad_convs": {},
             "answers": [], "matched": 0, "exact": 0}
    qn = qnorm(query)
    if not qn:
        return empty
    try:
        rows = db.execute(
            "select query,qnorm,verdict,target_type,target_id,target_event_id,"
            "target_conversation_id,note,corrected_fact,at from retrieval_feedback "
            "where active=1 order by at desc limit 300"
        ).fetchall()
    except sqlite3.Error:
        return empty
    if not rows:
        out = empty
    else:
        out = {"good_events": {}, "bad_events": {}, "good_convs": {}, "bad_convs": {},
               "answers": [], "matched": 0, "exact": 0}
    qterms = _terms(query)
    out = {"good_events": {}, "bad_events": {}, "good_convs": {}, "bad_convs": {},
           "answers": [], "matched": 0, "exact": 0}

    def bump(d, key, w):
        if w > d.get(key, 0.0):
            d[key] = w

    for r in rows:
        rq = _row_get(r, "query", 0)
        rqn = _row_get(r, "qnorm", 1)
        if rqn == qn:
            w, exact = 1.0, 1
        elif qterms:
            rterms = _terms(rq)
            inter = qterms & rterms
            if not inter:
                continue
            ratio = len(inter) / max(1, min(len(qterms), len(rterms)))
            if ratio < 0.6:
                continue
            w, exact = 0.6, 0
        else:
            continue
        verdict = _row_get(r, "verdict", 2)
        tt = _row_get(r, "target_type", 5)
        teid = _row_get(r, "target_event_id", 6)
        tconv = _row_get(r, "target_conversation_id", 7)
        note = _row_get(r, "note", 8) or ""
        cf = _row_get(r, "corrected_fact", 9) or ""
        out["matched"] += 1
        out["exact"] += exact
        if tt == "event" and teid is not None:
            if verdict == "good":
                bump(out["good_events"], int(teid), w)
            elif verdict == "bad":
                bump(out["bad_events"], int(teid), w)
        elif tt in ("conversation", "message") and tconv:
            ww = w if tt == "conversation" else w * 0.8
            if verdict == "good":
                bump(out["good_convs"], tconv, ww)
            elif verdict == "bad":
                bump(out["bad_convs"], tconv, ww)
        if verdict in ("good", "partial") and exact:
            txt = (cf or note).strip()
            if txt and txt not in out["answers"]:
                out["answers"].append(txt[:600])
    try:
        from memory_hub.managers import hub_review
        qtoks = {t.lower() for t in _terms(query)}
        for line in hub_review.confirmed_answers(db, qtoks):
            if line not in out["answers"]:
                out["answers"].append(line)
    except Exception as e:
        hub_errors.warn("feedback.confirmed_answers", e)
    return out
