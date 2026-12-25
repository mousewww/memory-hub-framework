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


def ensure_schema(db, commit: bool = False) -> None:
    db.executescript(SCHEMA)
    if commit:
        db.commit()


def classify_event(text: str) -> dict:
    """Deterministic impact grading. No personal vocabulary is hardcoded."""
    s = (text or "").strip()
    if not s:
        return {"impact": "trivial", "reason": "empty", "confidence": 1.0}
    if _TRIVIAL.search(s) and not _CORE.search(s) and not _FOCUS.search(s):
        return {"impact": "trivial", "reason": "daily_trivia", "confidence": 0.99}

    has_core = bool(_CORE.search(s))
    fact = bool(_FACT.search(s))
    intent = bool(_INTENT.search(s))
    focus = bool(_FOCUS.search(s))

    if has_core and fact and not intent and not _NEG.search(s):
        return {"impact": "core_profile", "reason": "explicit_life_change", "confidence": 0.92}
    if has_core and (intent or _NEG.search(s) or not fact):
        return {"impact": "recent_focus", "reason": "core_intent_or_uncertain_phrasing",
                "confidence": 0.72 if intent else 0.5, "category": "intent"}
    if focus:
        return {"impact": "recent_focus", "reason": "recent_focus_signal", "confidence": 0.8,
                "category": "interest"}
    return {"impact": "trivial", "reason": "no_profile_signal", "confidence": 0.9}


def log_impact(db, event_id: int | None, conversation_id: str, grade: dict) -> None:
    ensure_schema(db)
    db.execute(
        "insert into profile_impacts(event_id,conversation_id,impact,reason,confidence,created_at) "
        "values(?,?,?,?,?,?)",
        (event_id, conversation_id or "", grade["impact"], grade.get("reason", ""),
         float(grade.get("confidence", 0.5)), time.time()),
    )
    db.commit()


def upsert_focus(db, topic: str, category: str, evidence: dict | None = None,
                 stated_at: float | None = None, status: str = "active") -> int:
    """Add/refresh a time-windowed recent focus item with verbatim evidence."""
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
                 stated_at: float | None = None) -> dict:
    """Route one event by impact; uncertain core signals go to critic (C)."""
    from memory_hub.managers import hub_review

    ensure_schema(db)
    grade = classify_event(event + " " + (quote or ""))
    log_impact(db, event_id, conversation_id, grade)
    impact = grade["impact"]
    if impact == "trivial":
        return {"impact": impact, "changed": False, "reason": grade["reason"]}

    if impact == "recent_focus":
        rid = upsert_focus(db, event[:120], grade.get("category", "interest"),
                           evidence={"row_id": row_id, "quote": (quote or "")[:300], "at": stated_at},
                           stated_at=stated_at)
        return {"impact": impact, "changed": True, "focus_id": rid, "reason": grade["reason"]}

    # core_profile or uncertain core-level signal -> ask critic C to re-verify
    ev = {"row_id": row_id, "quote": (quote or "")[:300], "at": stated_at,
          "conversation_id": conversation_id, "grade": grade}
    item_id = hub_review.enqueue(
        db, "profile_review", event[:600], evidence=ev,
        source_role="profile_synthesizer", confidence=float(grade.get("confidence", 0.5)),
    )
    return {"impact": impact, "changed": False, "queued_for_critic": bool(item_id),
            "review_id": item_id, "reason": grade["reason"]}
