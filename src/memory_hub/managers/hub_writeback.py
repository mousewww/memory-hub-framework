#!/usr/bin/env python3
"""Write back a human (or critic) decision into the memory layers.

Every decision is applied through one place so that confirming an item in the
review queue has the same effect as manager C resolving it automatically.
"""
from __future__ import annotations

import json
import time
from memory_hub.core import hub_errors


def _first_quote(item: dict) -> dict:
    raw = item.get("evidence")
    if isinstance(raw, dict):
        ev = raw
    else:
        try:
            ev = json.loads(raw or "{}")
        except Exception:
            ev = {}
    if not isinstance(ev, dict):
        ev = {}
    for key in ("support", "valid_evidence", "contradict"):
        for e in ev.get(key) or []:
            if isinstance(e, dict) and e.get("quote"):
                return e
    if isinstance(ev.get("quote"), str):
        return {"quote": ev["quote"], "row_id": ev.get("row_id"),
                "conversation_id": ev.get("conversation_id"), "created_at": ev.get("at")}
    return {}


def apply_decision(db, item: dict, verdict: str, *, source: str = "human_confirmed",
                   note: str = "") -> list[str]:
    """Apply confirm/reject to the relevant tables; returns a list of writes."""
    writes = []
    kind = item.get("kind", "")
    now = time.time()
    ev = _first_quote(item)

    if kind == "profile_review":
        try:
            from memory_hub.managers import hub_profile
            hub_profile.ensure_schema(db)
        except Exception as e:
            hub_errors.alert("writeback.profile_schema", e)
            raise
        if verdict == "confirm":
            src = "human_confirmed" if source == "human_confirmed" else "critic_c"
            db.execute(
                "insert into memory_states(domain,key,value,stability,confidence,stated_at,effective_from,"
                "source,source_conv_id,source_row_id,quote,note,created_at,updated_at) "
                "values('profile','verified_change',?,'stable','high',?,?,?,?,?,?,'确认后的画像变更',?,?)",
                (str(item["proposition"])[:600], ev.get("created_at") or now, now, src,
                 ev.get("conversation_id") or "", ev.get("row_id"),
                 ev.get("quote") or "", now, now),
            )
            writes.append("memory_states:profile.verified_change")
            try:
                from memory_hub.pipeline import state_maint
                state_maint.ensure_ops_schema(db)
            except Exception as e:
                hub_errors.alert("writeback.ops_schema", e)
                raise
            cols = {r[1] for r in db.execute("pragma table_info(state_change_log)")} if db.execute(
                "select 1 from sqlite_master where type='table' and name='state_change_log'"
            ).fetchone() else set()
            if {"domain", "key", "new_value", "reason"} <= cols:
                db.execute(
                    "insert into state_change_log(at,domain,key,old_value,new_value,change_type,reason,"
                    "evidence_conv_id,evidence_row_id,quote) values(?,?,?,?,?,?,?,?,?,?)",
                    (now, "profile", "verified_change", "", str(item["proposition"])[:600],
                     "confirmed", (note or "人工确认画像变更")[:500],
                     ev.get("conversation_id") or "", ev.get("row_id"), ev.get("quote") or ""),
                )
                writes.append("state_change_log")
        elif verdict == "reject":
            try:
                from memory_hub.managers import hub_profile

                hub_profile.ensure_schema(db)
                db.execute(
                    "insert into profile_impacts(conversation_id,impact,reason,confidence,created_at) "
                    "values(?,'rejected',?,0.99,?)",
                    (ev.get("conversation_id") or "", (note or "人工驳回画像变更")[:300], now),
                )
                writes.append("profile_impacts:rejected")
            except Exception as e:
                hub_errors.alert("writeback.reject", e)
                raise

    elif kind == "low_confidence" and item.get("ref_table") == "event_index" and item.get("ref_id"):
        cols = {r[1] for r in db.execute("pragma table_info(event_index)")}
        if "confidence" in cols:
            new_conf = "high" if verdict == "confirm" else "low"
            db.execute("update event_index set confidence=? where id=?", (new_conf, item["ref_id"]))
            writes.append(f"event_index.confidence={new_conf}")

    elif kind == "endorsement" and verdict == "confirm":
        # Promoted endorsements are surfaced by hub_feedback.load_rules with
        # explicit provenance ("由助手提出"), never mixed into raw user facts.
        writes.append("user_endorsements:promoted→confirmed_answers")

    db.commit()
    return writes
