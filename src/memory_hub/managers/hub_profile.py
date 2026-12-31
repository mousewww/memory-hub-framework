#!/usr/bin/env python3
"""Event impact grading + two-layer profile (core_profile / recent_focus).

Writing path rule:
  trivial       -> daily trivia (taxi, breakfast, ...): never touches the profile
  recent_focus  -> recent interest / intention / active topic (time-windowed)
  core_profile  -> major life change (job, residence, ...): high bar, versioned
  uncertain     -> core-level signal without clear evidence: escalate to critic (C)

Reading path rule:
  default chat context = core_profile + active recent_focus only;
  specific questions drill down into the pyramid / original messages.
"""
from __future__ import annotations

import json
import re
import time

from memory_hub import hub_config
from memory_hub.core import hub_errors

SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_impacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER,
    conversation_id TEXT NOT NULL DEFAULT '',
    impact TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 1.0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_impacts_conv ON profile_impacts(conversation_id);

CREATE TABLE IF NOT EXISTS recent_focus (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'interest',
    evidence TEXT NOT NULL DEFAULT '[]',
    stated_at REAL,
    effective_from REAL,
    valid_to REAL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL,
    UNIQUE(topic, category)
);
CREATE INDEX IF NOT EXISTS idx_focus_status ON recent_focus(status, effective_from DESC);
"""

_TRIVIAL = re.compile(
    r"打车|早餐|早饭|午饭|晚餐|外卖|买菜|散步|遛弯|天气|洗澡|睡觉|理发|取快递|"
    r"咖啡|奶茶|地铁|公交|加油|洗车|taxi|breakfast|coffee",
    re.I,
)
_CORE = re.compile(
    r"离职|入职|跳槽|换工作|辞职|被辞退|搬家|搬入|搬到了|搬去|搬至|住进了|入住|"
    r"换城市|定居|结婚|离婚|创业|移民|回国|买房|卖房|长期移居|quit|resign|moved to|joined",
    re.I,
)
_FACT = re.compile(
    r"(?:已|已经|今天|昨天|上周|本月|正式|办完|完成|确认|了$|入职了|离职了|搬到了|入住了)",
    re.I,
)
_INTENT = re.compile(
    r"想|打算|准备|计划|考虑|可能|如果|要不要|正在看|在找|犹豫|考虑中|wanna|planning to",
    re.I,
)
_FOCUS = re.compile(
    r"最近|近期|这段时间|正在|开始|投入|研究|关注|学习|在做|迷上|感兴趣|试了试|"
    r"玩起了|读了起来|recently|currently|looking into",
    re.I,
)
_NEG = re.compile(r"不|没|不是|别|取消|放弃|没去|没成", re.I)


_SCHEMA_STATEMENTS = tuple(s.strip() for s in SCHEMA.split(";") if s.strip())


def ensure_schema(db, commit: bool = False) -> None:
    for statement in _SCHEMA_STATEMENTS:
        db.execute(statement)
    if commit:
        db.commit()


def classify_event(text: str, *, quote: str | None = None, kind: str = "",
                   confidence: object = "", structured: object = None) -> dict:
    """Deterministic impact grading backed by the shared semantic policy."""
    from memory_hub.managers import hub_state_policy

    q = text if quote is None else quote
    dec = hub_state_policy.adjudicate(text, q, kind, confidence, source="user",
                                      structured=structured, quote_verified=True)
    sem = dec["semantic"]
    return {
        "impact": dec["impact"],
        "reason": f"{dec['reason']}:{sem.get('statement_type', '')}:{sem.get('subject', '')}",
        "confidence": dec.get("confidence", 0.5),
        "category": dec.get("category") or ("intent" if sem.get("statement_type") == "intent" else "interest"),
        "action": dec.get("action"),
        "statement_type": sem.get("statement_type"),
        "subject": sem.get("subject"),
        "topics": dec.get("topics") or [],
        "decision": dec,
    }


def log_impact(db, event_id: int | None, conversation_id: str, grade: dict, *,
               commit: bool = True, ensure: bool = True) -> None:
    if ensure:
        ensure_schema(db)
    db.execute(
        "insert into profile_impacts(event_id,conversation_id,impact,reason,confidence,created_at) "
        "values(?,?,?,?,?,?)",
        (event_id, conversation_id or "", grade["impact"], grade.get("reason", ""),
         float(grade.get("confidence", 0.5)), time.time()),
    )
    if commit:
        db.commit()


def upsert_focus(db, topic: str, category: str, evidence: dict | None = None,
                 stated_at: float | None = None, status: str = "active", *,
                 commit: bool = True, ensure: bool = True) -> int:
    """Add/refresh a time-windowed recent focus item with verbatim evidence."""
    if ensure:
        ensure_schema(db)
    t = (topic or "").strip()[:200]
    if not t:
        return 0
    now = time.time()
    prev = db.execute(
        "select id, evidence from recent_focus where topic=? and category=?", (t, category)
    ).fetchone()
    ev = []
    if prev and prev["evidence"]:
        try:
            ev = json.loads(prev["evidence"])
        except Exception:
            ev = []
    if evidence:
        sig = json.dumps(evidence, ensure_ascii=False, sort_keys=True)
        if sig not in {json.dumps(x, ensure_ascii=False, sort_keys=True) for x in ev}:
            ev.append(evidence)
        ev = ev[-12:]
    if prev:
        db.execute(
            "update recent_focus set evidence=?, stated_at=coalesce(?,stated_at), "
            "effective_from=coalesce(effective_from,?), valid_to=null, status=? where id=?",
            (json.dumps(ev, ensure_ascii=False), stated_at, now, status, prev["id"]),
        )
        rid = prev["id"]
    else:
        cur = db.execute(
            "insert into recent_focus(topic,category,evidence,stated_at,effective_from,status,created_at) "
            "values(?,?,?,?,?,?,?)",
            (t, category, json.dumps(ev, ensure_ascii=False), stated_at, now, status, now),
        )
        rid = cur.lastrowid
    if commit:
        db.commit()
    return rid


def expire_stale(db, days: int | None = None) -> int:
    window = (days if days is not None else hub_config.FOCUS_WINDOW_DAYS) * 86400
    cutoff = time.time() - window
    n = db.execute(
        "update recent_focus set status='expired', valid_to=? "
        "where status='active' and coalesce(stated_at,effective_from,created_at) < ?",
        (time.time(), cutoff),
    ).rowcount
    if n:
        db.commit()
    return n


def active_focus(db, days: int | None = None, limit: int = 12) -> list[dict]:
    # Read paths may use a read-only connection; skip maintenance writes there.
    from memory_hub.core import fast_read
    if not fast_read.is_readonly(db):
        try:
            ensure_schema(db)
            expire_stale(db, days)
        except Exception as e:
            hub_errors.warn("profile.active_focus_expiry", e)
    try:
        rows = db.execute(
            "select topic,category,evidence,stated_at,effective_from,status from recent_focus "
            "where status='active' order by coalesce(stated_at,effective_from,created_at) desc limit ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def default_context(db, max_chars: int = 1200) -> dict:
    """The two profile blocks injected into normal conversations."""
    from memory_hub.core import fast_read
    if not fast_read.is_readonly(db):
        ensure_schema(db)
    core = db.execute("select content, updated_at from l0_profile where key='core_profile'").fetchone()
    core_text = (core["content"] if core else "")[:max_chars]
    focus = []
    for f in active_focus(db):
        focus.append({
            "topic": f["topic"],
            "category": f["category"],
            "evidence": _parse_evidence(f["evidence"]),
        })
    return {"core_profile": core_text, "recent_focus": focus}


def _parse_evidence(raw) -> list:
    if isinstance(raw, list):
        return raw
    try:
        obj = json.loads(raw or "[]")
        return obj if isinstance(obj, list) else []
    except Exception:
        return []


def render_focus_block(focus: list[dict]) -> str:
    if not focus:
        return ""
    lines = ["[近期关注（带时效，非长期标签）]"]
    for f in focus:
        lines.append(f"- {f['topic']}（{f['category']}）")
        for e in _parse_evidence(f.get("evidence"))[-2:]:
            if isinstance(e, dict) and e.get("quote"):
                lines.append(f"  证据：「{str(e['quote'])[:160]}」")
    return "\n".join(lines)


def apply_impact(db, event: str, quote: str, row_id: int | None = None,
                 conversation_id: str = "", event_id: int | None = None,
                 stated_at: float | None = None, kind: str = "",
                 confidence: object = "high") -> dict:
    """Route one event through the shared semantic policy.

    Strong occurred state facts go through the same state writer used by
    automatic maintenance; only non-state focus items and unresolved candidates
    are written here (recent_focus / critic review queue).  This keeps one
    decision path for the same fact across manual APIs and process_events.
    """
    from memory_hub.managers import hub_review, hub_state_policy

    ensure_schema(db)
    hub_state_policy.ensure_schema(db)
    verified = None
    if quote and conversation_id:
        verified = hub_state_policy.verify_quote(db, conversation_id, [row_id] if row_id else [], quote)
    decision = hub_state_policy.adjudicate(
        event, quote or event, kind, confidence, source="user", structured=None,
        quote_verified=(verified is not None) if conversation_id and quote else True,
    )
    sem = decision["semantic"]
    grade = {
        "impact": decision["impact"],
        "reason": f"{decision['reason']}:{sem.get('statement_type', '')}:{sem.get('subject', '')}",
        "confidence": decision.get("confidence", 0.5),
    }
    log_impact(db, event_id, conversation_id, grade, commit=True, ensure=False)
    hub_state_policy.log_routing(
        db, event_id=event_id, event_uid="", conversation_id=conversation_id or "",
        event=event or "", quote=quote or "", decision=decision,
        verified_row_id=verified["row_id"] if verified else None,
    )
    db.commit()
    impact = decision["impact"]
    action = decision["action"]
    if impact == "trivial" or action == "ignore":
        return {"impact": impact, "changed": False, "queued_for_critic": False,
                "action": action, "reason": decision["reason"], "semantic": sem}

    if impact == "recent_focus" or action == "focus":
        rid = upsert_focus(db, (event or quote)[:120], decision.get("category") or "interest",
                           evidence={"row_id": row_id, "quote": (quote or "")[:300], "at": stated_at,
                                     "event_id": event_id, "statement_type": sem.get("statement_type"),
                                     "action": action, "reason": decision["reason"]},
                           stated_at=stated_at, commit=True, ensure=False)
        return {"impact": impact, "changed": True, "focus_id": rid,
                "reason": decision["reason"], "action": action, "semantic": sem}

    if action == "state":
        try:
            from memory_hub.pipeline import state_maint
            synthetic = {
                "id": event_id, "conversation_id": conversation_id, "event": event,
                "entities": "[]", "status": "", "source": "user", "quote": quote or "",
                "row_ids": json.dumps([row_id] if row_id is not None else []),
                "confidence": str(confidence or "high"), "model": "", "created_at": stated_at,
                "kind": kind or "fact", "stated_at": stated_at, "event_ts": None,
                "event_uid": "", "lifecycle": "active", "semantic": "",
            }
            changes, _status = state_maint.apply_state_candidate(db, synthetic, decision, verified)
            if changes:
                db.commit()
                return {"impact": impact, "changed": True, "queued_for_critic": False,
                        "state_changes": changes, "reason": decision["reason"],
                        "action": action, "semantic": sem}
        except Exception as exc:
            hub_errors.alert("profile.apply_state", exc)
            raise

    # core_profile / uncertain candidates still unclear -> critic C re-verifies
    ev = {"row_id": row_id, "quote": (quote or "")[:300], "at": stated_at,
          "conversation_id": conversation_id, "event_id": event_id,
          "grade": grade, "semantic": sem, "topics": decision.get("topics") or [],
          "state_topic": decision.get("state_topic") or "", "needs_verification": True, "待核": True,
          "event": event or ""}
    state_topics = set(decision.get("topics") or []) | set(sem.get("event_topics") or [])
    # A state review is only meaningful when the original user quote was
    # verified at this call site; otherwise stay on the legacy generic review
    # path (which still cannot write career/life states without a verbatim,
    # occurred, self-attributed quote).
    review_kind = ("state_review" if action == "review" and verified is not None and
                   state_topics & set(hub_state_policy._MANAGED_TOPICS) else "profile_review")
    item_id = hub_review.enqueue(
        db, review_kind, (event or quote)[:600], evidence=ev,
        source_role="profile_synthesizer", confidence=float(decision.get("confidence", 0.5)),
        ref_table="event_index" if event_id else None, ref_id=event_id,
    )
    return {"impact": impact, "changed": False, "queued_for_critic": bool(item_id),
            "review_id": item_id, "reason": decision["reason"], "action": action, "semantic": sem}
