#!/usr/bin/env python3
"""Automatic maintenance of dated memory_states and the versioned L0 current-status profile.

All event candidates pass the shared semantic policy first: statement type
(occurred / intent / negated / hypothetical / relayed / question / uncertain),
subject, impact grade and safety ruling are recorded in state_routing_log and
profile_impacts before any write.  Only a verified verbatim user quote with an
occurred, self-attributed onboarding / resignation / move may update
memory_states; intents and concerns go to time-windowed recent_focus, and
ambiguous or weak candidates go to pending review (critic C -> user only if
still unclear).

Late-arriving older evidence and superseded/withdrawn evidence can never
override newer current states; conflicts and uncertain candidates keep their
evidence and are marked for verification.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
from memory_hub.core import hub_errors  # noqa: E402
from memory_hub.core.hub_core import ensure_l0_history, fmt_ts, open_db, save_l0_profile  # noqa: E402
from memory_hub.managers import hub_profile, hub_state_policy  # noqa: E402
from memory_hub.pipeline import state_rules  # noqa: E402

OPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS v21_ops_state(name TEXT PRIMARY KEY, value TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS state_change_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  domain TEXT NOT NULL, key TEXT NOT NULL,
  old_value TEXT NOT NULL DEFAULT '', new_value TEXT NOT NULL DEFAULT '',
  change_type TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
  evidence_event_id INTEGER, evidence_conv_id TEXT NOT NULL DEFAULT '',
  evidence_row_id INTEGER, evidence_event_uid TEXT NOT NULL DEFAULT '', quote TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_state_change_log_at ON state_change_log(at DESC);
"""

# Backward-compatible aliases for existing internal callers/tests.
_current_state = state_rules.current_state
_apply_state = state_rules.apply_state
_close_state = state_rules.close_state
_clip = state_rules.clip
_find_company = state_rules.find_company
_find_place = state_rules.find_place


def _is_onboarding(text: str) -> bool:
    return hub_state_policy.is_self_occurred(text, "onboarding")


def _is_leaving(text: str) -> bool:
    return hub_state_policy.is_self_occurred(text, "resignation")


def _ensure_columns(db: sqlite3.Connection, table: str, specs: tuple) -> None:
    cols = {r[1] for r in db.execute(f"pragma table_info({table})")}
    if not cols:
        return
    for name, ddl in specs:
        if name not in cols:
            db.execute(f"alter table {table} add column {name} {ddl}")


_OPS_STATEMENTS = tuple(s.strip() for s in OPS_SCHEMA.split(";") if s.strip())


def _ensure_ops_no_commit(db: sqlite3.Connection) -> None:
    for statement in _OPS_STATEMENTS:
        db.execute(statement)
    hub_state_policy.ensure_schema(db)
    _ensure_columns(db, "state_change_log", (("evidence_event_uid", "TEXT NOT NULL DEFAULT ''"),))
    # Older databases have the table but not the evidence UID column.
    db.execute("CREATE INDEX IF NOT EXISTS idx_state_change_log_event ON state_change_log(evidence_event_uid)")
    _ensure_columns(db, "memory_states", (
        ("source_event_id", "INTEGER"),
        ("source_event_uid", "TEXT NOT NULL DEFAULT ''"),
    ))


def ensure_ops_schema(db: sqlite3.Connection, commit: bool = True) -> None:
    _ensure_ops_no_commit(db)
    if commit:
        db.commit()


def get_marker(db: sqlite3.Connection, name: str, default: Any = None) -> Any:
    r = db.execute("select value from v21_ops_state where name=?", (name,)).fetchone()
    return r[0] if r else default


def set_marker(db: sqlite3.Connection, name: str, value: Any) -> None:
    db.execute(
        "insert into v21_ops_state(name,value,updated_at) values(?,?,?) "
        "on conflict(name) do update set value=excluded.value, updated_at=excluded.updated_at",
        (name, str(value), time.time()),
    )


def _event_row_uid(cid: str, ev: Any) -> str:
    uid = ev["event_uid"] if "event_uid" in ev.keys() else ""
    if uid:
        return uid
    if "event_time" not in ev.keys():
        return ""
    from memory_hub.events.event_store import event_uid
    return event_uid(cid, {k: ev[k] for k in (
        "kind", "event", "quote", "entities", "status", "event_time", "row_ids")})


def _parse_json_list(raw: Any) -> list:
    try:
        val = json.loads(raw or "[]")
        return val if isinstance(val, list) else []
    except (TypeError, ValueError):
        return []


def _event_effective(ev: Any) -> float:
    return ev["stated_at"] or ev["event_ts"] or ev["created_at"] or time.time()


def _log_grading(db: sqlite3.Connection, ev: Any, decision: dict) -> None:
    try:
        hub_profile.log_impact(
            db, ev["id"], ev["conversation_id"],
            {"impact": decision["impact"],
             "reason": f"{decision['action']}:{decision['reason']}",
             "confidence": decision.get("confidence", 0.5)},
            commit=False, ensure=False,
        )
    except sqlite3.Error as exc:
        hub_errors.warn("state_maint.log_impact", exc)


def _enqueue_review(db: sqlite3.Connection, ev: Any, decision: dict, kind: str,
                    reason: str, extra: dict | None = None) -> int | None:
    from memory_hub.managers import hub_review

    quote = ev["quote"] or ""
    cid = ev["conversation_id"]
    ents = [str(x) for x in _parse_json_list(ev["entities"])]
    evidence = {
        "event_id": ev["id"], "event_uid": _event_row_uid(cid, ev),
        "conversation_id": cid, "row_id": (extra or {}).get("row_id"),
        "quote": quote[:600], "entities": ents,
        "semantic": decision["semantic"], "topics": decision.get("topics") or [],
        "state_topic": decision.get("state_topic") or "",
        "confidence": ev["confidence"] or "", "reason": reason,
        "needs_verification": True, "待核": True, "stated_at": _event_effective(ev),
    }
    if extra:
        evidence.update(extra)
    return hub_review.enqueue(
        db, kind, _clip(ev["event"] or quote or str(ev["id"]), 600), evidence=evidence,
        source_role="state_maint", confidence=float(decision.get("confidence") or 0.5),
        ref_table="event_index", ref_id=ev["id"],
    )


def _route_one_event(db: sqlite3.Connection, ev: Any) -> list[dict]:
    cid = ev["conversation_id"]
    quote = ev["quote"] or ""
    row_ids = _parse_json_list(ev["row_ids"])
    event_uid = _event_row_uid(cid, ev)
    verified = hub_state_policy.verify_quote(db, cid, row_ids, quote)
    semantic_raw = ev["semantic"] if "semantic" in ev.keys() else ""
    decision = hub_state_policy.adjudicate(
        ev["event"] or "", quote, ev["kind"] or "", ev["confidence"] or "",
        source=ev["source"] or "", structured=semantic_raw,
        quote_verified=verified is not None,
    )
    row_id = verified["row_id"] if verified else (row_ids[0] if row_ids else None)
    _log_grading(db, ev, decision)
    hub_state_policy.log_routing(
        db, event_id=ev["id"], event_uid=event_uid, conversation_id=cid,
        event=ev["event"] or "", quote=quote, decision=decision,
        verified_row_id=verified["row_id"] if verified else None,
    )
    action = decision["action"]
    changes: list[dict] = []
    if action == "focus":
        topic = _clip(ev["event"] or quote, 120)
        if topic:
            rid = hub_profile.upsert_focus(
                db, topic, decision.get("category") or "interest",
                evidence={"row_id": row_id, "quote": quote[:300], "event_id": ev["id"],
                          "event_uid": event_uid, "conversation_id": cid,
                          "statement_type": decision["semantic"].get("statement_type"),
                          "action": action, "reason": decision["reason"]},
                stated_at=_event_effective(ev), commit=False, ensure=False,
            )
            changes.append({"type": "focus", "category": decision.get("category") or "interest",
                            "event_id": ev["id"], "reason": decision["reason"], "focus_id": rid})
        return changes
    if action == "review":
        sem_topics = set(decision.get("topics") or []) | set(decision["semantic"].get("event_topics") or [])
        state_topics = sem_topics & set(hub_state_policy._MANAGED_TOPICS)
        kind = "state_review" if state_topics else "profile_review"
        item_id = _enqueue_review(db, ev, decision, kind, decision["reason"],
                                 {"row_id": row_id, "event": ev["event"] or ""})
        changes.append({"type": "review", "kind": kind, "event_id": ev["id"],
                        "review_id": item_id, "reason": decision["reason"]})
        return changes
    if action == "state":
        state_changes, status = state_rules.apply_event_rules(db, ev, decision, verified)
        if status == "applied":
            changes.extend(state_changes)
        elif status in ("company_mismatch", "missing_entity", "conflict"):
            item_id = _enqueue_review(db, ev, decision, "state_review", status,
                                     {"row_id": row_id, "event": ev["event"] or ""})
            changes.append({"type": "review", "kind": "state_review", "event_id": ev["id"],
                            "review_id": item_id, "reason": status})
        # late / no_current_state / noop: preserve current state; basis already logged
        return changes
    return changes


def process_events(db: sqlite3.Connection, scan_all: bool = False) -> list[dict]:
    ensure_ops_schema(db)
    from memory_hub.events import event_build
    from memory_hub.managers import hub_review
    event_build.ensure_event_schema(db)
    hub_profile.ensure_schema(db)
    hub_review.ensure_schema(db)
    marker_name = "last_state_change_seq"
    cursor = _bootstrap_change_cursor(db, scan_all)
    pending = db.execute(_CHANGE_SELECT + " where seq>? order by seq", (int(cursor or 0),)).fetchall()
    max_seq = int(pending[-1]["seq"]) if pending else int(cursor or 0)
    changes = []
    for ch in pending:
        if ch["change_type"] in ("withdrawn", "superseded", "deleted"):
            changes.extend(_invalidate_for_change(db, ch))
    items = []
    for ch in pending:
        if ch["change_type"] in ("added", "republished"):
            ev = _resolve_active_event(db, ch)
            if ev is not None:
                items.append((ch, ev))
    items.sort(key=lambda pair: (
        pair[1]["stated_at"] if pair[1]["stated_at"] is not None else
        (pair[1]["event_ts"] if pair[1]["event_ts"] is not None else
         (pair[1]["created_at"] if pair[1]["created_at"] is not None else 0.0)),
        pair[0]["seq"]))
    known_kinds = ("fact", "result", "decision", "plan", "hypothesis", "relay_ai", "ai_analysis")
    for _, ev in items:
        if (ev["source"] or "") == "user" and (ev["kind"] or "") in known_kinds:
            changes.extend(_route_one_event(db, ev))
    set_marker(db, marker_name, max_seq)
    db.commit()
    return changes


def apply_state_candidate(db: sqlite3.Connection, ev: Any, decision: dict,
                          verified: dict | None, *, source: str = "auto_events",
                          review_note: str = "") -> tuple[list[dict], str]:
    """Shared state write entry used by auto maintenance and verified writeback."""
    _ensure_ops_no_commit(db)
    return state_rules.apply_event_rules(db, ev, decision, verified, source=source,
                                         review_note=review_note)


def _review_evidence(item: dict) -> dict:
    raw = item.get("evidence")
    if isinstance(raw, dict):
        return raw
    try:
        obj = json.loads(raw or "{}")
        return obj if isinstance(obj, dict) else {}
    except (TypeError, ValueError):
        return {}


def _review_quotes(ev: dict) -> list[dict]:
    out: list[dict] = []
    for key in ("valid_evidence", "support"):
        for rec in ev.get(key) or []:
            if isinstance(rec, dict) and rec.get("quote"):
                out.append(rec)
    if ev.get("quote"):
        out.append({"row_id": ev.get("row_id"), "quote": ev.get("quote"),
                    "conversation_id": ev.get("conversation_id")})
    return out


def apply_review_decision(db: sqlite3.Connection, item: dict, *, source: str = "human_confirmed",
                          note: str = "") -> list[str]:
    """Apply a confirmed state_review item after re-verifying verbatim evidence."""
    ev = _review_evidence(item)
    route = ev.get("route") if isinstance(ev.get("route"), dict) else {}
    event_text = route.get("event") or ev.get("event") or item.get("proposition") or ""
    entities = route.get("entities") or ev.get("entities") or []
    event_id = route.get("event_id") or ev.get("event_id") or item.get("ref_id")
    event_uid = route.get("event_uid") or ev.get("event_uid") or ""
    for rec in _review_quotes(ev):
        quote = str(rec.get("quote") or "")
        cid = str(rec.get("conversation_id") or ev.get("conversation_id") or "")
        row_id = rec.get("row_id") or ev.get("row_id")
        verified = hub_state_policy.verify_quote(db, cid, [row_id] if row_id else [], quote)
        if verified is None:
            continue
        decision = hub_state_policy.adjudicate(
            event_text, quote, "fact", "high", source="user", structured=None, quote_verified=True,
        )
        if decision["action"] != "state":
            continue
        eff = verified.get("created_at") or ev.get("stated_at") or time.time()
        synthetic = {
            "id": event_id, "conversation_id": cid, "event": event_text or quote,
            "entities": json.dumps(entities if isinstance(entities, list) else [],
                                   ensure_ascii=False),
            "status": "", "source": "user", "quote": quote,
            "row_ids": json.dumps([verified["row_id"]]), "confidence": "high",
            "created_at": verified.get("created_at"), "kind": "fact",
            "stated_at": eff, "event_ts": None, "event_uid": event_uid,
            "lifecycle": "active", "semantic": "",
        }
        changes, status = apply_state_candidate(
            db, synthetic, decision, verified, source=source,
            review_note=note or "复核确认",
        )
        if status == "applied" and changes:
            hub_state_policy.log_routing(
                db, event_id=event_id, event_uid=event_uid, conversation_id=cid,
                event=event_text or quote, quote=quote, decision=decision,
                verified_row_id=verified["row_id"],
            )
            names = []
            for c in changes:
                if c["type"] == "move":
                    names.append("memory_states:life.residence")
                else:
                    names.extend(["memory_states:career.company", "memory_states:career.role"])
            names.append("state_change_log")
            return list(dict.fromkeys(names))
    return []


_CHANGE_SELECT = (
    "select seq,at,cid,event_id,event_uid,change_type,version_id,related_event_uid,detail "
    "from event_change_log"
)
_EVENT_SELECT = (
    "select id,conversation_id,event_time,event,entities,status,source,quote,row_ids,confidence,model,"
    "created_at,kind,stated_at,event_ts,event_uid,lifecycle,semantic from event_index"
)


def _seed_legacy_changes(db: sqlite3.Connection, where_sql: str, params: tuple, detail: str) -> int:
    rows = db.execute(
        "select id,conversation_id,event_uid from event_index "
        "where coalesce(lifecycle,'active')='active' " + where_sql + " order by id", params).fetchall()
    seeded = 0
    for r in rows:
        if db.execute("select 1 from event_change_log where event_id=? and cid=? and change_type='added' limit 1",
                      (r["id"], r["conversation_id"])).fetchone():
            continue
        db.execute("insert into event_change_log(at,cid,event_id,event_uid,change_type,detail) "
                   "values(?,?,?,?,?,?)",
                   (time.time(), r["conversation_id"], r["id"], r["event_uid"] or "", "added", detail))
        seeded += 1
    return seeded


def _bootstrap_change_cursor(db: sqlite3.Connection, scan_all: bool) -> int:
    marker = get_marker(db, "last_state_change_seq")
    if marker is not None:
        return int(marker or 0)
    max_seq = db.execute("select coalesce(max(seq),0) from event_change_log").fetchone()[0]
    old_marker = get_marker(db, "last_state_event_id")
    if old_marker is not None:
        _seed_legacy_changes(db, "and id>?", (int(old_marker or 0),), "legacy_tail")
    elif max_seq == 0 and scan_all:
        _seed_legacy_changes(db, "", (), "scan_all")
    return 0


def _resolve_active_event(db: sqlite3.Connection, ch: Any):
    row = None
    if ch["event_id"]:
        row = db.execute(_EVENT_SELECT + " where id=?", (ch["event_id"],)).fetchone()
        if row is not None:
            mismatch = ((ch["cid"] and row["conversation_id"] != ch["cid"])
                        or (ch["event_uid"] and (row["event_uid"] or "") != ch["event_uid"])
                        or (row["lifecycle"] or "active") != "active")
            if mismatch:
                row = None
    if row is None and ch["event_uid"]:
        row = db.execute(
            _EVENT_SELECT + " where event_uid=? and conversation_id=? and coalesce(lifecycle,'active')='active' "
            "order by id desc limit 1", (ch["event_uid"], ch["cid"])).fetchone()
    if row is None:
        hub_errors.warn("state_maint.event_ref", ValueError(
            f"unresolved event change seq={ch['seq']} id={ch['event_id']} uid={ch['event_uid']}"))
    return row


def _resolve_old_event(db: sqlite3.Connection, ch: Any):
    row = None
    if ch["event_id"]:
        row = db.execute(_EVENT_SELECT + " where id=?", (ch["event_id"],)).fetchone()
        if row is not None:
            if ((ch["cid"] and row["conversation_id"] != ch["cid"])
                    or (ch["event_uid"] and (row["event_uid"] or "") != ch["event_uid"])):
                row = None
    if row is None and ch["event_uid"]:
        row = db.execute(_EVENT_SELECT + " where event_uid=? and conversation_id=? order by id desc limit 1",
                         (ch["event_uid"], ch["cid"])).fetchone()
    return row


def _state_from_event(cur: Any, old_uid: str, old_id: Any, conv: str, quote: str) -> bool:
    su = cur["source_event_uid"] or ""
    if old_uid and su:
        return su == old_uid
    sid = cur["source_event_id"]
    if sid is not None and old_id is not None:
        return int(sid) == int(old_id) and (cur["source_conv_id"] or "") == conv
    return bool(quote) and (cur["source_conv_id"] or "") == conv and (cur["quote"] or "") == quote


def _invalidate_for_change(db: sqlite3.Connection, ch: Any) -> list:
    row = _resolve_old_event(db, ch)
    old_id = row["id"] if row is not None else ch["event_id"]
    old_uid = ((row["event_uid"] if row is not None else "") or ch["event_uid"] or "")
    if row is not None and not old_uid:
        old_uid = _event_row_uid(row["conversation_id"], row)
    conv = (row["conversation_id"] if row is not None else ch["cid"]) or ""
    quote = (row["quote"] if row is not None else "") or ""
    text = (row["event"] if row is not None else "") or quote or old_uid or str(old_id or "")
    label = "内容变化" if ch["change_type"] == "superseded" else "撤回"
    prior = db.execute(
        "select distinct domain,key from state_change_log where "
        "(evidence_event_uid=? and evidence_event_uid<>'') or "
        "(evidence_event_uid='' and evidence_event_id=? and evidence_conv_id=?)",
        (old_uid, old_id, conv)).fetchall()
    if not prior:
        return []
    invalidated = []
    now = time.time()
    reason = f"旧证据{label}：{text[:120]}（{conv}）"
    for item in prior:
        domain, key = item["domain"], item["key"]
        cur = _current_state(db, domain, key)
        if cur is None or not _state_from_event(cur, old_uid, old_id, conv, quote):
            continue
        vt = now
        cur_from = float(cur["effective_from"] or 0)
        if vt <= cur_from:
            vt = cur_from + 1.0
        note = _clip((cur["note"] or "") + f" [冲突待审 {fmt_ts(now)}：旧证据{label}]", 1200)
        db.execute("update memory_states set valid_to=?, confidence='low', note=?, updated_at=? where id=?",
                   (vt, note, now, cur["id"]))
        db.execute(
            "insert into state_change_log(at,domain,key,old_value,new_value,change_type,reason,"
            "evidence_event_id,evidence_conv_id,evidence_row_id,evidence_event_uid,quote) "
            "values(?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, domain, key, (cur["value"] or "")[:4000], "(冲突待审)", "conflict", reason[:1000],
             old_id, conv[:512], None, old_uid[:64], quote[:1200]))
        invalidated.append({"domain": domain, "key": key})
    try:
        from memory_hub.managers import hub_review
        hub_review.enqueue(
            db, "conflict", f"旧证据{label}待核：{text[:120]}（{conv}）",
            evidence={"event_id": old_id, "event_uid": old_uid, "conversation_id": conv,
                      "change_type": ch["change_type"], "quote": quote[:300], "invalidated": invalidated},
            source_role="state_maint", confidence=0.25, ref_table="event_index", ref_id=old_id)
    except Exception as exc:
        hub_errors.alert("state_maint.conflict_enqueue", exc)
        raise
    return [{"type": "conflict", "event_id": old_id, "event_uid": old_uid,
             "change_type": ch["change_type"], "reason": reason,
             "invalidated": [f"{x['domain']}/{x['key']}" for x in invalidated]}]


def _state_snapshot(db: sqlite3.Connection) -> list[dict]:
    from memory_hub.core import hub_read_policy

    rows = db.execute(
        "select id,domain,key,value,effective_from,confidence,note from memory_states "
        "where valid_to is null order by domain,key,effective_from"
    ).fetchall()
    issues = hub_read_policy.state_issues(rows)
    return [{"domain": r["domain"], "key": r["key"], "value": r["value"],
             "effective_from": r["effective_from"], "id": r["id"]}
            for r in rows if int(r["id"]) not in issues]


def _render_status(snapshot: list[dict]) -> str:
    lines = ["[当前状态画像（自动汇总自 memory_states；历史版本可查）]"]
    for s in snapshot:
        lines.append(f"- {s['domain']}/{s['key']}（自 {fmt_ts(s['effective_from'])}）：{s['value']}")
    return "\n".join(lines)


def sync_current_status_l0(db: sqlite3.Connection, extra_reason: str = "",
                           commit: bool = True) -> dict:
    ensure_ops_schema(db, commit=commit)
    ensure_l0_history(db, commit=commit)
    snap = _state_snapshot(db)
    content = _render_status(snap)
    cur = db.execute("select content from l0_profile where key='current_status'").fetchone()
    hist = db.execute(
        "select version,evidence,created_at from l0_profile_history where key='current_status' "
        "order by version desc limit 1"
    ).fetchone()
    if cur and cur["content"] == content:
        return {"changed": False, "version": (hist["version"] if hist else 1)}
    reasons = []
    if extra_reason:
        reasons.append(extra_reason)
    if hist:
        try:
            for r in db.execute("select change_type,reason from state_change_log where at >= ? order by id",
                                (float(hist["created_at"] or 0) - 1,)):
                label = {"onboarding": "新入职", "resignation": "离职/辞退", "move": "搬家",
                         "conflict": "冲突待审"}.get(r["change_type"], "状态变化")
                reasons.append(f"{label}：{r['reason']}")
        except sqlite3.Error as exc:
            hub_errors.warn("state_maint.history_evidence", exc)
        if not reasons:
            try:
                old = [(x["domain"], x["key"], x["value"]) for x in json.loads(hist["evidence"] or "[]")]
            except (TypeError, ValueError, KeyError) as exc:
                hub_errors.warn("state_maint.history_parse", exc)
                old = []
            oldmap = {(d, k): v for d, k, v in old}
            newmap = {(s["domain"], s["key"]): s["value"] for s in snap}
            for (d, k), v in newmap.items():
                if (d, k) not in oldmap:
                    reasons.append(f"新增 {d}/{k}：{v[:50]}")
                elif oldmap[(d, k)] != v:
                    tag = "新入职" if "入职" in v else ("离职" if ("离职" in v or "辞退" in v) else "状态变化")
                    reasons.append(f"{tag}：{d}/{k} 由「{oldmap[(d,k)][:36]}」变为「{v[:50]}」")
            for (d, k), v in oldmap.items():
                if (d, k) not in newmap:
                    reasons.append(f"状态失效：{d}/{k}（{v[:40]}）")
    if not hist and not reasons:
        bits = []
        role = _current_state(db, "career", "role")
        comp = _current_state(db, "career", "company")
        if role:
            bits.append(f"岗位：{role['value'][:60]}")
        if comp:
            bits.append(f"公司：{comp['value'][:60]}")
        reasons.append("初始版本：" + ("；".join(bits) if bits else "汇总当前有效 memory_states"))
    reason = "；".join(dict.fromkeys(r for r in reasons if r))[:2000] or "状态汇总更新"
    res = save_l0_profile(
        db, "current_status", content, category="profile", source="auto_state",
        change_reason=reason, change_type="state_sync",
        evidence=json.dumps(snap, ensure_ascii=False)[:8000], commit=False,
    )
    if commit:
        db.commit()
    return {"changed": res["changed"], "version": res["version"], "reason": reason}


def maintain(db: sqlite3.Connection, scan_all: bool = False, extra_reason: str = "") -> dict:
    ensure_ops_schema(db)
    changes = process_events(db, scan_all=scan_all)
    extra = "；".join(dict.fromkeys(c["reason"] for c in changes if c.get("reason")))[:1500]
    l0 = sync_current_status_l0(db, extra_reason=extra)
    return {"state_changes": changes, "l0_current_status": l0}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=hub_config.DB_PATH)
    ap.add_argument("--scan-all", action="store_true", help="process all historical events (dry-ish: deterministic rules)")
    a = ap.parse_args()
    db = open_db(a.db)
    res = maintain(db, scan_all=a.scan_all)
    db.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
