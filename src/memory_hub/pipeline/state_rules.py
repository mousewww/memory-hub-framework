#!/usr/bin/env python3
"""Dated state writers and the onboarding / resignation / move contract.

Only called by ``state_maint.process_events`` after semantic grading and safety
adjudication.  Low-level writes keep the three-layer time semantics and the
append-only state_change_log; rule application parses company / place from the
user's verbatim quote (plus grounded entities), never from the event summary.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any

from memory_hub.core.hub_core import fmt_ts

_COMPANY_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]{2,16}(?:科技|公司|集团|软件|银行|医院|大学|工作室)")
_GENERIC_COMPANY = {"公司", "新公司", "公司方", "该公司", "原公司", "现公司", "上一家", "公司是",
                    "公司为", "我们公司"}
_PLACE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]{1,12}(?:公寓|寓|小区|花园|苑|大厦|宿舍|村|广场)")
_ONBOARD_RE = re.compile(r"(刚入职|入职|到岗|报到|转正)")
_LEAVE_RE = re.compile(r"(被辞退|遭辞退|辞退|被解除|解除劳动|离职|辞职|被开(?:除)?|主动离职|被解雇|解雇)")


def current_state(db: sqlite3.Connection, domain: str, key: str):
    return db.execute(
        "select * from memory_states where domain=? and key=? and valid_to is null "
        "order by effective_from desc limit 1", (domain, key)
    ).fetchone()


def clip(s: Any, n: int) -> str:
    text = re.sub(r"\s+", " ", str(s or "")).strip()
    return text[: max(1, n - 1)] + "…" if len(text) > n else text


def apply_state(db: sqlite3.Connection, domain: str, key: str, value: str, *, effective_from: float,
                source: str = "auto_events", source_conv_id: str = "", source_row_id: int | None = None,
                quote: str = "", note: str = "", confidence: str = "high",
                stability: str = "evolving", change_type: str = "update", reason: str = "",
                event_id: int | None = None, event_uid: str = "", log: bool = True) -> bool:
    now = time.time()
    cur = current_state(db, domain, key)
    old_val = cur["value"] if cur else ""
    if cur and cur["value"] == value:
        return False
    eff = float(effective_from or now)
    cur_from = float(cur["effective_from"] or 0) if cur else 0.0
    if cur and eff < cur_from:
        return False
    hist = db.execute("select max(effective_from) from memory_states where domain=? and key=?",
                      (domain, key)).fetchone()[0]
    if hist is not None and eff < float(hist):
        return False
    if cur and eff <= cur_from:
        eff = cur_from + 1.0
    if cur:
        db.execute("update memory_states set valid_to=?, updated_at=? where id=?", (eff, now, cur["id"]))
    db.execute(
        """insert into memory_states(domain,key,value,stability,confidence,stated_at,effective_from,
             valid_to,source,source_conv_id,source_row_id,source_event_id,source_event_uid,
             quote,note,created_at,updated_at)
           values(?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?)""",
        (domain, key, value[:4000], stability, confidence, eff, eff, source,
         (source_conv_id or "")[:512], source_row_id, event_id, (event_uid or "")[:64],
         (quote or "")[:1200], (note or "")[:1200], now, now),
    )
    if log:
        db.execute(
            """insert into state_change_log(at,domain,key,old_value,new_value,change_type,reason,
                 evidence_event_id,evidence_conv_id,evidence_row_id,evidence_event_uid,quote)
               values(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now, domain, key, (old_val or "")[:4000], value[:4000], change_type, (reason or "")[:1000],
             event_id, (source_conv_id or "")[:512], source_row_id, (event_uid or "")[:64],
             (quote or "")[:1200]),
        )
    return True


def close_state(db: sqlite3.Connection, domain: str, key: str, valid_to: float, *,
                change_type: str = "resignation", reason: str = "", source_conv_id: str = "",
                source_row_id: int | None = None, quote: str = "", event_id: int | None = None,
                event_uid: str = "") -> bool:
    cur = current_state(db, domain, key)
    if not cur:
        return False
    now = time.time()
    vt = float(valid_to or now)
    cur_from = float(cur["effective_from"] or 0)
    if vt < cur_from:
        return False
    if vt <= cur_from:
        vt = cur_from + 1.0
    db.execute("update memory_states set valid_to=?, updated_at=? where id=?", (vt, now, cur["id"]))
    db.execute(
        """insert into state_change_log(at,domain,key,old_value,new_value,change_type,reason,
             evidence_event_id,evidence_conv_id,evidence_row_id,evidence_event_uid,quote)
           values(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (now, domain, key, (cur["value"] or "")[:4000], "(失效)", change_type, (reason or "")[:1000],
         event_id, (source_conv_id or "")[:512], source_row_id, (event_uid or "")[:64],
         (quote or "")[:1200]),
    )
    return True


def find_company(text: str, ents: list[str]) -> str | None:
    cands = []
    for e in ents:
        e = str(e or "").strip()
        if e and e in text and e not in _GENERIC_COMPANY and _COMPANY_RE.fullmatch(e):
            cands.append(e)
    if not cands:
        m = re.search(r"(?:公司|企业)(?:是|为|叫|：|:)\s*([\u4e00-\u9fffA-Za-z0-9]{2,14}"
                      r"(?:科技|公司|集团|软件|工作室))", text)
        if m:
            cands.append(m.group(1))
    if not cands:
        m = re.search(r"(?:入职|加入)([\u4e00-\u9fffA-Za-z0-9]{2,14}(?:科技|公司|集团|软件|工作室))", text)
        if m:
            cands.append(m.group(1))
    cands = [c for c in cands if c not in _GENERIC_COMPANY]
    return max(cands, key=len) if cands else None


def find_place(text: str, ents: list[str]) -> str | None:
    cands = []
    for e in ents:
        e = str(e or "").strip()
        if e and e in text and _PLACE_RE.fullmatch(e):
            cands.append(e)
    if not cands:
        m = _PLACE_RE.search(text)
        if m:
            cands.append(m.group(0))
    return max(cands, key=len) if cands else None


def action_kind(text: str) -> str | None:
    if _ONBOARD_RE.search(text):
        return "onboarding"
    if _LEAVE_RE.search(text):
        return "resignation"
    return None


def _parse_list(raw: Any) -> list:
    if isinstance(raw, list):
        return raw
    try:
        val = json.loads(raw or "[]")
        return val if isinstance(val, list) else []
    except (TypeError, ValueError):
        return []


def _event_uid(cid: str, ev) -> str:
    try:
        uid = ev["event_uid"] or ""
    except (KeyError, IndexError, TypeError):
        uid = ""
    if uid or "event_time" not in ev.keys():
        return uid
    from memory_hub.events.event_store import event_uid
    return event_uid(cid, {k: ev[k] for k in (
        "kind", "event", "quote", "entities", "status", "event_time", "row_ids")})


def _late(db: sqlite3.Connection, keys: tuple[tuple[str, str], ...], eff: float) -> bool:
    for domain, key in keys:
        cur = current_state(db, domain, key)
        if cur and eff < float(cur["effective_from"] or 0):
            return True
        hist = db.execute("select max(effective_from) from memory_states where domain=? and key=?",
                          (domain, key)).fetchone()[0]
        if hist is not None and eff < float(hist):
            return True
    return False


def _company_name_from_value(value: str) -> str:
    m = re.match(r"^([^（(]+)", value or "")
    return m.group(1).strip() if m else "当前公司"


def apply_event_rules(db: sqlite3.Connection, ev, decision: dict[str, Any], verified: dict[str, Any] | None,
                      *, source: str = "auto_events", review_note: str = "") -> tuple[list[dict], str]:
    """Apply one adjudicated state action; returns (changes, status)."""
    if verified is None:
        return [], "unverified"
    cid = ev["conversation_id"]
    quote = ev["quote"] or ""
    text = quote
    eff = ev["stated_at"] or ev["event_ts"] or ev["created_at"] or time.time()
    row_ids = _parse_list(ev["row_ids"])
    row_id = verified.get("row_id") if verified else (row_ids[0] if row_ids else None)
    ents = [str(x) for x in _parse_list(ev["entities"])]
    event_uid = _event_uid(cid, ev)
    basis = {
        "source": source, "source_conv_id": cid, "source_row_id": row_id,
        "quote": quote, "confidence": (ev["confidence"] or "medium"),
        "event_id": ev["id"], "event_uid": event_uid,
    }
    short = clip(text, 70)
    date_s = fmt_ts(eff)[:10]
    topic = decision.get("state_topic") or ""
    suffix = f"；{review_note}" if review_note else ""
    changes: list[dict] = []

    if topic == "onboarding":
        company = find_company(text, ents)
        if not company:
            return [], "missing_entity"
        keys = (("career", "company"), ("career", "role"))
        if _late(db, keys, eff):
            return [], "late"
        cur_c, cur_r = current_state(db, "career", "company"), current_state(db, "career", "role")
        need_c = not cur_c or company not in (cur_c["value"] or "")
        need_r = not cur_r or company not in (cur_r["value"] or "")
        reason = f"新入职：{company}（{date_s}）{suffix}"
        val_c = f"{company}（{date_s} 入职；{short}）"
        role_val = f"已入职{company}（{date_s}）；{short}"
        applied_c = False
        applied_r = False
        if need_c:
            applied_c = apply_state(db, "career", "company", val_c, effective_from=eff, **basis,
                                    change_type="onboarding", reason=reason,
                                    note="由入职类用户事件自动更新，见 quote/row_id") or applied_c
        if need_r or applied_c:
            applied_r = apply_state(db, "career", "role", role_val, effective_from=eff, **basis,
                                    change_type="onboarding", reason=f"岗位变更：入职{company}（{date_s}）{suffix}",
                                    note="由入职类用户事件自动更新") or applied_r
        if applied_c or applied_r:
            changes.append({"type": "onboarding", "company": company, "event_id": ev["id"], "reason": reason})
            return changes, "applied"
        return [], "noop"

    if topic == "resignation":
        cur_c = current_state(db, "career", "company")
        if cur_c is None:
            return [], "no_current_state"
        keys = (("career", "company"), ("career", "role"))
        if _late(db, keys, eff):
            return [], "late"
        cur_name = _company_name_from_value(cur_c["value"])
        mentioned = find_company(text, ents)
        if mentioned and cur_name and mentioned not in cur_name and cur_name not in mentioned:
            return [], "company_mismatch"
        company_name = cur_name or "当前公司"
        reason = f"离职/辞退：离开{company_name}（{date_s}）{suffix}"
        closed = close_state(db, "career", "company", eff, change_type="resignation", reason=reason,
                             source_conv_id=cid, source_row_id=row_id, quote=quote,
                             event_id=ev["id"], event_uid=event_uid)
        role_changed = apply_state(db, "career", "role", f"已离职（原{company_name}；{date_s}；{short}）",
                                   effective_from=eff, **basis, change_type="resignation", reason=reason,
                                   note="由离职/辞退类用户事件自动更新")
        if closed or role_changed:
            changes.append({"type": "resignation", "company": company_name,
                            "event_id": ev["id"], "reason": reason})
            return changes, "applied"
        return [], "noop"

    if topic == "move":
        place = find_place(text, ents)
        if not place:
            return [], "missing_entity"
        keys = (("life", "residence"),)
        if _late(db, keys, eff):
            return [], "late"
        cur_h = current_state(db, "life", "residence")
        if not cur_h or place not in (cur_h["value"] or ""):
            reason = f"搬家/入住：{place}（{date_s}）{suffix}"
            val_h = f"{place}（{date_s} 入住；{short}）"
            if apply_state(db, "life", "residence", val_h, effective_from=eff, **basis,
                           change_type="move", reason=reason, note="由搬家/入住类用户事件自动更新"):
                changes.append({"type": "move", "place": place, "event_id": ev["id"], "reason": reason})
                return changes, "applied"
        return [], "noop"

    return [], "unsupported"
