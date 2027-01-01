#!/usr/bin/env python3
"""Zero-effort growth layer: harvest implicit signals, propose improvements.

Principle: the system learns from its own traces and the user's ordinary
conversation, not from manual labeling. It NEVER auto-edits facts or profiles;
it emits signals, an eval set and a short digest. High-value contradictions
are routed to the existing pending_confirmations queue for rare human review.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors

SCHEMA = """
CREATE TABLE IF NOT EXISTS growth_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    severity REAL NOT NULL DEFAULT 0.5,
    fingerprint TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    UNIQUE(kind, fingerprint)
);
CREATE INDEX IF NOT EXISTS idx_growth_status ON growth_signals(status, created_at DESC);
"""

_CORRECTION = re.compile(
    r"不是[，,。]?|不对[，,。]?|说错了|记错了|搞错了|其实是|实际上|并不是|"
    r"没有这回事|别记成|我修正一下|更正一下|wasn't|not really|actually",
    re.I,
)
_NEG = re.compile(r"不是|没有|没|并不|并未|别|not|no\b", re.I)
_TOK = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_-]{2,}")


def ensure_schema(db, commit: bool = False) -> None:
    db.executescript(SCHEMA)
    if commit:
        db.commit()


def _fingerprint(kind: str, detail: dict) -> str:
    payload = json.dumps({"kind": kind, "detail": detail}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def emit(db, kind: str, detail: dict, severity: float = 0.5) -> bool:
    ensure_schema(db)
    fp = _fingerprint(kind, detail)
    cur = db.execute(
        "insert or ignore into growth_signals(kind,severity,fingerprint,detail,created_at) "
        "values(?,?,?,?,?)",
        (kind, float(severity), fp, json.dumps(detail, ensure_ascii=False), time.time()),
    )
    if cur.rowcount:
        db.commit()
        return True
    return False


def harvest_mcp_log(db, log_path: Path | None = None, *, window_minutes: int | None = None,
                    burst_seconds: int = 120, burst_min: int = 3,
                    zero_hit_rate: float = 0.30, slow_p95_ms: float = 300.0) -> dict:
    """Derive weak labels from tool telemetry (no query text is logged)."""
    p = Path(log_path or (hub_config.PROFILES_DIR / "mcp_calls.jsonl"))
    window = (window_minutes if window_minutes is not None else hub_config.GROWTH_WINDOW_MINUTES) * 60
    if not p.is_file():
        return {"read": 0, "emitted": 0}
    cutoff = time.time() - window
    rows = []
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines()[-5000:]:
        try:
            r = json.loads(line)
        except Exception:
            continue
        try:
            ts = time.mktime(time.strptime(r["t"], "%Y-%m-%d %H:%M:%S"))
        except Exception:
            ts = time.time()
        if ts >= cutoff and isinstance(r.get("tool"), str):
            rows.append((ts, r))
    if not rows:
        return {"read": 0, "emitted": 0}
    rows.sort(key=lambda x: x[0])

    emitted = 0
    by_tool = {}
    for ts, r in rows:
        t = r["tool"]
        d = by_tool.setdefault(t, {"calls": 0, "zeros": 0, "errors": 0, "ms": []})
        d["calls"] += 1
        d["zeros"] += int(r.get("zero") is True)
        d["errors"] += int(r.get("ok") is False)
        if isinstance(r.get("ms"), (int, float)):
            d["ms"].append(float(r["ms"]))

    for tool, d in by_tool.items():
        zr = d["zeros"] / max(1, d["calls"])
        if d["calls"] >= 5 and zr >= zero_hit_rate:
            emitted += emit(db, "zero_hit_high", {"tool": tool, "zero_hit_rate": round(zr, 2),
                                                   "calls": d["calls"]}, min(0.95, zr))
        ms = sorted(d["ms"])
        if len(ms) >= 5:
            p95 = ms[min(len(ms) - 1, int(len(ms) * 0.95))]
            if p95 >= slow_p95_ms:
                emitted += emit(db, "slow_tool", {"tool": tool, "p95_ms": round(p95, 1)}, 0.5)

    recall_tools = {"memory_recall", "memory_events", "memory_search_exact"}
    bursts = []
    cur, start = [], None
    for ts, r in rows:
        if r["tool"] not in recall_tools:
            continue
        if start is None or ts - start > burst_seconds:
            if len(cur) >= burst_min:
                bursts.append(cur)
            cur, start = [ts], ts
        else:
            cur.append(ts)
    if len(cur) >= burst_min:
        bursts.append(cur)
    for b in bursts[-10:]:
        bucket = int(b[0] // 3600)
        emitted += emit(db, "repeated_recall",
                        {"hour_bucket": bucket, "calls": len(b), "window_s": burst_seconds},
                        min(0.9, 0.4 + 0.1 * (len(b) - burst_min)))
    db.commit()
    return {"read": len(rows), "emitted": emitted}


def _contradicts_state(db, text: str) -> dict | None:
    """Cheap check whether a correction statement conflicts with a current state/focus."""
    low = (text or "").lower()
    raw = [t.lower() for t in _TOK.findall(low) if len(t) >= 2]
    toks = set(raw)
    for w in raw:
        if len(w) > 2:
            toks.update(w[i:i + 2] for i in range(len(w) - 1))
    if not toks:
        return None
    try:
        states = db.execute(
            "select key, value, source_row_id, quote from memory_states "
            "where valid_to is null order by id desc limit 30"
        ).fetchall()
        for s in states:
            val = (s["value"] or "").lower()
            hit = sum(1 for t in toks if t in val)
            if hit >= 2 and (_NEG.search(low) or _NEG.search(val)):
                return {"table": "memory_states", "key": s["key"], "value": s["value"][:200],
                        "source_row_id": s["source_row_id"]}
        focus = db.execute("select topic from recent_focus where status='active' order by id desc limit 30").fetchall()
        for f in focus:
            if sum(1 for t in toks if t in (f["topic"] or "").lower()) >= 2 and _NEG.search(low):
                return {"table": "recent_focus", "topic": f["topic"][:200]}
    except Exception as e:
        hub_errors.warn("growth.contradicts_state", e)
    return None


def harvest_conversations(db, *, limit: int = 500) -> dict:
    """Detect natural user corrections without asking the user to label anything."""
    emitted = 0
    queued = 0
    mcols = {r[1] for r in db.execute("pragma table_info(messages)")}
    prov = "coalesce(m.provenance,'')" if "provenance" in mcols else "''"
    rows = db.execute(
        "select m.id as id, m.conversation_id as conversation_id, m.body as body "
        "from messages m join conversations c on c.id=m.conversation_id "
        "where m.role='user' and m.is_noise=0 "
        f"and (c.source<>'claude-code' or {prov}='human_explicit') "
        "order by m.id desc limit ?", (limit,)
    ).fetchall()
    from memory_hub.core import fast_read
    try:
        from memory_hub.managers import hub_review

        if not fast_read.is_readonly(db):
            hub_review.ensure_schema(db)
    except Exception as e:
        hub_errors.warn("growth.review_schema", e)
        hub_review = None
    for r in rows:
        body = (r["body"] or "").strip()
        if not body or len(body) > 600 or not _CORRECTION.search(body):
            continue
        detail = {"row_id": r["id"], "conversation_id": r["conversation_id"],
                  "quote": body[:220]}
        emitted += emit(db, "natural_correction", detail, 0.7)
        conflict = _contradicts_state(db, body)
        if conflict and hub_review:
            prop = f"纠正：{body[:200]}"
            rid = hub_review.enqueue(db, "profile_review", prop, evidence={**detail, "conflict": conflict},
                                     source_role="growth", confidence=0.6)
            queued += bool(rid)
    db.commit()
    return {"scanned": len(rows), "emitted": emitted, "queued_reviews": queued}


def expire_old_reviews(db, days: int | None = None, *, notify: bool = False) -> int:
    """Dismiss stale pending items so the user is never nagged about old trivia."""
    ttl = (days if days is not None else hub_config.REVIEW_TTL_DAYS) * 86400
    cutoff = time.time() - ttl
    n = db.execute(
        "update pending_confirmations set status='expired', answered_at=? "
        "where status='pending' and created_at<?", (time.time(), cutoff)
    ).rowcount
    if n:
        db.commit()
    return n


def eval_candidates(db, limit: int = 50) -> list[dict]:
    """Build a regression set from implicit+explicit weak labels (no manual labeling needed)."""
    ensure_schema(db)
    out = []
    for r in db.execute(
        "select kind,severity,detail,created_at from growth_signals "
        "where kind in ('natural_correction','repeated_recall','zero_hit_high') and status='open' "
        "order by severity desc, created_at desc limit ?", (limit,)
    ):
        out.append(dict(r))
    try:
        for r in db.execute(
            "select query,verdict,note,corrected_fact,at from retrieval_feedback "
            "where active=1 and verdict in ('bad','partial') order by at desc limit 20"
        ):
            out.append({"kind": "explicit_feedback", "detail": dict(r)})
    except Exception as e:
        hub_errors.warn("growth.collect_signals", e)
    return out


def digest(db) -> str:
    ensure_schema(db)
    sigs = eval_candidates(db, limit=30)
    try:
        from memory_hub.managers import hub_review

        pending = hub_review.pending(db, limit=10)
    except Exception:
        pending = []
    lines = ["[成长周报 · 零打扰信号]"]
    if not sigs:
        lines.append("- 本周未发现明显召回或事实偏差信号。")
    else:
        counts = {}
        for s in sigs:
            counts[s["kind"]] = counts.get(s["kind"], 0) + 1
        for k, v in sorted(counts.items()):
            lines.append(f"- {k}: {v} 条弱信号（已入回归集，无需打标）")
        corr = [s for s in sigs if s["kind"] == "natural_correction"]
        if corr:
            lines.append(f"- 其中 {len(corr)} 条来自你日常对话的自然纠正，未要求任何额外操作。")
    lines.append(f"- 待你仲裁的画像级条目：{len(pending)} 条（过期自动忽略，可整批跳过）")
    lines.append("- 已自动处理：近期关注按时间窗失效、重复触发去重、词表/路由建议见 growth_signals。")
    return "\n".join(lines)


def harvest_all(db) -> dict:
    ensure_schema(db)
    res = {
        "mcp": harvest_mcp_log(db),
        "conversations": harvest_conversations(db),
        "expired_reviews": expire_old_reviews(db),
    }
    try:
        from memory_hub.managers import hub_obs

        hub_obs.emit(db, "growth", "harvest", {"signals": res["mcp"]["emitted"] + res["conversations"]["emitted"]})
    except Exception as e:
        hub_errors.warn("growth.observe_harvest", e)
    try:
        from memory_hub import hub_config as cfg
        from pathlib import Path

        out = cfg.PROFILES_DIR / "growth_latest.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(digest(db) + "\n", encoding="utf-8")
        res["digest"] = str(out)
    except Exception as e:
        hub_errors.alert("growth.write_digest", e)
        raise
    db.commit()
    return res
