#!/usr/bin/env python3
"""Write back a human (or critic) decision into the memory layers.

Every decision is applied through one atomic, idempotent, traceable place so
that confirming an item in the review queue has the same effect as manager C
resolving it automatically.  Explicit structured targets update dated states
(and the versioned L0 current_status), while repeats never create two active
``profile/verified_change`` rows.  Rejections/retractions close the matching
authoritative state instead of leaving a wrong answer in force.
"""
from __future__ import annotations

import json
import time
from typing import Any

from memory_hub.core import hub_errors


def _evidence(item: dict) -> dict:
    raw = item.get("evidence")
    if isinstance(raw, dict):
        return dict(raw)
    try:
        obj = json.loads(raw or "{}")
        return obj if isinstance(obj, dict) else {}
    except (TypeError, ValueError):
        return {}


def _first_quote(item: dict, ev: dict | None = None) -> dict:
    ev = ev if isinstance(ev, dict) else _evidence(item)
    for key in ("support", "valid_evidence", "contradict"):
        for e in ev.get(key) or []:
            if isinstance(e, dict) and e.get("quote"):
                return e
    if isinstance(ev.get("quote"), str):
        return {"quote": ev["quote"], "row_id": ev.get("row_id"),
                "conversation_id": ev.get("conversation_id"),
                "created_at": ev.get("created_at") or ev.get("at")}
    return {}


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_targets(obj: Any, default_domain: str = "") -> list[dict]:
    out: list[dict] = []
    if isinstance(obj, str):
        text = obj.strip()
        if not text:
            return out
        try:
            obj = json.loads(text)
        except (TypeError, ValueError):
            return out
    if isinstance(obj, list):
        for x in obj:
            out.extend(_parse_targets(x, default_domain))
        return out
    if not isinstance(obj, dict):
        return out
    dom = str(obj.get("domain") or default_domain or "").strip().lower()
    key = str(obj.get("key") or "").strip().lower()
    val = obj.get("value")
    if dom and key and val not in (None, ""):
        out.append({
            "domain": dom[:64], "key": key[:96], "value": str(val).strip()[:4000],
            "effective_from": obj.get("effective_from") or obj.get("stated_at"),
            "stability": obj.get("stability"), "change_type": obj.get("change_type"),
            "reason": obj.get("reason"), "note": obj.get("note"),
        })
    fields = obj.get("fields") or obj.get("related_fields") or obj.get("related")
    if isinstance(fields, dict):
        for k, v in fields.items():
            if isinstance(v, dict):
                v2 = dict(v)
                v2.setdefault("domain", dom)
                v2.setdefault("key", k)
                out.extend(_parse_targets(v2, dom))
            elif dom and str(k).strip() and v not in (None, ""):
                out.append({"domain": dom, "key": str(k).strip().lower()[:96],
                            "value": str(v).strip()[:4000]})
    elif isinstance(fields, list):
        for v in fields:
            out.extend(_parse_targets(v, dom))
    return out


def _structured_targets(item: dict, ev: dict) -> list[dict]:
    raw_sources = [
        item.get("target"), item.get("state_target"), item.get("structured_target"),
        ev.get("target"), ev.get("state_target"), ev.get("structured_target"),
        ev.get("state_fields"), ev.get("target_fields"),
    ]
    if all(k in ev for k in ("domain", "key", "value")):
        raw_sources.append({k: ev.get(k) for k in ("domain", "key", "value", "effective_from")})
    if all(k in item for k in ("domain", "key", "value")):
        raw_sources.append({k: item.get(k) for k in ("domain", "key", "value")})
    out: list[dict] = []
    seen = set()
    for raw in raw_sources:
        for t in _parse_targets(raw):
            sig = (t["domain"], t["key"], t["value"])
            if sig not in seen:
                seen.add(sig)
                out.append(t)
    return out[:20]


def _refs(item: dict, ev: dict) -> dict:
    q = _first_quote(item, ev)
    cid = str(ev.get("conversation_id") or q.get("conversation_id") or
              (item.get("conversation_id") if isinstance(item, dict) else "") or "")
    row_id = q.get("row_id") or ev.get("row_id")
    event_id = ev.get("event_id") or ev.get("source_event_id")
    if item.get("ref_table") == "event_index" and item.get("ref_id"):
        event_id = event_id or item.get("ref_id")
    return {
        "conversation_id": cid, "row_id": row_id, "event_id": event_id,
        "event_uid": str(ev.get("event_uid") or "")[:64],
        "quote": str(q.get("quote") or ev.get("quote") or "")[:1200],
        "created_at": q.get("created_at") or ev.get("stated_at") or ev.get("at"),
    }


def _apply_targets(db, item: dict, ev: dict, targets: list[dict], source: str, note: str,
                   now: float, writes: list[str]) -> bool:
    if not targets:
        return False
    from memory_hub.pipeline import state_maint, state_rules

    state_maint.ensure_ops_schema(db, commit=False)
    refs = _refs(item, ev)
    changed = False
    for t in targets:
        eff = _as_float(t.get("effective_from")) or _as_float(refs.get("created_at")) \
            or _as_float(item.get("created_at")) or now
        dom, key, val = t["domain"], t["key"], t["value"]
        reason = (t.get("reason") or note or f"结构化目标确认 {dom}/{key}")[:1000]
        eff = eff or now
        applied = state_rules.apply_state(
            db, dom, key, val, effective_from=eff,
            source=(source if source in ("human_confirmed", "critic_c") else "human_confirmed"),
            source_conv_id=refs["conversation_id"], source_row_id=refs["row_id"],
            quote=refs["quote"], note=str(t.get("note") or "结构化目标经人工/C复核确认")[:1200],
            confidence="high", stability=str(t.get("stability") or "evolving")[:40],
            change_type=str(t.get("change_type") or "confirmed")[:40], reason=reason,
            event_id=refs["event_id"], event_uid=refs["event_uid"],
        )
        if applied:
            changed = True
            writes.extend([f"memory_states:{dom}.{key}", "state_change_log"])
    if changed:
        try:
            sync = state_maint.sync_current_status_l0(
                db, extra_reason=f"复核确认结构化目标：{note or '人工/C 确认'}", commit=False,
            )
            if sync.get("changed"):
                writes.append("l0_profile:current_status")
        except Exception as exc:
            hub_errors.alert("writeback.current_status", exc)
            raise
    return changed


def _close_matching(db, item: dict, ev: dict, targets: list[dict], source: str, note: str,
                    now: float, writes: list[str]) -> bool:
    """Close authoritative states that came from the rejected/retracted item."""
    from memory_hub.pipeline import state_maint, state_rules

    state_maint.ensure_ops_schema(db, commit=False)
    refs = _refs(item, ev)
    prop = str(item.get("proposition") or "").strip()
    closed = False
    candidates: list[tuple[str, str, str]] = []
    if prop:
        candidates.append(("profile", "verified_change", prop))
    for t in targets:
        candidates.append((t["domain"], t["key"], t["value"]))
    if item.get("status") == "confirmed" and refs["quote"] and refs["conversation_id"]:
        try:
            rows = db.execute(
                "select domain,key,value from memory_states where valid_to is null "
                "and quote=? and source_conv_id=?", (refs["quote"], refs["conversation_id"]),
            ).fetchall()
            for r in rows:
                candidates.append((r["domain"], r["key"], r["value"]))
        except Exception as exc:
            hub_errors.warn("writeback.retract_scan", exc)
    seen = set()
    close_reason = (note or "用户驳回/撤回，不再作为权威事实")[:1000]
    for dom, key, expected in candidates:
        sig = (dom, key, expected)
        if sig in seen or not dom or not key:
            continue
        seen.add(sig)
        cur = state_rules.current_state(db, dom, key)
        if cur is None or str(cur["value"] or "") != str(expected or ""):
            continue
        if item.get("kind") in ("state_review", "profile_review"):
            if item.get("status") != "confirmed":
                continue
            if refs["row_id"] and cur["source_row_id"] and cur["source_row_id"] != refs["row_id"]:
                continue
        applied = state_rules.close_state(
            db, dom, key, now, change_type="retracted", reason=close_reason,
            source_conv_id=refs["conversation_id"], source_row_id=refs["row_id"],
            quote=refs["quote"], event_id=refs["event_id"], event_uid=refs["event_uid"],
        )
        if applied:
            closed = True
            writes.extend([f"memory_states:{dom}.{key}:closed", "state_change_log"])
    if closed:
        try:
            sync = state_maint.sync_current_status_l0(
                db, extra_reason=f"驳回/撤回旧结论：{note or prop[:60]}", commit=False,
            )
            if sync.get("changed"):
                writes.append("l0_profile:current_status")
        except Exception as exc:
            hub_errors.alert("writeback.current_status_retract", exc)
            raise
    return closed


def _impact_rejected(db, refs: dict, note: str, now: float, writes: list[str],
                     reason: str) -> None:
    from memory_hub.managers import hub_profile

    hub_profile.ensure_schema(db)
    why = (note or reason)[:300]
    if db.execute(
        "select 1 from profile_impacts where conversation_id=? and impact='rejected' and reason=?",
        (refs.get("conversation_id") or "", why),
    ).fetchone():
        return
    db.execute(
        "insert into profile_impacts(conversation_id,impact,reason,confidence,created_at) "
        "values(?,'rejected',?,0.99,?)",
        (refs.get("conversation_id") or "", why, now),
    )
    writes.append("profile_impacts:rejected")


def apply_decision(db, item: dict, verdict: str, *, source: str = "human_confirmed",
                   note: str = "") -> list[str]:
    """Apply confirm/reject atomically; returns a list of writes (idempotent)."""
    writes: list[str] = []
    kind = item.get("kind", "")
    now = time.time()
    ev = _evidence(item) if isinstance(item, dict) else {}
    refs = _refs(item, ev)
    # An agent may verify a quotation, never arbitrary field assignments in its metadata.
    targets = _structured_targets(item, ev) if source == "human_confirmed" else []
    own_tx = not db.in_transaction
    try:
        if own_tx:
            db.execute("begin immediate")

        if kind == "profile_review":
            from memory_hub.managers import hub_profile
            from memory_hub.pipeline import state_maint, state_rules

            hub_profile.ensure_schema(db)
            if verdict == "confirm":
                state_maint.ensure_ops_schema(db, commit=False)
                src = "human_confirmed" if source == "human_confirmed" else "critic_c"
                prop = str(item["proposition"])[:600]
                eff = _as_float(refs.get("created_at")) or now
                applied = state_rules.apply_state(
                    db, "profile", "verified_change", prop, effective_from=eff,
                    source=src, source_conv_id=refs["conversation_id"],
                    source_row_id=refs["row_id"], quote=refs["quote"],
                    note="确认后的画像变更", confidence="high", stability="stable",
                    change_type="confirmed", reason=(note or "人工确认画像变更")[:1000],
                    event_id=refs["event_id"], event_uid=refs["event_uid"],
                )
                if applied:
                    writes.extend(["memory_states:profile.verified_change", "state_change_log"])
                if targets:
                    _apply_targets(db, item, ev, targets, src, note, now, writes)
                elif refs["conversation_id"] and refs["quote"]:
                    writes.extend(state_maint.apply_review_decision(db, item, source=src, note=note))
                if applied and "l0_profile:current_status" not in writes:
                    if state_maint.sync_current_status_l0(db, extra_reason=note, commit=False).get("changed"):
                        writes.append("l0_profile:current_status")
            elif verdict == "reject":
                _impact_rejected(db, refs, note, now, writes, "人工驳回画像变更")
                _close_matching(db, item, ev, targets, source, note, now, writes)

        elif kind == "state_review":
            if verdict == "confirm":
                from memory_hub.pipeline import state_maint
                src = "human_confirmed" if source == "human_confirmed" else source or "critic_c"
                merged = dict(item)
                if targets:
                    merged["_targets_applied"] = targets
                writes.extend(state_maint.apply_review_decision(
                    db, merged, source=src, note=note or "复核确认",
                ))
                if targets:
                    _apply_targets(db, item, ev, targets, src, note, now, writes)
                if state_maint.sync_current_status_l0(
                        db, extra_reason=note or "复核确认", commit=False).get("changed"):
                    if "l0_profile:current_status" not in writes:
                        writes.append("l0_profile:current_status")
            elif verdict == "reject":
                _impact_rejected(db, refs, note, now, writes, "人工驳回状态变更")
                _close_matching(db, item, ev, targets, source, note, now, writes)

        elif kind == "low_confidence" and item.get("ref_table") == "event_index" and item.get("ref_id"):
            cols = {r[1] for r in db.execute("pragma table_info(event_index)")}
            if "confidence" in cols:
                new_conf = "high" if verdict == "confirm" else "low"
                old = db.execute("select confidence from event_index where id=?",
                                 (item["ref_id"],)).fetchone()
                if old is not None and (old["confidence"] or "") != new_conf:
                    db.execute("update event_index set confidence=? where id=?",
                               (new_conf, item["ref_id"]))
                    writes.append(f"event_index.confidence={new_conf}")

        elif kind == "endorsement":
            if verdict == "confirm":
                if item.get("ref_id") is not None:
                    db.execute("update user_endorsements set status='promoted' where id=? "
                               "and status<>'promoted'", (item["ref_id"],))
                writes.append("user_endorsements:promoted→confirmed_answers")
            elif verdict == "reject":
                if item.get("ref_id") is not None:
                    db.execute("update user_endorsements set status='retracted' where id=? "
                               "and status<>'retracted'", (item["ref_id"],))
                _close_matching(db, item, ev, targets, source, note, now, writes)

        if verdict == "reject" and kind in ("conflict",):
            _close_matching(db, item, ev, targets, source, note, now, writes)

        if own_tx:
            db.commit()
    except Exception:
        if own_tx:
            db.rollback()
        raise
    return writes
