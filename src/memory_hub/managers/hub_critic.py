#!/usr/bin/env python3
"""Manager C: re-verify uncertain profile-level changes against original conversations.

Three-tier escalation (cost rises, authority stays with deterministic code + user):
  1. deterministic scan of user messages (free, fast, auditable)
  2. read-only Agent (only when tier 1 is unsure) -> multi-step evidence gathering
     with memory read tools; every quoted row_id/verbatim quote is re-verified by code
  3. human confirmation via pending_confirmations + webhook (when still unsure)
"""
from __future__ import annotations

import json
import re
import time

from memory_hub import hub_config
from memory_hub.core import hub_errors, provenance

SCHEMA = """
CREATE TABLE IF NOT EXISTS critic_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    confidence REAL NOT NULL,
    evidence TEXT NOT NULL DEFAULT '{}',
    agent_verdict TEXT,
    agent_reason TEXT,
    at REAL NOT NULL
);
"""

_NEG = re.compile(r"不是|没有|没|并不|并未|取消|放弃|误|别|否定|not|no\b", re.I)
_TOK = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_-]{2,}")
_PART_RE = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9_]+")
_STOP_WORDS = (
    "今天", "昨天", "明天", "现在", "目前", "最近", "已经", "正式", "确认", "一下",
    "自己", "这个", "那个", "什么", "怎么", "可以", "需要", "觉得", "认为", "知道",
    "告诉", "其实", "真的", "因为", "所以", "但是", "如果", "然后", "还有", "一个",
    "一些", "有点", "事情", "东西", "问题", "时候", "这样", "那样", "就是", "还是",
    "没有", "不是", "我们", "你们", "他们", "我的", "你的", "他的", "她的", "用户",
    "喜欢", "可能", "应该", "大概", "好像", "似乎", "关于", "有关", "之前", "以前",
)
_STOP_CHARS = "我你他她它的了吗呢吧啊呀哦嗯是在有和与及或也就都还又把被给从到里上下中这那哪"
_STOP_BIGRAMS = {"今天", "昨天", "明天", "现在", "目前", "最近", "已经", "正式", "确认",
                 "一下", "自己", "这个", "那个", "什么", "怎么", "可以", "需要", "觉得",
                 "认为", "知道", "告诉", "其实", "真的", "因为", "所以", "但是", "如果",
                 "然后", "还有", "一个", "一些", "有点", "事情", "东西", "问题", "时候",
                 "这样", "那样", "就是", "还是", "没有", "不是", "我们", "你们", "他们"}


def ensure_schema(db, commit: bool = False) -> None:
    for statement in (s.strip() for s in SCHEMA.split(";") if s.strip()):
        db.execute(statement)
    cols = {r[1] for r in db.execute("pragma table_info(critic_runs)")}
    for col in ("agent_verdict", "agent_reason"):
        if col not in cols:
            try:
                db.execute(f"alter table critic_runs add column {col} text")
            except Exception as e:
                hub_errors.warn("critic.migrate", e)
    if commit:
        db.commit()


def _terms(text: str) -> set[str]:
    s = (text or "").lower()
    raw = _TOK.findall(s)
    out = set(raw)
    for w in raw:
        if len(w) > 2:
            out.update(w[i:i + 2] for i in range(len(w) - 1))
    return {t for t in out if len(t) >= 2}


def _content_terms(text: str) -> set[str]:
    s = (text or "").lower()
    out: set[str] = set()
    for part in _PART_RE.findall(s):
        if part.isascii():
            if len(part) >= 2 and part not in _STOP_WORDS:
                out.add(part)
            continue
        cleaned = part
        for w in sorted(_STOP_WORDS, key=len, reverse=True):
            cleaned = cleaned.replace(w, " ")
        for chunk in cleaned.split():
            chunk = chunk.strip(_STOP_CHARS + "，。！？；：、,.!?;:()（）")
            if len(chunk) < 2:
                continue
            if len(chunk) <= 6:
                out.add(chunk)
            for i in range(len(chunk) - 1):
                g = chunk[i:i + 2]
                if g not in _STOP_BIGRAMS and not all(c in _STOP_CHARS for c in g):
                    out.add(g)
    return out


def quote_relation(proposition: str, quote: str) -> str:
    """Conservative relation of a verbatim user quote to a proposition.

    Returns 'support', 'contradict' or ''.  Keyword collisions without genuine
    content overlap never count as support; negated unrelated text never counts
    as contradiction.
    """
    from memory_hub.managers import hub_state_policy

    prop = (proposition or "").strip()
    q = (quote or "").strip()
    if not prop or not q:
        return ""
    pterms, qterms = _content_terms(prop), _content_terms(q)
    if not pterms or not qterms:
        return ""
    shared = pterms & qterms
    ptopics = set(hub_state_policy.detect_topics(prop))
    qtopics = set(hub_state_policy.detect_topics(q))
    topic_ok = bool(ptopics & qtopics)
    if ptopics:
        if qtopics and not topic_ok:
            return ""
        if not topic_ok and not shared:
            return ""
    coverage = len(shared) / max(1, len(pterms))
    if topic_ok and ("major" in ptopics or not shared):
        if coverage < 0.5:
            return ""
    # Sharing an action word cannot identify which company or destination changed.
    # Require the full grounded token (including any company/place suffix) in the quote.
    if topic_ok:
        action = r"(?:入职|加入|搬到|搬入|搬去|搬回|搬进|入住|住进|定居|离开|从)"
        suffix = r"(?:公司|科技|集团|银行|软件|工作室|公寓|小区|花园|大厦|社区|街道)"
        full = re.findall(action + r"\s*([\u4e00-\u9fffA-Za-z0-9·]{2,24}" + suffix + r")", prop)
        bare = re.findall(action + r"\s*([\u4e00-\u9fffA-Za-z0-9·]{2,12})(?=$|[，。；,;\s])", prop)
        skip = {"原", "上一家", "这家", "新", "原公司"}
        for entity in (full or bare):
            if entity not in skip and entity not in q:
                return ""
    related = topic_ok or coverage >= 0.4
    if not related:
        return ""
    sem = hub_state_policy.classify_statement("", q, "fact")
    stype, subject = sem["statement_type"], sem["subject"]
    if stype == "negated" and subject != "other":
        return "contradict"
    if subject != "self":
        return ""
    if ptopics and stype != "occurred":
        return ""
    if stype in ("negated", "hypothetical", "relayed", "question"):
        return ""
    return "support" if (topic_ok or coverage >= 0.7) else ""


def _support_ok(proposition: str, quote: str) -> bool:
    return quote_relation(proposition, quote) == "support"


def _contradict_ok(proposition: str, quote: str) -> bool:
    return quote_relation(proposition, quote) == "contradict"


def _ev_dict(item: dict) -> dict:
    ev = item.get("evidence") or {}
    if isinstance(ev, str):
        try:
            ev = json.loads(ev or "{}")
        except (TypeError, ValueError):
            ev = {}
    return ev if isinstance(ev, dict) else {}


def original_conversations(db, item: dict) -> list[str]:
    """Original conversation ids referenced by an item's evidence."""
    ev = _ev_dict(item)
    ids: list[str] = []

    def add(cid) -> None:
        s = str(cid or "").strip()
        if s and s not in ids:
            ids.append(s)

    add(ev.get("conversation_id"))
    add((ev.get("route") or {}).get("conversation_id") if isinstance(ev.get("route"), dict) else "")
    for key in ("support", "valid_evidence", "contradict"):
        for rec in ev.get(key) or []:
            if isinstance(rec, dict):
                add(rec.get("conversation_id"))
    refs = []
    if ev.get("row_id") is not None:
        refs.append(ev.get("row_id"))
    if isinstance(ev.get("row_ids"), list):
        refs.extend(ev.get("row_ids"))
    for rec in ev.get("support") or []:
        if isinstance(rec, dict) and rec.get("row_id") is not None:
            refs.append(rec.get("row_id"))
    for rid in refs[:8]:
        try:
            m = db.execute("select conversation_id from messages where id=?", (int(rid),)).fetchone()
        except (TypeError, ValueError, Exception) as exc:
            hub_errors.warn("critic.resolve_row_conv", exc)
            m = None
        if m is not None:
            add(m["conversation_id"] if hasattr(m, "keys") else m[0])
    if item.get("ref_table") == "event_index" and item.get("ref_id"):
        try:
            e = db.execute("select conversation_id from event_index where id=?",
                           (item["ref_id"],)).fetchone()
            add(e["conversation_id"] if hasattr(e, "keys") else (e[0] if e else ""))
        except Exception as exc:
            hub_errors.warn("critic.resolve_event_conv", exc)
    return ids


def _scan_user_rows(db, conversation_ids: list[str] | None, limit: int):
    prov = provenance.provenance_expr(db)
    cols = ("select m.id as id, m.conversation_id as conversation_id, m.body as body, "
            f"m.created_at as created_at, {prov} as provenance from messages m "
            "join conversations c on c.id=m.conversation_id where m.role='user' "
            f"and coalesce(m.is_noise,0)=0 and (c.source<>'claude-code' or {prov}='human_explicit') ")
    if conversation_ids:
        ph = ",".join("?" for _ in conversation_ids)
        return db.execute(cols + f"and m.conversation_id in ({ph}) order by m.id desc limit ?",
                          (*conversation_ids, max(int(limit), 200))).fetchall()
    return db.execute(cols + "order by m.id desc limit ?", (limit,)).fetchall()


def gather_evidence(db, proposition: str, limit: int = 60,
                    conversation_ids: list[str] | None = None) -> dict:
    """Scan original-conversation user quotes; keyword collisions never support."""
    terms = sorted(_content_terms(proposition))
    if not terms:
        return {"support": [], "contradict": [], "terms": []}
    rows = _scan_user_rows(db, conversation_ids, limit)
    support, contradict = [], []
    for r in rows:
        body = (r["body"] or "").strip()
        if not body or len(body) > 2000:
            continue
        rel = quote_relation(proposition, body)
        if not rel:
            continue
        rec = {"row_id": r["id"], "conversation_id": r["conversation_id"],
               "quote": body[:300], "created_at": r["created_at"],
               "relation": rel, "hits": 2 if rel == "support" else 1}
        (support if rel == "support" else contradict).append(rec)
    support.sort(key=lambda x: (-x["hits"], -x["row_id"]))
    contradict.sort(key=lambda x: (-x["hits"], -x["row_id"]))
    return {"support": support[:5], "contradict": contradict[:5], "terms": terms[:20]}


_TOPIC_KEYWORDS = {
    "onboarding": ("入职", "到岗", "报到", "转正"),
    "resignation": ("离职", "辞职", "辞退", "解雇", "开除", "解除劳动"),
    "move": ("搬家", "搬入", "搬到", "搬去", "搬进", "搬回", "入住", "住进", "定居"),
}


def gather_state_evidence(db, item: dict, limit: int = 120) -> dict:
    """Semantic scan for state_review: prefer the original conversation's quotes."""
    from memory_hub.managers import hub_state_policy

    ev = _ev_dict(item)
    topics = list(ev.get("topics") or [])
    if ev.get("state_topic"):
        topics.append(ev["state_topic"])
    keywords = []
    for t in topics:
        keywords.extend(_TOPIC_KEYWORDS.get(t, ()))
    if not keywords:
        topics = list(hub_state_policy.detect_topics(item.get("proposition") or ""))
        keywords = [k for t in topics for k in _TOPIC_KEYWORDS.get(t, ())]
    if not keywords:
        keywords = []
    rows = _scan_user_rows(db, original_conversations(db, item), limit)
    prop = str(item.get("proposition") or "")
    support, contradict = [], []
    for r in rows:
        body = (r["body"] or "").strip()
        if not body or (keywords and not any(k in body for k in keywords)):
            continue
        sem = hub_state_policy.classify_statement(body, body, "fact")
        rel = quote_relation(prop, body)
        rec = {"row_id": r["id"], "conversation_id": r["conversation_id"],
               "quote": body[:300], "created_at": r["created_at"],
               "statement_type": sem["statement_type"], "subject": sem["subject"]}
        if sem["statement_type"] == "occurred" and sem["subject"] == "self" and rel == "support":
            if rec not in support:
                support.append(rec)
        elif sem["statement_type"] == "negated" and rel == "contradict":
            if rec not in contradict:
                contradict.append(rec)
    return {"support": support[:5], "contradict": contradict[:5],
            "terms": list(dict.fromkeys(keywords))[:20]}


def _evidence_signature(db, item: dict) -> str:
    """Fingerprint of item evidence + original conversation progress."""
    import hashlib

    ev = _ev_dict(item)
    stable = {k: v for k, v in ev.items() if k != "_evidence_sig"}
    convs = original_conversations(db, item)
    parts = [str(item.get("kind") or ""), str(item.get("proposition") or ""),
             json.dumps(stable, ensure_ascii=False, sort_keys=True)]
    for cid in convs[:8]:
        try:
            c = db.execute("select content_hash,msg_count,updated_at from conversations where id=?",
                           (cid,)).fetchone()
            m = db.execute("select count(*),coalesce(max(id),0),coalesce(max(created_at),0) "
                           "from messages where conversation_id=?", (cid,)).fetchone()
            parts.append(cid)
            parts.append("|".join(str(x) for x in (tuple(c) if c else ())) + ":" +
                         "|".join(str(x) for x in (tuple(m) if m else ())))
        except Exception as exc:
            hub_errors.warn("critic.evidence_signature", exc)
    if not convs:
        try:
            m = db.execute("select count(*),coalesce(max(id),0) from messages").fetchone()
            parts.append("global:" + "|".join(str(x) for x in (tuple(m) if m else ())))
        except Exception as exc:
            hub_errors.warn("critic.evidence_signature_global", exc)
    return hashlib.sha256("||".join(parts).encode("utf-8", errors="ignore")).hexdigest()[:32]


def _backoff_delay(attempts: int) -> float:
    base = float(getattr(hub_config, "CRITIC_BACKOFF_BASE_S", 1800))
    cap = float(getattr(hub_config, "CRITIC_BACKOFF_MAX_S", 86400))
    n = max(1, int(attempts or 1))
    return min(cap, base * (2 ** min(n - 1, 10)))


def _due_ids(db, cap: int) -> list[int]:
    """Prioritize unseen items, then the oldest eligible retry with changed evidence."""
    if cap <= 0:
        return []
    ensure_schema(db)
    now, due = time.time(), []
    rows = db.execute(
        "with last_run as (select item_id, count(*) attempts, max(id) run_id from critic_runs group by item_id) "
        "select p.*, r.evidence previous, r.at reviewed_at, l.attempts from pending_confirmations p "
        "left join last_run l on p.id=l.item_id left join critic_runs r on r.id=l.run_id "
        "where p.status='pending' and p.kind in ('profile_review','state_review','endorsement','low_confidence') "
        "order by r.at is not null, r.at, p.created_at, p.id"
    )
    for row in rows:
        if row["attempts"] and now - row["reviewed_at"] < _backoff_delay(row["attempts"]):
            previous = _ev_dict({"evidence": row["previous"]})
            if previous.get("_evidence_sig") == _evidence_signature(db, dict(row)):
                continue
        due.append(row["id"])
        if len(due) == cap:
            break
    return due


def _default_agent_fn(system: str, prompt: str) -> str:
    """Run the read-only `critic` agent via opencode CLI (bounded timeout)."""
    import shutil
    import subprocess

    binary = shutil.which("opencode") or "opencode"
    cmd = [binary, "run", "--agent", "critic", "--archived"]
    if hub_config.CRITIC_AGENT_MODEL:
        cmd[2:2] = ["-m", hub_config.CRITIC_AGENT_MODEL]
    proc = subprocess.run(
        cmd, input=system + "\n\n" + prompt, capture_output=True, text=True,
        timeout=hub_config.CRITIC_AGENT_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "critic agent failed")[-300:])
    return proc.stdout or ""


def verify_quotes(db, raw_evidence) -> list[dict]:
    """Hard gate: every agent citation must be a verbatim user message."""
    out = []
    for item in raw_evidence or []:
        if not isinstance(item, dict):
            continue
        rid = item.get("row_id")
        quote = (item.get("quote") or "").strip()
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            continue
        prov = provenance.provenance_expr(db)
        row = db.execute(
            "select m.body as body, m.role as role, m.is_noise as is_noise, "
            "m.conversation_id as conversation_id, m.created_at as created_at, "
            f"c.source as source, {prov} as provenance from messages m "
            "left join conversations c on c.id=m.conversation_id where m.id=?", (rid,)
        ).fetchone()
        if not row or row["role"] != "user" or row["is_noise"]:
            continue
        if row["source"] == "claude-code" and (row["provenance"] or "") != "human_explicit":
            continue
        if not quote or quote not in (row["body"] or ""):
            continue
        out.append({"row_id": rid, "quote": quote,
                    "conversation_id": row["conversation_id"], "created_at": row["created_at"]})
    return out


def critic_agent_check(db, item: dict, evidence: dict, agent_fn=None) -> dict:
    """Tier 2: read-only Agent re-checks original conversations."""
    from memory_hub.llm.roles import system_prompt
    from memory_hub.llm.hub_llm import extract_json_obj

    system = system_prompt("critic")
    prompt = (
        f"待复核的画像级改动：{item['proposition']}\n"
        f"确定性扫描：{len(evidence['support'])} 条表面支持，{len(evidence['contradict'])} 条表面反驳。\n"
        f"请用只读记忆工具回原始对话复核（最多 {hub_config.CRITIC_AGENT_MAX_ROUNDS} 轮），"
        "区分既成事实与意向/推测，输出带逐字引文的 JSON。"
    )
    raw = (agent_fn or _default_agent_fn)(system, prompt)
    try:
        obj = extract_json_obj(raw)
    except Exception:
        return {"verdict": "unsure", "valid_evidence": [], "reason": "agent output not JSON",
                "used_agent": True}
    verdict = str(obj.get("verdict") or "unsure").strip().lower()
    valid = verify_quotes(db, obj.get("evidence"))
    originals = set(original_conversations(db, item))
    relation = {"confirm": "support", "reject": "contradict"}.get(verdict)
    # A selected substring can hide negation, a question, or another speaker.
    valid = [e for e in valid if (not originals or e["conversation_id"] in originals)
             and quote_relation(item["proposition"], db.execute(
                 "select body from messages where id=?", (e["row_id"],)).fetchone()[0]) == relation]
    if verdict not in ("confirm", "reject", "unsure"):
        verdict = "unsure"
    proposition = item.get("proposition") or ""
    if verdict == "confirm":
        valid = [e for e in valid if _support_ok(proposition, e.get("quote") or "")]
    elif verdict == "reject":
        valid = [e for e in valid if _contradict_ok(proposition, e.get("quote") or "")]
    if verdict in ("confirm", "reject") and item.get("kind") == "state_review":
        valid = [e for e in valid if _state_quote_ok(e.get("quote") or "", verdict)]
    if verdict in ("confirm", "reject") and not valid:
        verdict = "unsure"
    return {"verdict": verdict, "valid_evidence": valid,
            "reason": str(obj.get("reason") or "")[:300], "used_agent": True}


def _state_quote_ok(quote: str, verdict: str) -> bool:
    from memory_hub.managers import hub_state_policy
    sem = hub_state_policy.classify_statement("", quote or "", "fact")
    occurred_self = sem["statement_type"] == "occurred" and sem["subject"] == "self"
    if verdict == "confirm":
        return occurred_self
    return not occurred_self


def _filter_state_evidence(item: dict, evidence: dict) -> dict:
    """For state reviews only occurred self quotes can support; negations contradict."""
    if item.get("kind") != "state_review":
        return evidence
    from memory_hub.managers import hub_state_policy
    support, contradict, seen = [], list(evidence.get("contradict") or []), set()
    for rec in evidence.get("support") or []:
        if not isinstance(rec, dict):
            continue
        quote = str(rec.get("quote") or "")
        rid = rec.get("row_id")
        if rid in seen:
            continue
        sem = hub_state_policy.classify_statement("", quote, "fact")
        prop = str(item.get("proposition") or "")
        if (sem["statement_type"] == "occurred" and sem["subject"] == "self"
                and quote_relation(prop, quote) == "support"):
            support.append(rec)
            seen.add(rid)
        elif sem["statement_type"] == "negated" and quote_relation(prop, quote) == "contradict":
            if all(c.get("row_id") != rid for c in contradict if isinstance(c, dict)):
                contradict.append(rec)
    evidence = dict(evidence)
    evidence["support"] = support
    evidence["contradict"] = contradict
    return evidence


def _apply_high_confidence(db, item: dict, verdict: str, evidence: dict) -> list[str]:
    """Apply a high-confidence C decision through the shared write-back path."""
    try:
        from memory_hub.managers import hub_writeback

        enriched = dict(item)
        try:
            prev = json.loads(item.get("evidence") or "{}")
        except Exception:
            prev = {}
        enriched["evidence"] = prev if isinstance(prev, dict) else {}
        enriched["evidence"]["support"] = evidence.get("support") or []
        enriched["evidence"]["valid_evidence"] = evidence.get("valid_evidence") or []
        return hub_writeback.apply_decision(db, enriched, verdict, source="critic_c", note="管理员C复核确认")
    except Exception as e:
        hub_errors.alert("critic.apply_decision", e)
        raise


def _escalate_to_user(db, item_id: int, item: dict, notify: bool, reason: str) -> bool:
    if not notify:
        return False
    try:
        from memory_hub.pipeline import health_check

        msg = f"Memory Hub 有 {item['kind']} 拿不准，请核对：{item['proposition'][:160]}（{reason}）"
        health_check.notify(msg)
        return True
    except Exception:
        return False


def verify_item(db, item_id: int, *, notify: bool = True,
                high_threshold: float | None = None,
                use_agent: bool | None = None, agent_fn=None) -> dict:
    """Re-check one pending item; resolve if high confidence, else escalate."""
    from memory_hub.managers import hub_review

    ensure_schema(db, commit=True)
    hub_review.ensure_schema(db, commit=True)
    row = db.execute(
        "select * from pending_confirmations where id=? and status='pending'", (item_id,)
    ).fetchone()
    if row is None:
        return {"item_id": item_id, "verdict": "skip", "reason": "not_pending"}
    item = dict(row)
    if item.get("kind") == "state_review":
        evidence = gather_state_evidence(db, item)
    else:
        evidence = gather_evidence(db, item["proposition"], conversation_ids=original_conversations(db, item))
    evidence["_evidence_sig"] = _evidence_signature(db, item)
    evidence = _filter_state_evidence(item, evidence)
    ns, nc = len(evidence["support"]), len(evidence["contradict"])
    threshold = high_threshold if high_threshold is not None else hub_config.CRITIC_HIGH_CONFIDENCE

    if item.get("kind") == "state_review" and nc == 0 and ns >= 1:
        verdict, conf = "confirm", min(0.97, 0.8 + 0.05 * ns)
    elif nc == 0 and ns >= 2:
        verdict, conf = "confirm", min(0.97, 0.7 + 0.1 * ns)
    elif ns == 0 and nc >= 1:
        verdict, conf = "reject", min(0.95, 0.75 + 0.1 * nc)
    else:
        verdict, conf = "unsure", 0.5

    agent_res = None
    want_agent = hub_config.CRITIC_AGENT_ENABLED if use_agent is None else use_agent
    if verdict == "unsure" and want_agent and not (ns and nc):
        try:
            agent_res = critic_agent_check(db, item, evidence, agent_fn=agent_fn)
            if agent_res["verdict"] in ("confirm", "reject"):
                verdict, conf = agent_res["verdict"], 0.85
                evidence["valid_evidence"] = agent_res["valid_evidence"]
                evidence["support"] = agent_res["valid_evidence"] if verdict == "confirm" else []
                if verdict == "reject":
                    evidence["contradict"] = agent_res["valid_evidence"]
        except Exception as exc:
            agent_res = {"verdict": "unsure", "valid_evidence": [], "reason": str(exc)[:200],
                         "used_agent": True}

    db.execute(
        "insert into critic_runs(item_id,verdict,confidence,evidence,agent_verdict,agent_reason,at) "
        "values(?,?,?,?,?,?,?)",
        (item_id, verdict, conf, json.dumps(evidence, ensure_ascii=False),
         (agent_res or {}).get("verdict"), (agent_res or {}).get("reason"), time.time()),
    )
    db.commit()
    try:
        from memory_hub.managers import hub_obs

        hub_obs.emit(db, "critic", "verdict",
                     {"item_id": item_id, "verdict": verdict, "agent": bool(agent_res)})
    except Exception as e:
        hub_errors.warn("critic.observe_verdict", e)

    if verdict != "unsure" and conf >= threshold:
        note = f"管理员C复核 {verdict} ({ns}支持/{nc}反驳)"
        applied = hub_review.answer(db, item_id, verdict, note=note, source="critic_c", evidence_override=evidence)
        if applied.get("error"):
            verdict, conf = "unsure", 0.5
            notified = _escalate_to_user(db, item_id, item, notify, "复核未生效，需本人确认")
        else:
            notified = False
    else:
        applied = {"id": item_id, "verdict": "unsure"}
        notified = _escalate_to_user(db, item_id, item, notify,
                                     (agent_res or {}).get("reason") or "证据不足")

    return {"item_id": item_id, "verdict": verdict, "confidence": round(conf, 2),
            "support": ns, "contradict": nc, "agent": agent_res,
            "applied": applied, "notified_user": notified}


def review_pending(db, limit: int | None = None, *, notify: bool = True,
                   use_agent: bool | None = None, agent_fn=None) -> list[dict]:
    """Bounded pass over pending items that need C's re-verification."""
    cap = limit if limit is not None else hub_config.CRITIC_MAX_REVIEWS
    return [verify_item(db, rid, notify=notify, use_agent=use_agent, agent_fn=agent_fn)
            for rid in _due_ids(db, cap)]
