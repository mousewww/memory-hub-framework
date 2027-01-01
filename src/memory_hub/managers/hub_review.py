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


_SCHEMA_STATEMENTS = tuple(s.strip() for s in SCHEMA.split(";") if s.strip())


def ensure_schema(db, commit: bool = False) -> None:
    """Create review tables without implicitly committing an open transaction."""
    own_tx = not db.in_transaction
    for statement in _SCHEMA_STATEMENTS:
        try:
            db.execute(statement)
        except Exception as exc:
            hub_errors.warn("review.schema_statement", exc)
            raise
    if commit or (own_tx and db.in_transaction):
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
    """Insert an uncertain item once (deduped by kind + proposition).

    Commits only when this call owns the transaction; inside a caller-managed
    transaction (e.g. batch ingest) the insert stays part of that transaction.
    """
    own_tx = not db.in_transaction
    ensure_schema(db)
    prop = (proposition or "").strip()[:600]
    if not prop:
        return None
    try:
        cur = db.execute(
            "insert or ignore into pending_confirmations"
            "(kind,proposition,evidence,source_role,confidence,ref_table,ref_id,created_at) "
            "values(?,?,?,?,?,?,?,?)",
            (kind, prop, json.dumps(evidence or {}, ensure_ascii=False), source_role,
             float(confidence), ref_table, ref_id, time.time()),
        )
        if own_tx:
            db.commit()
    except Exception:
        if own_tx:
            db.rollback()
        raise
    return cur.lastrowid if cur.rowcount else None


def record_endorsement(db, conversation_id: str, user_row_id: int, user_text: str) -> dict | None:
    """Detect 'AI guessed + user agreed' and queue a confirmation item.

    Commits only when this call owns the transaction; inside a caller-managed
    transaction the endorsement and its queued confirmation roll back together.
    """
    own_tx = not db.in_transaction
    ensure_schema(db)
    try:
        # CC role=user can be an agent. Only explicit human provenance endorses.
        conv = db.execute("select source from conversations where id=?", (conversation_id,)).fetchone()
        if conv and conv[0] == "claude-code":
            cols = {r[1] for r in db.execute("pragma table_info(messages)")}
            if "provenance" not in cols or not db.execute(
                "select 1 from messages where id=? and conversation_id=? and role='user' and provenance='human_explicit'",
                (user_row_id, conversation_id)).fetchone():
                return None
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
        if own_tx:
            db.commit()
    except Exception:
        if own_tx:
            db.rollback()
        raise
    return {"endorsement_id": eid, "proposition": proposition, "strength": strength}


def scan_conversation(db, conversation_id: str, since_row_id: int = 0) -> list[dict]:
    """Scan user messages of a conversation for endorsements (cheap, deterministic).

    Standalone calls commit all found endorsements atomically; inside a caller's
    transaction nothing is committed here, so a later failure rolls everything back.
    """
    own_tx = not db.in_transaction
    ensure_schema(db)
    found = []
    try:
        if own_tx:
            db.execute("begin immediate")
        rows = db.execute(
            "select id, body from messages where conversation_id=? and role='user' "
            "and is_noise=0 and id>? order by id",
            (conversation_id, since_row_id),
        ).fetchall()
        for r in rows:
            res = record_endorsement(db, conversation_id, r["id"], r["body"] or "")
            if res:
                found.append(res)
        if own_tx:
            db.commit()
    except Exception:
        if own_tx:
            db.rollback()
        raise
    return found


def collect_signals(db, max_low_conf: int = 5) -> dict:
    """Enqueue uncertain signals from existing tables (bounded, idempotent)."""
    ensure_schema(db)
    added = 0
    try:
        cols = {r[1] for r in db.execute("pragma table_info(event_index)")}
        conds = ["(confidence is null or lower(confidence) in ('low','uncertain'))", "event<>''"]
        if "lifecycle" in cols:
            conds.append("coalesce(lifecycle,'active')='active'")
        if "evidence_provenance" in cols:
            conds.append("coalesce(evidence_provenance,'') not in ('programmatic','system','unknown')")
        rows = db.execute(
            "select id, event, quote, confidence, stated_at from event_index where "
            + " and ".join(conds) + " order by id desc limit ?", (max_low_conf,)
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


_ORDER = ("case kind when 'endorsement' then 0 when 'conflict' then 1 "
          "when 'state_review' then 2 when 'low_confidence' then 3 else 4 end")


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
        "state_review": "状态待核", "dropped_quote": "引文未命中", "unsure": "复核存疑",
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
            if it["kind"] == "state_review" or ev.get("待核"):
                lines.append("   待核：语义含糊或证据不足，确认后才会写入状态。")
        lines.append("")
    lines.append("回法：编号 + 确认 / 不对 / 撤回；或直接把正确说法再说一遍。")
    return "\n".join(lines)


def _ready_item(row, evidence_override: dict | None) -> dict:
    item = dict(row)
    if evidence_override:
        try:
            ev = json.loads(row["evidence"] or "{}")
        except (TypeError, ValueError):
            ev = {}
        if not isinstance(ev, dict):
            ev = {}
        ev.update(evidence_override)
        item["evidence"] = ev
    return item


def answer(db, item_id: int, verdict: str, note: str = "", *, skip_writeback: bool = False,
           source: str = "human_confirmed", evidence_override: dict | None = None) -> dict:
    """Apply a decision atomically; repeated identical answers are idempotent."""
    ensure_schema(db)
    row = db.execute("select * from pending_confirmations where id=?", (item_id,)).fetchone()
    if row is None:
        return {"error": "not_found", "id": item_id}
    v = (verdict or "").strip().lower()
    v = {"yes": "confirm", "true": "confirm", "ok": "confirm",
         "no": "reject", "false": "reject", "retract": "reject"}.get(v, v)
    if v not in ("confirm", "reject", "expire"):
        return {"error": "invalid_verdict", "verdict": verdict}
    target_status = {"confirm": "confirmed", "reject": "rejected", "expire": "expired"}[v]
    if source == "critic_c" and row["status"] != "pending":
        return {"error": "already_answered", "id": item_id}
    if row["status"] != "pending":
        if row["status"] == target_status:
            return {"id": item_id, "verdict": v, "proposition": row["proposition"],
                    "writes": [], "already_answered": True, "status": row["status"]}
        if row["status"] == "expired":
            return {"error": "already_answered", "id": item_id, "status": row["status"],
                    "proposition": row["proposition"]}
    now = time.time()
    db.execute("savepoint review_answer")
    try:
        updated = db.execute(
            "update pending_confirmations set status=?, user_note=?, answered_at=? where id=? and status=?",
            (target_status, (note or "")[:1000], now, item_id, row["status"]),
        )
        if not updated.rowcount:
            db.execute("release review_answer")
            return {"error": "already_answered", "id": item_id}
        if row["ref_table"] == "user_endorsements" and row["ref_id"]:
            if v == "confirm":
                db.execute("update user_endorsements set status='promoted', answered_at=? where id=?",
                           (now, row["ref_id"]))
            elif v == "reject":
                db.execute("update user_endorsements set status='retracted', answered_at=? where id=?",
                           (now, row["ref_id"]))
        item = _ready_item(row, evidence_override)
        if source == "critic_c" and evidence_override and v == "confirm":
            db.execute("update pending_confirmations set evidence=? where id=?",
                       (json.dumps(item["evidence"], ensure_ascii=False), item_id))
        writes = []
        if not skip_writeback:
            try:
                from memory_hub.managers import hub_writeback

                writes = hub_writeback.apply_decision(
                    db, item, v, source=source, note=note,
                )
            except Exception as e:
                hub_errors.alert("review.apply_decision", e)
                raise
        if source == "critic_c" and row["kind"] == "state_review" and v == "confirm" and not writes:
            db.execute("rollback to review_answer")
            db.execute("release review_answer")
            return {"id": item_id, "error": "unverified_state"}
        db.execute("release review_answer")
    except Exception:
        db.execute("rollback to review_answer")
        db.execute("release review_answer")
        raise
    return {"id": item_id, "verdict": v, "proposition": row["proposition"],
            "writes": writes, "status": target_status}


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
