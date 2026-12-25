#!/usr/bin/env python3
"""Automatic maintenance of dated memory_states and the versioned L0 current-status profile.

Deterministic, evidence-bound rules only (user-sourced events):
- onboarding  -> supersede career/company + career/role
- resignation -> close career/company, mark career/role as left
- moving      -> update life/residence

Every change carries the verbatim user quote, conversation id, row id and event id,
is logged in state_change_log, and produces a new versioned L0 'current_status'
entry whose change_reason names the factual change (e.g. 新入职/离职).
Old L0 versions stay in l0_profile_history and can be read with memory_profile.
"""
import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
sys.path.insert(0, str(BASE))
from memory_hub.core.hub_core import ensure_l0_history, fmt_ts, open_db, save_l0_profile  # noqa: E402

OPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS v21_ops_state(name TEXT PRIMARY KEY, value TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS state_change_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  domain TEXT NOT NULL, key TEXT NOT NULL,
  old_value TEXT NOT NULL DEFAULT '', new_value TEXT NOT NULL DEFAULT '',
  change_type TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
  evidence_event_id INTEGER, evidence_conv_id TEXT NOT NULL DEFAULT '',
  evidence_row_id INTEGER, quote TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_state_change_log_at ON state_change_log(at DESC);
"""
_ONBOARD_RE = re.compile(r"(刚入职|已入职|入职了|入职第|入职[^，。；\n]{0,8}(?:做|当|任|岗位|销售|开发|运营)|到岗|报到)")
_ONBOARD_EARLY = re.compile(r"(即将|准备|打算|计划|面试|希望|想|要|如果|可能|还没|尚未|未入职|求职)")
_ONBOARD_STRONG = re.compile(r"(刚入职|已入职|入职了|入职第|到岗|报到)")
_LEAVE_RE = re.compile(r"(被辞退|遭辞退|辞退|被解除|解除劳动|离职|辞职|被开(?:除)?|主动离职)")
_LEAVE_BLOCK = ("仲裁", "申请", "要求", "赔偿", "准备", "打算", "如果", "可能", "威胁", "公司方", "辞退通知", "被迫")
_MOVE_RE = re.compile(r"(搬入|搬到|入住|搬家|搬进)")
_MOVE_BLOCK = ("打算", "准备", "计划", "想", "要", "如果", "可能", "看房", "找房")
_COMPANY_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]{2,16}(?:科技|公司|集团|软件|银行|医院|大学|工作室)")
_GENERIC_COMPANY = {"公司", "新公司", "公司方", "该公司", "原公司", "现公司", "上一家", "公司是", "公司为", "我们公司"}
_PLACE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]{1,12}(?:公寓|寓|小区|花园|苑|大厦|宿舍|村|广场)")


def ensure_ops_schema(db):
    db.executescript(OPS_SCHEMA)
    db.commit()


def get_marker(db, name, default=None):
    r = db.execute("select value from v21_ops_state where name=?", (name,)).fetchone()
    return r[0] if r else default


def set_marker(db, name, value):
    db.execute(
        "insert into v21_ops_state(name,value,updated_at) values(?,?,?) "
        "on conflict(name) do update set value=excluded.value, updated_at=excluded.updated_at",
        (name, str(value), time.time()),
    )


def _current_state(db, domain, key):
    return db.execute(
        "select * from memory_states where domain=? and key=? and valid_to is null "
        "order by effective_from desc limit 1", (domain, key)
    ).fetchone()


def _clip(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[: max(1, n - 1)] + "…" if len(s) > n else s


def _apply_state(db, domain, key, value, *, effective_from, source="auto_events",
                 source_conv_id="", source_row_id=None, quote="", note="",
                 confidence="high", stability="evolving", change_type="update",
                 reason="", event_id=None, log=True):
    now = time.time()
    cur = _current_state(db, domain, key)
    old_val = cur["value"] if cur else ""
    if cur and cur["value"] == value:
        return False
    eff = float(effective_from or now)
    if cur and eff <= float(cur["effective_from"] or 0):
        eff = float(cur["effective_from"] or 0) + 1.0
    if cur:
        db.execute("update memory_states set valid_to=?, updated_at=? where id=?", (eff, now, cur["id"]))
    db.execute(
        """insert into memory_states(domain,key,value,stability,confidence,stated_at,effective_from,
             valid_to,source,source_conv_id,source_row_id,quote,note,created_at,updated_at)
           values(?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?)""",
        (domain, key, value[:4000], stability, confidence, eff, eff, source,
         (source_conv_id or "")[:512], source_row_id, (quote or "")[:1200], (note or "")[:1200], now, now),
    )
    if log:
        db.execute(
            """insert into state_change_log(at,domain,key,old_value,new_value,change_type,reason,
                 evidence_event_id,evidence_conv_id,evidence_row_id,quote)
               values(?,?,?,?,?,?,?,?,?,?,?)""",
            (now, domain, key, (old_val or "")[:4000], value[:4000], change_type, (reason or "")[:1000],
             event_id, (source_conv_id or "")[:512], source_row_id, (quote or "")[:1200]),
        )
    return True


def _close_state(db, domain, key, valid_to, *, change_type="resignation", reason="",
                 source_conv_id="", source_row_id=None, quote="", event_id=None):
    cur = _current_state(db, domain, key)
    if not cur:
        return False
    now = time.time()
    vt = float(valid_to or now)
    if vt <= float(cur["effective_from"] or 0):
        vt = float(cur["effective_from"] or 0) + 1.0
    db.execute("update memory_states set valid_to=?, updated_at=? where id=?", (vt, now, cur["id"]))
    db.execute(
        """insert into state_change_log(at,domain,key,old_value,new_value,change_type,reason,
             evidence_event_id,evidence_conv_id,evidence_row_id,quote)
           values(?,?,?,?,?,?,?,?,?,?,?)""",
        (now, domain, key, (cur["value"] or "")[:4000], "(失效)", change_type, (reason or "")[:1000],
         event_id, (source_conv_id or "")[:512], source_row_id, (quote or "")[:1200]),
    )
    return True


def _find_company(text, ents):
    cands = []
    for e in ents:
        e = str(e or "").strip()
        if e and e not in _GENERIC_COMPANY and _COMPANY_RE.fullmatch(e):
            cands.append(e)
    if not cands:
        m = re.search(r"(?:公司|企业)(?:是|为|叫|：|:)\s*([\u4e00-\u9fffA-Za-z0-9]{2,14}(?:科技|公司|集团|软件|工作室))", text)
        if m:
            cands.append(m.group(1))
    if not cands:
        m = re.search(r"(?:入职|加入)([\u4e00-\u9fffA-Za-z0-9]{2,14}(?:科技|公司|集团|软件|工作室))", text)
        if m:
            cands.append(m.group(1))
    cands = [c for c in cands if c not in _GENERIC_COMPANY]
    return max(cands, key=len) if cands else None


def _find_place(text, ents):
    cands = []
    for e in ents:
        e = str(e or "").strip()
        if e and _PLACE_RE.fullmatch(e):
            cands.append(e)
    if not cands:
        m = _PLACE_RE.search(text)
        if m:
            cands.append(m.group(0))
    return max(cands, key=len) if cands else None


def _is_onboarding(text):
    if not _ONBOARD_RE.search(text):
        return False
    if _ONBOARD_STRONG.search(text):
        # still skip explicit future/attempt statements unless a clear past marker exists
        return True
    if _ONBOARD_EARLY.search(text):
        return False
    return True


def _is_leaving(text):
    if not _LEAVE_RE.search(text):
        return False
    return not any(b in text for b in _LEAVE_BLOCK)


def process_events(db, scan_all=False):
    ensure_ops_schema(db)
    max_id = db.execute("select coalesce(max(id),0) from event_index").fetchone()[0]
    marker_name = "last_state_event_id"
    marker = get_marker(db, marker_name)
    if marker is None:
        marker = 0 if scan_all else max_id
    events = db.execute(
        """select id,conversation_id,event,entities,quote,row_ids,kind,stated_at,event_ts,source,confidence
           from event_index where id>? and source='user' and kind in ('fact','result','decision') order by id""",
        (int(marker or 0),),
    ).fetchall()
    changes = []
    for ev in events:
        text = f"{ev['event'] or ''} {ev['quote'] or ''}"
        eff = ev["stated_at"] or ev["event_ts"] or time.time()
        try:
            rows = json.loads(ev["row_ids"] or "[]")
        except Exception:
            rows = []
        row_id = rows[0] if rows else None
        try:
            ents = [str(x) for x in json.loads(ev["entities"] or "[]")]
        except Exception:
            ents = []
        basis = dict(source_conv_id=ev["conversation_id"], source_row_id=row_id,
                     quote=ev["quote"] or "", confidence=(ev["confidence"] or "medium"), event_id=ev["id"])
        short = _clip(ev["event"] or text, 70)
        date_s = fmt_ts(eff)[:10]

        # ---- onboarding ----
        if _is_onboarding(text):
            company = _find_company(text, ents)
            if company:
                cur_c = _current_state(db, "career", "company")
                if not cur_c or company not in (cur_c["value"] or ""):
                    val_c = f"{company}（{date_s} 入职；{short}）"
                    reason = f"新入职：{company}（{date_s}）"
                    if _apply_state(db, "career", "company", val_c, effective_from=eff, **basis,
                                    change_type="onboarding", reason=reason,
                                    note="由入职类用户事件自动更新，见 quote/row_id"):
                        changes.append({"type": "onboarding", "company": company, "event_id": ev["id"], "reason": reason})
                    cur_r = _current_state(db, "career", "role")
                    role_val = f"已入职{company}（{date_s}）；{short}"
                    if not cur_r or company not in (cur_r["value"] or ""):
                        _apply_state(db, "career", "role", role_val, effective_from=eff, **basis,
                                     change_type="onboarding", reason=f"岗位变更：入职{company}（{date_s}）",
                                     note="由入职类用户事件自动更新")
            continue

        # ---- resignation / termination ----
        if _is_leaving(text):
            cur_c = _current_state(db, "career", "company")
            if cur_c:
                m = re.search(r"^([^（(]+)", cur_c["value"] or "")
                company_name = (m.group(1).strip() if m else "") or "当前公司"
                mentions = ("我" in text or "用户" in text or company_name in text
                            or any(company_name in e for e in ents))
                if mentions:
                    reason = f"离职/辞退：离开{company_name}（{date_s}）"
                    _close_state(db, "career", "company", eff, change_type="resignation", reason=reason,
                                 source_conv_id=ev["conversation_id"], source_row_id=row_id,
                                 quote=ev["quote"] or "", event_id=ev["id"])
                    _apply_state(db, "career", "role", f"已离职（原{company_name}；{date_s}；{short}）",
                                 effective_from=eff, **basis, change_type="resignation", reason=reason,
                                 note="由离职/辞退类用户事件自动更新")
                    changes.append({"type": "resignation", "company": company_name, "event_id": ev["id"], "reason": reason})
            continue

        # ---- move / residence ----
        if _MOVE_RE.search(text) and not any(b in text for b in _MOVE_BLOCK):
            place = _find_place(text, ents)
            if place:
                cur_h = _current_state(db, "life", "residence")
                if not cur_h or place not in (cur_h["value"] or ""):
                    val_h = f"{place}（{date_s} 入住；{short}）"
                    reason = f"搬家/入住：{place}（{date_s}）"
                    _apply_state(db, "life", "residence", val_h, effective_from=eff, **basis,
                                 change_type="move", reason=reason, note="由搬家/入住类用户事件自动更新")
                    changes.append({"type": "move", "place": place, "event_id": ev["id"], "reason": reason})
    set_marker(db, marker_name, max_id)
    db.commit()
    return changes


def _state_snapshot(db):
    rows = db.execute(
        "select id,domain,key,value,effective_from from memory_states "
        "where valid_to is null order by domain,key,effective_from"
    ).fetchall()
    return [{"domain": r["domain"], "key": r["key"], "value": r["value"],
             "effective_from": r["effective_from"], "id": r["id"]} for r in rows]


def _render_status(snapshot):
    lines = ["[当前状态画像（自动汇总自 memory_states；历史版本可查）]"]
    for s in snapshot:
        lines.append(f"- {s['domain']}/{s['key']}（自 {fmt_ts(s['effective_from'])}）：{s['value']}")
    return "\n".join(lines)


def sync_current_status_l0(db, extra_reason=""):
    ensure_ops_schema(db)
    ensure_l0_history(db)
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
                label = {"onboarding": "新入职", "resignation": "离职/辞退", "move": "搬家"}.get(r["change_type"], "状态变化")
                reasons.append(f"{label}：{r['reason']}")
        except sqlite3.Error:
            pass
        if not reasons:
            try:
                old = [(x["domain"], x["key"], x["value"]) for x in json.loads(hist["evidence"] or "[]")]
            except Exception:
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
    db.commit()
    return {"changed": res["changed"], "version": res["version"], "reason": reason}


def maintain(db, scan_all=False, extra_reason=""):
    ensure_ops_schema(db)
    changes = process_events(db, scan_all=scan_all)
    extra = "；".join(dict.fromkeys(c["reason"] for c in changes))[:1500]
    l0 = sync_current_status_l0(db, extra_reason=extra)
    return {"state_changes": changes, "l0_current_status": l0}


def main():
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
