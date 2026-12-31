#!/usr/bin/env python3
"""Read-side credibility, staleness and traceability policy.

Current memory_states are only injected as facts when they are credible: low
confidence rows, conflict-flagged rows and contradictory career company/role
pairs are surfaced under a separate "待核实" label instead.  Derived L2
summaries and L0/L1 material are labelled as dated historical material, never
as the user's own current words.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any

from memory_hub.core.hub_core import fmt_ts

_CONFLICT_NOTE_RE = re.compile(r"冲突待审|待核|存疑|错误|矛盾|作废|已失效")
_LOW_CONF = {"low", "weak", "uncertain", "低"}
_KIND_LABELS = {
    "endorsement": "用户确认过", "low_confidence": "低置信事件",
    "profile_review": "画像级待改", "conflict": "状态冲突",
    "state_review": "状态待核", "dropped_quote": "引文未命中", "unsure": "复核存疑",
}
_SLOT_CUES = {
    ("career", "company"): ("公司", "雇主", "单位", "入职", "工作"),
    ("career", "role"): ("岗位", "职位", "职务", "工作", "做什么"),
    ("life", "residence"): ("住处", "住址", "住在", "搬家", "公寓", "家"),
    ("life", "city"): ("城市", "住在", "哪个城市"),
}


def _get(row: Any, key: str, default: Any = None) -> Any:
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _as_dict(row: Any) -> dict:
    if isinstance(row, dict):
        return dict(row)
    try:
        return {k: row[k] for k in row.keys()}
    except (AttributeError, TypeError):
        return {}


def _low_conf(conf: Any) -> bool:
    s = str(conf or "").strip().lower()
    if s in _LOW_CONF:
        return True
    try:
        return float(s) < 0.55
    except (TypeError, ValueError):
        return False


def state_issues(rows: list[Any]) -> dict[int, str]:
    """Return {memory_states.id: reason} for rows that must not be current facts."""
    current: list[dict] = []
    for r in rows or []:
        d = _as_dict(r)
        if not d:
            continue
        if "valid_to" in d and d.get("valid_to") is not None:
            continue
        current.append(d)
    issues: dict[int, str] = {}

    def mark(row: dict, reason: str) -> None:
        rid = row.get("id")
        if rid is not None and rid not in issues:
            issues[int(rid)] = reason

    for d in current:
        if _low_conf(d.get("confidence")):
            mark(d, "低置信状态，待人工核实")
        note = str(d.get("note") or "")
        if _CONFLICT_NOTE_RE.search(note):
            mark(d, "带冲突/作废标注，待人工核实")
        if not str(d.get("value") or "").strip():
            mark(d, "状态值为空，待核实")

    by_key = {(str(d.get("domain") or ""), str(d.get("key") or "")): d for d in current}
    comp = by_key.get(("career", "company"))
    role = by_key.get(("career", "role"))
    if comp and role:
        cv = str(comp.get("value") or "")
        rv = str(role.get("value") or "")
        cname = cv.split("（")[0].split("(")[0].strip()
        contradiction = ""
        if "已离职" in rv or ("离职" in rv and "原" in rv):
            contradiction = "岗位显示已离职但公司仍为当前状态"
        elif "已入职" in rv:
            names = [x.strip() for x in re.findall(r"已入职([^（(；;，,]+)", rv) if x.strip()]
            if names and cname and not any(n in cname or cname in n or n in cv for n in names):
                contradiction = "公司与岗位记录的公司不一致"
        elif "已离职" in cv or "已辞退" in cv:
            contradiction = "公司状态含离职标记但岗位/公司仍并存"
        if contradiction:
            mark(comp, contradiction + "，待人工核实")
            mark(role, contradiction + "，待人工核对")

    # A role naming a different current employer without an "已入职" marker
    if comp and role and int(comp.get("id", -1)) not in issues and int(role.get("id", -1)) not in issues:
        cname = str(comp.get("value") or "").split("（")[0].split("(")[0].strip()
        rv = str(role.get("value") or "")
        if cname and "离职" not in rv and re.search(r"在[A-Za-z0-9\u4e00-\u9fff]{2,20}(?:工作|任职)", rv):
            if cname not in rv:
                mark(comp, "岗位与当前公司描述不一致，待人工核实")
                mark(role, "岗位与当前公司描述不一致，待人工核实")
    return issues


def _current_rows(db: sqlite3.Connection, domain: str | None = None,
                  key: str | None = None) -> list[Any]:
    clauses = ["valid_to is null"]
    params: list[Any] = []
    if domain:
        clauses.append("domain=?")
        params.append(domain)
    if key:
        clauses.append("key=?")
        params.append(key)
    try:
        return db.execute(
            "select * from memory_states where " + " and ".join(clauses)
            + " order by domain, key, effective_from desc", params,
        ).fetchall()
    except sqlite3.Error:
        return []


def current_states_split(db: sqlite3.Connection, domain: str | None = None,
                         key: str | None = None) -> tuple[list[Any], list[dict]]:
    """Return (credible current rows, questionable rows with an issue label)."""
    all_rows = _current_rows(db)
    issues = state_issues(all_rows)
    credible, bad = [], []
    for r in all_rows:
        d = _as_dict(r)
        if domain and d.get("domain") != domain:
            continue
        if key and d.get("key") != key:
            continue
        rid = int(d.get("id") or 0)
        if rid in issues:
            d["issue"] = issues[rid]
            bad.append(d)
        else:
            credible.append(r)
    return credible, bad


def credible_current_rows(db: sqlite3.Connection, domain: str | None = None,
                          key: str | None = None) -> list[Any]:
    return current_states_split(db, domain, key)[0]


def questionable_current_rows(db: sqlite3.Connection) -> list[dict]:
    return current_states_split(db)[1]


def state_display_status(db: sqlite3.Connection, row: Any) -> dict:
    """Credibility + latest correction trace for one state row."""
    d = _as_dict(row)
    bad = state_issues(_current_rows(db))
    out = {"issue": "", "status": "historical" if d.get("valid_to") is not None else "current"}
    if out["status"] == "current" and int(d.get("id") or 0) in bad:
        out["status"] = "needs_verification"
        out["issue"] = bad[int(d.get("id") or 0)]
    latest = last_state_change(db, d.get("domain") or "", d.get("key") or "")
    if latest:
        out["last_change"] = latest
    return out


def last_state_change(db: sqlite3.Connection, domain: str, key: str) -> dict | None:
    try:
        r = db.execute(
            "select at,change_type,reason,old_value,new_value,quote,evidence_conv_id,evidence_row_id "
            "from state_change_log where domain=? and key=? order by id desc limit 1",
            (domain, key),
        ).fetchone()
    except sqlite3.Error:
        return None
    if r is None:
        return None
    d = _as_dict(r)
    d["at_text"] = fmt_ts(d.get("at"))
    return d


def pending_reviews(db: sqlite3.Connection, limit: int = 8,
                    terms: list[str] | None = None) -> list[dict]:
    """Pending human-confirmation items, optionally filtered by query terms."""
    try:
        rows = db.execute(
            "select id,kind,proposition,evidence,confidence,created_at,ref_table,ref_id "
            "from pending_confirmations where status='pending' order by created_at desc limit ?",
            (max(1, min(int(limit) * 4, 400)),),
        ).fetchall()
    except sqlite3.Error:
        return []
    out: list[dict] = []
    needle = [str(t).lower() for t in (terms or []) if t and len(str(t)) >= 2]
    for r in rows:
        d = _as_dict(r)
        hay = (str(d.get("proposition") or "") + " " + str(d.get("kind") or "") + " "
               + str(d.get("evidence") or "")).lower()
        if needle and not any(t in hay for t in needle):
            continue
        d["kind_label"] = _KIND_LABELS.get(str(d.get("kind") or ""), str(d.get("kind") or ""))
        d["created_at_text"] = fmt_ts(d.get("created_at"))
        d["待核"] = True
        out.append(d)
        if len(out) >= max(1, int(limit)):
            break
    return out


def pending_for_slots(db: sqlite3.Connection, query: str, limit: int = 5) -> list[dict]:
    """Pending items relevant to a query by proposition or slot cue words."""
    q = str(query or "")
    terms = list({t for t in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{2,}", q) if len(t) >= 2})
    for (domain, key), cues in _SLOT_CUES.items():
        if any(c in q for c in cues) and f"{domain}/{key}" not in terms:
            terms.extend(cues)
            if domain == "career":
                terms.extend(("离职", "入职", "换工作", "辞职"))
    matches = pending_reviews(db, limit=limit, terms=terms)
    return matches[:limit]


def _digest_stale_notes(d: dict) -> list[str]:
    mode = str(d.get("distill_mode") or "").strip().lower()
    dh = str(d.get("digest_hash") if "digest_hash" in d else d.get("source_hash") or "")
    ch = str(d.get("conv_hash") if "conv_hash" in d else d.get("content_hash") or "")
    notes: list[str] = []
    if mode == "stale":
        extra = "，哈希虽相同" if dh and ch and dh == ch else ""
        notes.append(f"摘要待重新提炼（distill_mode=stale{extra}）")
    if (dh or "") != (ch or ""):
        notes.append("摘要落后于原文（source_hash 与当前会话不一致，待重新提炼）")
    du = d.get("updated_at")
    cu = d.get("conv_updated_at")
    if (not notes) and du and cu and float(du) < float(cu):
        notes.append("摘要更新时间早于原会话更新，可能落后")
    return notes


def digest_stale_rows(db: sqlite3.Connection, limit: int = 20) -> list[dict]:
    try:
        rows = db.execute(
            "select d.conversation_id,d.source,d.title,d.summary,d.updated_at,d.distill_mode,"
            "d.source_hash,c.content_hash,c.updated_at as conv_updated_at "
            "from l2_digests d join conversations c on c.id=d.conversation_id "
            "where lower(d.distill_mode)='stale' or coalesce(d.source_hash,'')<>coalesce(c.content_hash,'') "
            "or d.updated_at < c.updated_at order by c.updated_at desc limit ?", (max(1, int(limit)),),
        ).fetchall()
    except sqlite3.Error:
        return []
    out: list[dict] = []
    for r in rows:
        d = _as_dict(r)
        d["digest_hash"] = d.get("source_hash") or ""
        d["conv_hash"] = d.get("content_hash") or ""
        notes = _digest_stale_notes(d)
        if notes:
            d["stale_notes"] = notes
            out.append(d)
        if len(out) >= limit:
            break
    return out


def profile_stale_warnings(db: sqlite3.Connection) -> list[str]:
    warnings: list[str] = []
    stale = digest_stale_rows(db, limit=20)
    if stale:
        warnings.append("部分会话摘要落后于原文，近期更正可能待核实。请先核对原文。")
    try:
        missing = db.execute(
            "select 1 from conversations c where c.msg_count>0 and not exists "
            "(select 1 from l2_digests d where d.conversation_id=c.id) limit 1"
        ).fetchone()
        if missing:
            warnings.append("有原文尚未生成摘要，最新变更待核实。")
        core = db.execute(
            "select updated_at from l0_profile where key='core_profile'"
        ).fetchone()
        latest_state = db.execute(
            "select max(updated_at) from memory_states where valid_to is null"
        ).fetchone()
    except sqlite3.Error:
        core = latest_state = None
    if core and latest_state and core[0] and latest_state[0] and float(core[0]) < float(latest_state[0]):
        warnings.append(
            f"长期画像更新于 {fmt_ts(core[0])}，"
            f"早于当前状态更新 {fmt_ts(latest_state[0])}（旧资料，当前事实以上方状态为准）"
        )
    return warnings


def slot_terms_match(row: Any, terms: list[str], query: str = "") -> bool:
    d = _as_dict(row)
    hay = " ".join(str(d.get(k) or "") for k in (
        "domain", "key", "value", "note", "issue", "proposition", "kind", "evidence"
    )).lower()
    for t in terms or []:
        tl = str(t).lower()
        if tl and tl in hay:
            return True
    q = str(query or "")
    if q:
        cues = _SLOT_CUES.get((str(d.get("domain") or ""), str(d.get("key") or "")), ())
        if any(c in q for c in cues):
            return True
        for (dom, key), slot_cues in _SLOT_CUES.items():
            if any(c in hay for c in slot_cues) and any(c in q for c in slot_cues):
                return True
    return False


def render_questionable(db: sqlite3.Connection, terms: list[str] | None = None,
                        query: str = "", max_items: int = 5) -> str:
    """Render questionable states + pending confirmations under one 待核实 block."""
    bad = [r for r in questionable_current_rows(db)
           if not terms or slot_terms_match(r, terms, query)]
    pend = pending_for_slots(db, query, limit=max_items) if (terms or query) else []
    lines: list[str] = []
    for r in bad[:max_items]:
        lines.append(
            f"- 状态 {r.get('domain')}/{r.get('key')}（自 {fmt_ts(r.get('effective_from'))}，"
            f"待核实：{r.get('issue')}）：{str(r.get('value') or '')[:220]}"
        )
    for p in pend[:max_items]:
        lines.append(
            f"- 待确认[{p.get('kind_label')}]（{p.get('created_at_text')}，非当前事实）："
            f"{str(p.get('proposition') or '')[:220]}"
        )
    if not lines:
        return ""
    return "[待核实（冲突/低置信/待人工确认，不作为当前事实，需本人核对）]\n" + "\n".join(lines)


def render_pending_summary(db: sqlite3.Connection, limit: int = 6) -> str:
    items = pending_reviews(db, limit=limit)
    lines = ["[待核实（人工确认队列，非当前事实）]"]
    if not items:
        lines.append("- 无（当前状态未见待确认冲突）")
        return "\n".join(lines)
    for p in items:
        lines.append(f"- [{p.get('kind_label')}] {str(p.get('proposition') or '')[:240]}"
                     f"（{p.get('created_at_text')}）")
    return "\n".join(lines)


def digest_mode_label(mode: Any) -> str:
    m = str(mode or "").strip().lower()
    return {"llm": "LLM 归纳摘要", "rule": "规则摘要", "stale": "过期摘要",
            "manual": "手工笔记", "": "摘要"}.get(m, f"摘要({m})")

def profile_header(db: sqlite3.Connection, current: str) -> str:
    from memory_hub.managers import hub_profile

    blocks = [current or "[当前状态] 暂无通过核实的当前状态。"]
    blocks.extend(profile_stale_warnings(db))
    blocks.append(render_questionable(db))
    if pending_reviews(db, limit=1):
        blocks.append(render_pending_summary(db))
    blocks.append(hub_profile.render_focus_block(hub_profile.active_focus(db, limit=5)))
    return "\n".join(b for b in blocks if b)
