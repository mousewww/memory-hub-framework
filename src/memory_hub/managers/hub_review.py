#!/usr/bin/env python3
"""Endorsement capture and periodic human confirmation queue.

Two complementary feedback channels:
  - passive: user says "对啊 / 就是这样" after an AI hypothesis -> record an
    explicit user_endorsement (with both assistant and user quotes), never
    rewrite the user's words into a fact they did not state.
  - active: uncertain items (endorsements awaiting promotion, low-confidence
    events, conflicts, dropped quotes) are queued in pending_confirmations and
    surfaced as a short digest for the user to confirm/reject when convenient.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from memory_hub.core import hub_errors

_STRONG = ("对啊对啊", "对对对", "就是这样", "就是如此", "确实是这样", "正是如此",
           "确实如此", "没错", "完全同意", "exactly", "thatsright", "that'sright")
_AFFIRM_CHUNKS = tuple(sorted(
    set(_STRONG) | {"对啊", "对", "嗯", "是的", "好像是", "差不多", "大概是",
                    "应该是吧", "yes", "right", "true", "ithinkso", "probably"},
    key=len, reverse=True,
))
_HYPOTHESIS = re.compile(r"(?:[?？]|是不是|会不会|可能|还是|吗|吧|推测|猜测|猜测你是)")
_QUESTION_STOP = re.compile(r"[。！!；;\n]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_endorsements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposition TEXT NOT NULL,
    assistant_quote TEXT NOT NULL,
    assistant_row_id INTEGER,
    user_quote TEXT NOT NULL,
    user_row_id INTEGER,
    conversation_id TEXT NOT NULL,
    strength TEXT NOT NULL DEFAULT 'explicit',
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL,
    answered_at REAL
);
CREATE INDEX IF NOT EXISTS idx_endorsements_conv ON user_endorsements(conversation_id);

CREATE TABLE IF NOT EXISTS pending_confirmations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    proposition TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '{}',
    source_role TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5,
    ref_table TEXT,
    ref_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    user_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    answered_at REAL,
    UNIQUE(kind, proposition)
);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_confirmations(status, created_at DESC);
"""


def ensure_schema(db, commit: bool = False) -> None:
    db.executescript(SCHEMA)
    if commit:
        db.commit()


def classify_confirmation(text: str) -> str | None:
    """Return endorsement strength if the message consists purely of affirmations."""
    s = re.sub(r"[\s,，。.!！~～、;；]+", "", (text or "").strip())
    if not s or len(s) > 24:
        return None
    strong = any(c in s for c in _STRONG)
    rest = s.lower()
    while rest:
        matched = next((c for c in _AFFIRM_CHUNKS if rest.startswith(c)), None)
        if matched is None:
            return None
        rest = rest[len(matched):]
    return "explicit" if strong else "soft"


def _preceding_hypothesis(db, conversation_id: str, user_row_id: int):
    if not user_row_id:
        return None
    rows = db.execute(
        "select id, role, body, created_at from messages "
        "where conversation_id=? and id<? and is_noise=0 order by id desc limit 5",
        (conversation_id, user_row_id),
    ).fetchall()
    for r in rows:
        role = (r["role"] or "").lower()
        if role not in ("assistant", "ai", "model"):
            continue
        body = (r["body"] or "").strip()
        if not body or len(body) > 1200:
            continue
        if _HYPOTHESIS.search(body):
            return r
    return None


def enqueue(db, kind: str, proposition: str, evidence: dict | None = None,
            source_role: str = "", confidence: float = 0.5,
            ref_table: str | None = None, ref_id: int | None = None) -> int | None:
    """Insert an uncertain item once (deduped by kind + proposition)."""
    ensure_schema(db)
    prop = (proposition or "").strip()[:600]
    if not prop:
        return None
    cur = db.execute(
        "insert or ignore into pending_confirmations"
        "(kind,proposition,evidence,source_role,confidence,ref_table,ref_id,created_at) "
        "values(?,?,?,?,?,?,?,?)",
        (kind, prop, json.dumps(evidence or {}, ensure_ascii=False), source_role,
         float(confidence), ref_table, ref_id, time.time()),
    )
    if cur.rowcount:
        db.commit()
        return cur.lastrowid
    return None


def record_endorsement(db, conversation_id: str, user_row_id: int, user_text: str) -> dict | None:
    """Detect 'AI guessed + user agreed' and queue a confirmation item."""
    ensure_schema(db)
    strength = classify_confirmation(user_text)
    if not strength:
        return None
    if db.execute(
        "select 1 from user_endorsements where conversation_id=? and user_row_id=?",
        (conversation_id, user_row_id),
    ).fetchone():
        return None
    hyp = _preceding_hypothesis(db, conversation_id, user_row_id)
    if hyp is None:
        return None
    assistant_quote = (hyp["body"] or "").strip()
    user_quote = (user_text or "").strip()
    # Take the most plausible sentence from the assistant hypothesis (verbatim).
    parts = [p.strip() for p in re.split(r"(?<=[。！!？?])", assistant_quote) if p.strip()]
    proposition = next((p for p in parts if _HYPOTHESIS.search(p)), parts[0] if parts else assistant_quote)
    proposition = proposition[:600]
    cur = db.execute(
        "insert into user_endorsements(proposition,assistant_quote,assistant_row_id,"
        "user_quote,user_row_id,conversation_id,strength,created_at) values(?,?,?,?,?,?,?,?)",
        (proposition, assistant_quote, hyp["id"], user_quote, user_row_id,
         conversation_id, strength, time.time()),
    )
    eid = cur.lastrowid
    evidence = {
        "assistant_row_id": hyp["id"], "assistant_quote": assistant_quote[:600],
        "user_row_id": user_row_id, "user_quote": user_quote[:200],
        "conversation_id": conversation_id, "strength": strength,
        "endorsement_id": eid,
    }
    conf = 0.75 if strength == "explicit" else 0.45
    enqueue(db, "endorsement", proposition, evidence=evidence,
            source_role="profile_synthesizer", confidence=conf,
            ref_table="user_endorsements", ref_id=eid)
    db.commit()
    return {"endorsement_id": eid, "proposition": proposition, "strength": strength}


def scan_conversation(db, conversation_id: str, since_row_id: int = 0) -> list[dict]:
    """Scan user messages of a conversation for endorsements (cheap, deterministic)."""
    ensure_schema(db)
    found = []
    rows = db.execute(
        "select id, body from messages where conversation_id=? and role='user' "
        "and is_noise=0 and id>? order by id",
        (conversation_id, since_row_id),
    ).fetchall()
    for r in rows:
        res = record_endorsement(db, conversation_id, r["id"], r["body"] or "")
        if res:
            found.append(res)
    return found


def collect_signals(db, max_low_conf: int = 5) -> dict:
    """Enqueue uncertain signals from existing tables (bounded, idempotent)."""
    ensure_schema(db)
    added = 0
    try:
        rows = db.execute(
            "select id, event, quote, confidence, stated_at from event_index "
            "where (confidence is null or lower(confidence) in ('low','uncertain')) "
            "and event<>'' order by id desc limit ?", (max_low_conf,)
        ).fetchall()
        for r in rows:
            prop = (r["event"] or "")[:600]
            rid = enqueue(db, "low_confidence", prop, evidence={
                "event_id": r["id"], "quote": (r["quote"] or "")[:300],
                "confidence": r["confidence"], "stated_at": r["stated_at"],
            }, source_role="event_extractor", confidence=0.3,
                ref_table="event_index", ref_id=r["id"])
            added += bool(rid)
    except Exception as e:
        hub_errors.warn("review.collect_signals", e)
    db.commit()
    return {"enqueued": added}


_ORDER = "case kind when 'endorsement' then 0 when 'conflict' then 1 when 'low_confidence' then 2 else 3 end"


def pending(db, limit: int = 10) -> list[dict]:
    ensure_schema(db)
    rows = db.execute(
        f"select * from pending_confirmations where status='pending' "
        f"order by {_ORDER}, confidence desc, created_at desc limit ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def digest(db, limit: int = 10) -> str:
    items = pending(db, limit)
    if not items:
        return "本周待确认：无（记忆状态清晰，无需人工复核）"
    labels = {
        "endorsement": "用户确认过", "low_confidence": "低置信事件",
        "profile_review": "画像级待改", "conflict": "状态冲突",
        "dropped_quote": "引文未命中", "unsure": "复核存疑",
    }
    lines = [f"待确认（{len(items)} 条，回复编号即可）", ""]
    for i, it in enumerate(items, 1):
        ev = json.loads(it["evidence"] or "{}")
        label = labels.get(it["kind"], it["kind"])
        lines.append(f"{i}. 【{label}】{it['proposition']}")
        if it["kind"] == "endorsement" and ev.get("user_quote"):
            lines.append(f"   你的原话：「{ev['user_quote']}」；该说法由助手提出，非你直接陈述。")
        elif ev.get("quote"):
            lines.append(f"   证据：「{ev['quote']}」")
        lines.append("")
    lines.append("回法：编号 + 确认 / 不对 / 撤回；或直接把正确说法再说一遍。")
    return "\n".join(lines)


def answer(db, item_id: int, verdict: str, note: str = "", *, skip_writeback: bool = False) -> dict:
    """Apply a human decision to one pending confirmation."""
    ensure_schema(db)
    row = db.execute("select * from pending_confirmations where id=?", (item_id,)).fetchone()
    if row is None:
        return {"error": "not_found", "id": item_id}
    v = (verdict or "").strip().lower()
    v = {"yes": "confirm", "true": "confirm", "ok": "confirm",
         "no": "reject", "false": "reject", "retract": "reject"}.get(v, v)
    if v not in ("confirm", "reject", "expire"):
        return {"error": "invalid_verdict", "verdict": verdict}
    now = time.time()
    db.execute(
        "update pending_confirmations set status=?, user_note=?, answered_at=? where id=?",
        ({"confirm": "confirmed", "reject": "rejected", "expire": "expired"}[v],
         (note or "")[:1000], now, item_id),
    )
    if row["ref_table"] == "user_endorsements" and row["ref_id"]:
        if v == "confirm":
            db.execute("update user_endorsements set status='promoted', answered_at=? where id=?",
                       (now, row["ref_id"]))
        elif v == "reject":
            db.execute("update user_endorsements set status='retracted', answered_at=? where id=?",
                       (now, row["ref_id"]))
    writes = []
    if not skip_writeback:
        try:
            from memory_hub.managers import hub_writeback

            writes = hub_writeback.apply_decision(db, dict(row), v, source="human_confirmed", note=note)
        except Exception as e:
            hub_errors.alert("review.apply_decision", e)
            raise
    db.commit()
    return {"id": item_id, "verdict": v, "proposition": row["proposition"], "writes": writes}


def confirmed_answers(db, query_terms: set[str]) -> list[str]:
    """Confirmed endorsements relevant to a query, clearly labeled by provenance."""
    from memory_hub.core import fast_read
    if not fast_read.is_readonly(db):
        ensure_schema(db)
    out = []
    for r in db.execute("select proposition, user_quote from user_endorsements where status='promoted' order by id desc limit 50"):
        prop = r["proposition"] or ""
        low = prop.lower()
        if not any((t.lower() in low) or (low in t.lower()) for t in query_terms if t):
            continue
        line = f"【用户确认过的推断】{prop}（用户原话「{r['user_quote']}」，由助手提出）"
        if line not in out:
            out.append(line[:600])
    return out
