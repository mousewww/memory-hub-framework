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
from memory_hub.core import hub_errors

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


def ensure_schema(db, commit: bool = False) -> None:
    db.executescript(SCHEMA)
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


def gather_evidence(db, proposition: str, limit: int = 60) -> dict:
    """Scan user messages for supporting vs contradicting verbatim quotes."""
    terms = _terms(proposition)
    if not terms:
        return {"support": [], "contradict": [], "terms": []}
    rows = db.execute(
        "select id, conversation_id, body, created_at from messages "
        "where role='user' and is_noise=0 order by id desc limit ?", (limit,)
    ).fetchall()
    support, contradict = [], []
    for r in rows:
        body = (r["body"] or "").strip()
        if not body or len(body) > 2000:
            continue
        low = body.lower()
        hits = sum(1 for t in terms if t in low)
        negated = bool(_NEG.search(body))
        if negated and hits >= 1:
            kind = "contradict"
        elif hits >= 2 or (hits >= 1 and len(terms) <= 3):
            kind = "support"
        else:
            continue
        rec = {"row_id": r["id"], "conversation_id": r["conversation_id"],
               "quote": body[:300], "created_at": r["created_at"], "hits": hits}
        (contradict if kind == "contradict" else support).append(rec)
    support.sort(key=lambda x: (-x["hits"], -x["row_id"]))
    contradict.sort(key=lambda x: (-x["hits"], -x["row_id"]))
    return {"support": support[:5], "contradict": contradict[:5], "terms": sorted(terms)[:20]}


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
        row = db.execute(
            "select body, role, is_noise, conversation_id, created_at from messages where id=?", (rid,)
        ).fetchone()
        if not row or row["role"] != "user" or row["is_noise"]:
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
    if verdict not in ("confirm", "reject", "unsure"):
        verdict = "unsure"
    if verdict in ("confirm", "reject") and not valid:
        verdict = "unsure"
    return {"verdict": verdict, "valid_evidence": valid,
            "reason": str(obj.get("reason") or "")[:300], "used_agent": True}


def _apply_high_confidence(db, item: dict, verdict: str, evidence: dict) -> None:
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
        hub_writeback.apply_decision(db, enriched, verdict, source="critic_c", note="管理员C复核确认")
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
    evidence = gather_evidence(db, item["proposition"])
    ns, nc = len(evidence["support"]), len(evidence["contradict"])
    threshold = high_threshold if high_threshold is not None else hub_config.CRITIC_HIGH_CONFIDENCE

    if nc == 0 and ns >= 2:
        verdict, conf = "confirm", min(0.97, 0.7 + 0.1 * ns)
    elif ns == 0 and nc >= 1:
        verdict, conf = "reject", min(0.95, 0.75 + 0.1 * nc)
    else:
        verdict, conf = "unsure", 0.5

    agent_res = None
    want_agent = hub_config.CRITIC_AGENT_ENABLED if use_agent is None else use_agent
    if verdict == "unsure" and want_agent:
        try:
            agent_res = critic_agent_check(db, item, evidence, agent_fn=agent_fn)
            if agent_res["verdict"] in ("confirm", "reject"):
                verdict, conf = agent_res["verdict"], 0.85
                evidence["support"] = agent_res["valid_evidence"]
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
        _apply_high_confidence(db, item, verdict, evidence)
        note = f"管理员C复核：{verdict} ({ns}支持/{nc}反驳"
        if agent_res and agent_res.get("used_agent"):
            note += f"；只读取证Agent={agent_res['verdict']}"
        applied = hub_review.answer(db, item_id, verdict, note=note + ")", skip_writeback=True)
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
    rows = db.execute(
        "select id from pending_confirmations where status='pending' "
        "and kind in ('profile_review','endorsement','low_confidence') "
        "order by created_at asc limit ?", (cap,)
    ).fetchall()
    return [verify_item(db, r["id"], notify=notify, use_agent=use_agent, agent_fn=agent_fn) for r in rows]
