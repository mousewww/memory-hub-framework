#!/usr/bin/env python3
"""Structured event semantics (A), impact grading (B) and safety adjudication.

This module is the single decision point shared by ``hub_profile.apply_impact``
and ``pipeline.state_maint.process_events``.  It classifies the *verbatim user
quote* (not the model's event summary) into an explicit statement type and
subject, then grades the impact.  Only a strong, self-attributed, occurred
statement backed by a verbatim user message may reach state writes; ambiguous
or weak candidates are routed to review, and negated / hypothetical / relayed /
question / other-person statements never become profile facts or intents.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any

from memory_hub.core import hub_errors

SCHEMA = """
CREATE TABLE IF NOT EXISTS state_routing_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  event_id INTEGER,
  event_uid TEXT NOT NULL DEFAULT '',
  conversation_id TEXT NOT NULL DEFAULT '',
  event TEXT NOT NULL DEFAULT '',
  quote TEXT NOT NULL DEFAULT '',
  statement_type TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL DEFAULT '',
  impact TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL DEFAULT '',
  confidence REAL NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  topics TEXT NOT NULL DEFAULT '[]',
  basis TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_state_routing_uid
  ON state_routing_log(conversation_id, event_uid) WHERE event_uid<>'';
CREATE INDEX IF NOT EXISTS idx_state_routing_at ON state_routing_log(at DESC);
"""

_TOPIC_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("onboarding", re.compile(r"入职|到岗|报到|转正")),
    ("resignation", re.compile(r"离职|辞职|辞退|被解雇|解雇|被开除|开除|解除劳动|跳槽|换工作")),
    ("move", re.compile(r"搬家|搬入|搬到|搬去|搬至|搬进|搬回|入住|住进|乔迁|定居")),
    ("major", re.compile(r"结婚|离婚|买房|卖房|创业|移民|回国|长期移居|换城市")),
)
TRIVIAL_RE = re.compile(
    r"打车|早餐|早饭|午饭|晚餐|外卖|买菜|散步|遛弯|天气|洗澡|睡觉|理发|取快递|"
    r"咖啡|奶茶|地铁|公交|加油|洗车|taxi|breakfast|coffee",
    re.I,
)
FOCUS_RE = re.compile(
    r"最近|近期|这段时间|正在|开始|投入|研究|关注|学习|在做|迷上|感兴趣|试了试|"
    r"玩起了|读了起来|recently|currently|looking into",
    re.I,
)
_CONCERN_RE = re.compile(r"担心|担忧|害怕|焦虑|发愁|顾虑|不安|纠结|怕")
_QUESTION_RE = re.compile(
    r"[?？]|(?:吗|呢)\s*[。.!！~～]*$|^(?:是不是|是否|要不要|该不该|会不会|能不能|有没有|"
    r"为什么|怎么|如何|什么|哪)|(?:是不是|是否|要不要|该不该|会不会|能不能|有没有)"
)
_RELAY_RE = re.compile(
    r"(?:听说|据说|有人说|别人说|朋友说|同事说|领导说|网上说|新闻说|AI说|助手说|"
    r"他说|她说|转述|转发)"
)
_OTHER_RE = re.compile(
    r"(?:我(?:的)?)?(?:朋友|同事|同学|家人|亲戚|邻居|室友|领导|老板|男友|女友|对象|"
    r"爸爸|妈妈|父亲|母亲|父母|老公|老婆|丈夫|妻子|儿子|女儿|孩子|"
    r"哥哥|姐姐|弟弟|妹妹|爸|妈|哥|姐|弟|妹|爷爷|奶奶|外公|外婆|"
    r"别人|他人|有人|大家|对方|(?<!其)他|她)"
    r"[^，。；,;\n]{0,16}(?:已经|刚|刚刚|正式|昨天|今天|上周|去年)?[^，。；,;\n]{0,8}"
    r"(?:离职|辞职|入职|跳槽|换工作|搬家|搬入|搬到|搬去|搬进|入住|住进|结婚|离婚|买房|卖房|"
    r"被辞退|辞退|被开除|开除|被解雇|解雇)"
)
_SELF_RE = re.compile(
    r"(?:^|[，。；,;\s])我(?!的?(?:朋友|同事|同学|家人|亲戚|邻居|室友|领导|老板|男友|女友|"
    r"对象|爸爸|妈妈|父亲|母亲|父母|老公|老婆|丈夫|妻子|儿子|女儿|孩子|"
    r"哥哥|姐姐|弟弟|妹妹|爸|妈|哥|姐|弟|妹|爷爷|奶奶|外公|外婆|"
    r"别人|他人|有人|大家|对方|(?<!其)他|她))[^，。；,;\n]{0,10}"
    r"(?:离职|辞职|入职|跳槽|换工作|搬家|搬入|搬到|搬去|搬进|入住|住进|结婚|离婚|买房|卖房|"
    r"被辞退|辞退|被开除|开除|被解雇|解雇)"
)
_HYPO_RE = re.compile(
    r"如果|要是|假如|假设|万一|若是|倘若|即使|哪怕|就算|不管|无论|将来|以后|未来|到时候|"
    r"[\u4e00-\u9fff]{1,8}了也(?:不|没|难|很|还是|照样|一样|未必)|"
    r"(?:担心|害怕|焦虑|发愁|顾虑|怕)[^。；\n]{0,30}(?:离职|辞职|入职|搬家|辞退|被辞退|"
    r"难找|不好找|怎么办)"
)
_HEDGE_RE = re.compile(r"可能|也许|大概|估计|或许|说不准|不确定|好像|似乎")
_NEG_RE = re.compile(
    r"(?:并?没有|并?没|并未|未|尚未|还没|并不|不是|从不|从来没有|从没|不再|不会|"
    r"不打算|不想|不准备|不计划|别(?:再)?)"
    r"(?:有|再|打算|想|准备|计划|要|会|曾|曾经|已经|正式|真的|其实)?"
    r"[^，。；,;\n]{0,5}(?:离职|辞职|入职|搬家|搬入|搬到|搬去|入住|住进|跳槽|换工作|辞退)"
)
_INTENT_RE = re.compile(
    r"打算|准备|计划|考虑|犹豫|希望|想要|意向|有意|琢磨|筹划|预计|预期|决定|"
    r"想(?!起)|要(?:去|从|在)?[^，。；,;\n]{0,8}(?:离职|辞职|入职|搬家|入住|搬到|搬入)"
)
_FUTURE_RE = re.compile(
    r"明天|后天|下周|下个月|下月|明年|年底|年后|月底|将来|以后|未来|即将|马上|"
    r"等到|等[^，。；,;\n]{0,6}(?:再|就)"
)
_PAST_RE = re.compile(
    r"已经|已(?:经)?(?:正式)?|刚(?:刚)?|刚刚|今天|昨天|前天|上周|上个月|去年|本月|"
    r"这周|正式|办完|完成|到岗|报到|入职第"
)
_OCCURRED_RE = re.compile(
    _PAST_RE.pattern + r"|(?:离职|辞职|入职|搬家|搬入|搬到|搬去|搬进|入住|住进|结婚|"
    r"离婚|买房|卖房|到岗|报到)了|搬到了|住进了|被辞退|遭辞退|被开除|被解雇|被裁了"
)
_PROCESS_RE = re.compile(
    r"(?:申请|提出|提交|递交|在走|走完|办理中)[^，。；,;\n]{0,8}(?:离职|辞职)|"
    r"(?:离职|辞职)[^，。；,;\n]{0,6}(?:申请|流程|手续)(?:中|还没|未)?|"
    r"准备|打算|计划|考虑|想"
)
_COMPLETED_RE = re.compile(r"办完|已完成|批准了|通过了|正式离职了|已经离职")

_ALLOWED_TYPES = ("occurred", "intent", "negated", "hypothetical", "relayed", "question", "uncertain")
_KNOWN_KINDS = ("fact", "result", "decision", "plan", "hypothesis", "relay_ai", "ai_analysis")
_MANAGED_TOPICS = ("onboarding", "resignation", "move")


_SCHEMA_STATEMENTS = tuple(s.strip() for s in SCHEMA.split(";") if s.strip())


def ensure_schema(db: sqlite3.Connection) -> None:
    for statement in _SCHEMA_STATEMENTS:
        db.execute(statement)


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _norm_evidence(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).strip("\"'“”‘’「」『』").lower()


def _norm_kind(kind: Any) -> str:
    return str(kind or "").strip().lower()


def detect_topics(text: str) -> list[str]:
    out: list[str] = []
    s = text or ""
    for name, rx in _TOPIC_RES:
        if rx.search(s) and name not in out:
            out.append(name)
    return out


def semantic_payload(ev: dict) -> str:
    """Capture optional structured semantics emitted by the extractor (additive)."""
    raw = ev.get("semantic")
    obj: dict = dict(raw) if isinstance(raw, dict) else {}
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                obj.update(parsed)
        except (TypeError, ValueError):
            obj["raw"] = raw[:200]
    for key in ("statement_type", "subject", "polarity", "time_status"):
        if ev.get(key) not in (None, "") and key not in obj:
            obj[key] = ev.get(key)
    return json.dumps(obj, ensure_ascii=False)[:500] if obj else ""


def _parse_structured(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return {}
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    if not isinstance(raw, dict):
        return {}
    type_map = {
        "occurred": "occurred", "fact": "occurred", "已发生": "occurred", "发生": "occurred",
        "intent": "intent", "plan": "intent", "意向": "intent", "计划": "intent",
        "negated": "negated", "negation": "negated", "否定": "negated",
        "hypothetical": "hypothetical", "hypothesis": "hypothetical", "假设": "hypothetical",
        "relayed": "relayed", "relay": "relayed", "转述": "relayed",
        "question": "question", "疑问": "question",
        "uncertain": "uncertain", "ambiguous": "uncertain", "含糊": "uncertain", "不确定": "uncertain",
    }
    subject_map = {
        "self": "self", "本人": "self", "自己": "self", "用户": "self",
        "other": "other", "他人": "other", "别人": "other",
        "unknown": "unknown", "未知": "unknown", "": "unknown",
    }
    raw_type = raw.get("statement_type") or raw.get("semantic_type") or raw.get("type") or raw.get("类型")
    raw_subject = raw.get("subject") or raw.get("主体")
    raw_polarity = raw.get("polarity") or raw.get("极性")
    out: dict[str, Any] = {}
    t = type_map.get(str(raw_type or "").strip().lower()) or type_map.get(str(raw_type or "").strip())
    if t:
        out["statement_type"] = t
    subj = subject_map.get(str(raw_subject or "").strip().lower())
    if subj is None:
        subj = subject_map.get(str(raw_subject or "").strip())
    if subj and subj != "unknown":
        out["subject"] = subj
    pol = str(raw_polarity or "").strip().lower()
    if pol in ("negated", "negative", "否定", "负向"):
        out["polarity"] = "negated"
    elif pol in ("positive", "affirmative", "肯定", "正向"):
        out["polarity"] = "positive"
    return out


def classify_statement(event: str, quote: str, kind: str = "", structured: Any = None,
                       confidence: Any = "") -> dict[str, Any]:
    """Classify the user quote into occurred/intent/negated/hypothetical/relayed/question/uncertain."""
    event_s = _clean(event)
    quote_s = _clean(quote)
    has_quote = bool(quote_s)
    text = quote_s or event_s
    combined = f"{quote_s} {event_s}".strip()
    st = _parse_structured(structured)
    kind_n = _norm_kind(kind)
    q_topics = detect_topics(quote_s)
    e_topics = detect_topics(event_s)
    topics = q_topics if has_quote else (e_topics or q_topics)

    subject = "self"
    reason_bits: list[str] = []
    if _OTHER_RE.search(text) and not _SELF_RE.search(text):
        subject = "other"
        reason_bits.append("other_person_subject")
    if st.get("subject") == "other":
        subject = "other"
        reason_bits.append("structured_other_subject")

    concern = bool(_CONCERN_RE.search(combined))
    focus = bool(FOCUS_RE.search(combined))
    if _HYPO_RE.search(text) and re.search(r"难|不容易|不好|怎么办|找不到|不好找", text):
        concern = True

    stype: str | None = None
    if kind_n in ("relay_ai", "ai_analysis") or _RELAY_RE.search(text) or st.get("statement_type") == "relayed":
        stype = "relayed"
        reason_bits.append("relayed_or_ai_source")
    elif _QUESTION_RE.search(text):
        stype = "question"
        reason_bits.append("question_form")
    elif st.get("polarity") == "negated" or st.get("statement_type") == "negated" or _NEG_RE.search(text):
        stype = "negated"
        reason_bits.append("explicit_negation")
    elif _HYPO_RE.search(text) or st.get("statement_type") == "hypothetical":
        stype = "hypothetical"
        reason_bits.append("hypothetical_or_concern")
    elif _HEDGE_RE.search(text) or st.get("statement_type") == "uncertain":
        stype = "uncertain"
        reason_bits.append("hedged_statement")
    elif _PROCESS_RE.search(text) and not _COMPLETED_RE.search(text):
        stype = "intent"
        reason_bits.append("process_or_plan_phrase")
    elif _INTENT_RE.search(text) or st.get("statement_type") == "intent":
        stype = "intent"
        reason_bits.append("intent_cue")
    elif _FUTURE_RE.search(text) and not _PAST_RE.search(text):
        stype = "intent"
        reason_bits.append("future_time_cue")
    elif _OCCURRED_RE.search(text):
        stype = "occurred"
        reason_bits.append("occurred_cue")
    elif st.get("statement_type") == "occurred":
        stype = "uncertain"
        reason_bits.append("structured_occurred_unconfirmed")
    elif focus:
        stype = "occurred"
        reason_bits.append("focus_statement")
    elif q_topics or e_topics:
        stype = "uncertain"
        reason_bits.append("core_topic_without_clear_status")
    else:
        stype = "uncertain"
        reason_bits.append("no_semantic_signal")

    if kind_n in ("plan", "hypothesis"):
        if stype == "occurred":
            stype = "uncertain"
            reason_bits.append("kind_status_conflict")
        elif stype == "uncertain":
            stype = "intent" if kind_n == "plan" else "hypothetical"
            reason_bits.append(f"kind_{kind_n}")
    elif kind_n in ("relay_ai", "ai_analysis"):
        stype = "relayed"
    elif st.get("statement_type") == "occurred" and stype == "occurred":
        reason_bits.append("structured_occurred_confirmed")

    if not text:
        stype = "uncertain"
        reason_bits.append("empty_statement")
    return {
        "statement_type": stype or "uncertain",
        "subject": subject,
        "polarity": "negated" if stype == "negated" else "positive",
        "has_quote": has_quote,
        "topics": topics,
        "event_topics": e_topics,
        "concern": concern,
        "focus": focus,
        "kind": kind_n,
        "reason": ",".join(dict.fromkeys(reason_bits)),
    }


def confidence_info(confidence: Any) -> tuple[str, float]:
    if isinstance(confidence, (int, float)):
        value = float(confidence)
        if value >= 0.85:
            return "high", value
        if value >= 0.55:
            return "medium", value
        return "low", value
    raw = str(confidence or "").strip().lower()
    if not raw:
        return "medium", 0.6
    if raw in ("high", "高", "strong"):
        return "high", 0.95
    if raw in ("medium", "中", "mid"):
        return "medium", 0.7
    if raw in ("low", "低", "weak", "uncertain"):
        return "low", 0.3
    try:
        value = float(raw)
        return confidence_info(value)
    except ValueError:
        return "low", 0.3


def _decision(semantic: dict[str, Any], impact: str, action: str, *, category: str = "",
              state_topic: str = "", strong: bool = False, confidence: float = 0.5,
              reason: str = "") -> dict[str, Any]:
    return {
        "semantic": semantic,
        "impact": impact,
        "action": action,
        "category": category,
        "state_topic": state_topic,
        "strong": strong,
        "confidence": confidence,
        "reason": reason,
        "topics": semantic.get("topics") or [],
    }


def adjudicate(event: str, quote: str = "", kind: str = "", confidence: Any = "",
               source: str = "user", structured: Any = None,
               quote_verified: bool = True) -> dict[str, Any]:
    """Single safety/impact ruling for one event; no database writes."""
    sem = classify_statement(event, quote, kind, structured, confidence)
    _level, conf_num = confidence_info(confidence)
    weak = conf_num < 0.55
    kind_n = _norm_kind(kind)
    if source and source != "user":
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="non_user_source")
    if kind_n and kind_n not in _KNOWN_KINDS:
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="unknown_event_kind")
    stype = sem["statement_type"]
    subject = sem["subject"]
    q_topics = sem["topics"]
    e_topics = sem["event_topics"]
    combined_topics = list(dict.fromkeys(q_topics + e_topics))
    managed = [t for t in q_topics if t in _MANAGED_TOPICS]
    event_managed = [t for t in combined_topics if t in _MANAGED_TOPICS]

    if subject == "other":
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="other_person_statement")
    if stype == "relayed":
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="relayed_statement")
    if stype == "question":
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="question_statement")
    if stype == "negated":
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="negated_statement")
    if stype == "hypothetical":
        if sem["concern"]:
            return _decision(sem, "recent_focus", "focus", category="concern",
                             confidence=min(conf_num, 0.6), reason="hypothetical_concern")
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="hypothetical_statement")
    if stype == "intent":
        if TRIVIAL_RE.search(quote or event) and not combined_topics:
            return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="trivial_daily_intent")
        if combined_topics or sem["focus"] or sem["concern"] or _INTENT_RE.search(quote or event):
            return _decision(sem, "recent_focus", "focus", category="intent",
                             confidence=min(conf_num, 0.7), reason="time_windowed_intent")
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="no_profile_intent")

    if stype == "occurred":
        if TRIVIAL_RE.search(quote or event) and not q_topics:
            return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="daily_trivia")
        if q_topics or event_managed:
            if q_topics and e_topics and not set(q_topics) & set(e_topics):
                return _decision(sem, "uncertain", "review", confidence=min(conf_num, 0.4),
                                 reason="quote_event_topic_mismatch")
            if not q_topics:
                return _decision(sem, "uncertain", "review", confidence=min(conf_num, 0.4),
                                 reason="event_topic_not_supported_by_quote")
            if not sem["has_quote"] or not quote_verified:
                return _decision(sem, "uncertain", "review", confidence=min(conf_num, 0.4),
                                 reason="quote_not_verified")
            if weak:
                return _decision(sem, "uncertain", "review", confidence=conf_num,
                                 reason="weak_confidence_candidate")
            if managed or event_managed:
                if len(managed) != 1 or (managed and "major" in q_topics):
                    return _decision(sem, "uncertain", "review", confidence=min(conf_num, 0.4),
                                     reason="ambiguous_state_topic")
                topic = managed[0]
                return _decision(sem, "core_profile", "state", state_topic=topic, strong=True,
                                 confidence=max(conf_num, 0.9), reason="verified_occurred_self_fact")
            return _decision(sem, "core_profile", "review", confidence=min(conf_num, 0.6),
                             reason="core_fact_needs_review")
        if sem["focus"]:
            return _decision(sem, "recent_focus", "focus", category="interest",
                             confidence=min(conf_num, 0.8), reason="recent_focus_signal")
        return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="no_profile_signal")

    # uncertain semantic type
    if combined_topics or event_managed:
        return _decision(sem, "uncertain", "review", confidence=min(conf_num, 0.4),
                         reason="ambiguous_core_candidate")
    if sem["focus"] or sem["concern"]:
        category = "concern" if sem["concern"] else "interest"
        return _decision(sem, "recent_focus", "focus", category=category,
                         confidence=min(conf_num, 0.6), reason="uncertain_focus_signal")
    return _decision(sem, "trivial", "ignore", confidence=conf_num, reason="no_profile_signal")


def _safe_context(quote: str, body: str) -> bool:
    """Do not let a fragment drop a question, negation, intent or another subject."""
    if quote.strip() == body.strip() or not detect_topics(quote):
        return True
    part = classify_statement("", quote, "fact")
    if part["statement_type"] != "occurred":
        return True
    full = classify_statement("", body, "fact")
    return full["subject"] == "self" and full["statement_type"] == "occurred"


def verify_quote(db: sqlite3.Connection, conversation_id: str, row_ids: Any, quote: str) -> dict[str, Any] | None:
    """Re-verify at write time that quote is verbatim inside a user message row."""
    qn = _norm_evidence(quote)
    if len(qn) < 2:
        return None
    ids = row_ids
    if isinstance(ids, str):
        try:
            ids = json.loads(ids or "[]")
        except (TypeError, ValueError):
            ids = []
    if not isinstance(ids, list):
        ids = []
    clean_ids: list[int] = []
    for rid in ids:
        try:
            clean_ids.append(int(rid))
        except (TypeError, ValueError):
            continue
    mcols = {r[1] for r in db.execute("pragma table_info(messages)")}
    prov = "coalesce(m.provenance,'')" if "provenance" in mcols else "''"
    cols = f"m.id,m.conversation_id,m.role,m.body,m.created_at,c.source,{prov} as provenance"
    base = " from messages m left join conversations c on c.id=m.conversation_id "

    def field(r, name, idx):
        try:
            return r[name]
        except (KeyError, IndexError, TypeError):
            return r[idx]

    def eligible(r):
        role = field(r, "role", 2)
        source = field(r, "source", 5)
        rprov = field(r, "provenance", 6) or ""
        if role != "user":
            return False
        if source == "claude-code" and rprov != "human_explicit":
            return False
        return True

    if clean_ids:
        marks = ",".join("?" for _ in clean_ids)
        rows = db.execute(
            f"select {cols}{base}where coalesce(m.is_noise,0)=0 and m.id in ({marks}) order by m.id",
            tuple(clean_ids),
        ).fetchall()
        for r in rows:
            body = field(r, "body", 3)
            conv = field(r, "conversation_id", 1)
            if not eligible(r) or (conversation_id and conv != conversation_id):
                continue
            if qn in _norm_evidence(body) and _safe_context(quote, body):
                return {"row_id": field(r, "id", 0), "conversation_id": conv, "body": body,
                        "created_at": field(r, "created_at", 4), "quote": quote}
        # An explicit pointer that mismatches must not silently bind to another row.
        return None
    rows = db.execute(
        f"select {cols}{base}where m.conversation_id=? and m.role='user' "
        "and coalesce(m.is_noise,0)=0 order by m.id desc",
        (conversation_id,),
    ).fetchall()
    for r in rows:
        body = field(r, "body", 3)
        if eligible(r) and qn in _norm_evidence(body) and _safe_context(quote, body):
            return {"row_id": field(r, "id", 0), "conversation_id": field(r, "conversation_id", 1),
                    "body": body, "created_at": field(r, "created_at", 4), "quote": quote}
    return None


def log_routing(db: sqlite3.Connection, *, event_id: int | None, event_uid: str,
                conversation_id: str, event: str, quote: str, decision: dict[str, Any],
                verified_row_id: int | None = None) -> None:
    """Persist the semantic grade + safety ruling (idempotent per event identity)."""
    sem = decision.get("semantic") or {}
    basis = {
        "semantic": sem,
        "impact": decision.get("impact"),
        "action": decision.get("action"),
        "reason": decision.get("reason"),
        "confidence": decision.get("confidence"),
        "state_topic": decision.get("state_topic") or "",
        "quote_verified": verified_row_id is not None,
        "verified_row_id": verified_row_id,
    }
    uid = (event_uid or "")[:64]
    try:
        if not uid:
            exists = db.execute(
                "select 1 from state_routing_log where conversation_id=? and event_uid='' and event_id=?",
                (conversation_id or "", event_id),
            ).fetchone()
            if exists:
                return
        db.execute(
            "insert or ignore into state_routing_log(at,event_id,event_uid,conversation_id,event,quote,"
            "statement_type,subject,impact,action,confidence,reason,topics,basis) "
            "values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), event_id, uid, (conversation_id or "")[:512], (event or "")[:600],
             (quote or "")[:800], str(sem.get("statement_type") or ""), str(sem.get("subject") or ""),
             str(decision.get("impact") or ""), str(decision.get("action") or ""),
             float(decision.get("confidence") or 0), str(decision.get("reason") or "")[:300],
             json.dumps(decision.get("topics") or [], ensure_ascii=False)[:500],
             json.dumps(basis, ensure_ascii=False)[:4000]),
        )
    except sqlite3.Error as exc:
        hub_errors.warn("state_policy.log_routing", exc)


def is_self_occurred(text: str, topic: str | None = None) -> bool:
    sem = classify_statement("", text, "fact")
    if sem["statement_type"] != "occurred" or sem["subject"] != "self":
        return False
    return not topic or topic in (sem.get("topics") or [])
