# generated submodule
import argparse
import concurrent.futures
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors
from memory_hub.core.hub_core import LOCAL_TZ, fmt_ts
from memory_hub.llm.hub_llm import call_llm, load_llm_env, run_opencode

"""Event extraction, grounding, validation and storage."""

EVENT_SYSTEM = (
    "你是个人记忆的事件抽取器。从一段用户与AI的对话中抽取「用户本人的事件」，输出严格合法的 JSON 数组，不要任何多余文字。"
    "每个事件对象字段：event(<=60字，发生了什么)、entities(数组，最多6个：公司/人/项目/金额等；必须根据上下文把「那个公司」「新能源那个面试」这类指代解析成具体实体)、"
    "kind(必填，取值之一：fact=已发生的客观事实；result=事情的结果/结局；plan=用户打算做但尚未发生；decision=用户已经做出的选择；hypothesis=猜测/设想/如果；relay_ai=用户转发或复述的AI/他人观点；ai_analysis=AI自己的分析或建议)、"
    "time(事件实际发生时间，YYYY-MM-DD HH:MM，只能直接取自对话中出现的日期；可以用消息行标注的日期补全年份；"
    "如果对话没有说明事件发生日期，必须留空字符串，绝不能用发消息的日期或对话日期代替，也不能把计划时间当成已发生时间)、"
    "status(事件当前状态，如 等待反馈/未通过/已通过/进行中/已完成/已取消；历史状态变化以最新状态为准)、"
    "quote(用户原话，必须逐字摘自标注为 user 的消息原文，不得改写、拼接或编造；没有用户原话则空字符串)、"
    "seq_range([起始seq,结束seq]，事件依据的消息序号范围，必须包含 quote 所在的 user 消息)、confidence(high/medium/low)。"
    "只把用户本人第一人称的陈述、结果、决定、计划、假设当成用户事件；AI 的分析、建议、预测、总结不是用户事实（kind=ai_analysis），"
    "用户消息里复述/转发/粘贴的 AI 或他人内容不是用户自己的事实（kind=relay_ai），尤其不能把 AI 给的建议写成用户决定。"
    "必须区分：已经发生的事实/结果、只是打算的计划、已经做出的决定、尚未验证的假设、AI 的分析、用户转发的 AI 内容。"
    "优先级：用户陈述的事实、结果和状态变化（面试结果、offer、入职、辞退、仲裁、金钱、关系、决定）；AI 的分析、建议、计划每段最多保留 1 条，除非用户明确采纳为结论。"
)

def _msg_date(ts):
    if ts is None:
        return "?"
    return _dt.datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d")

def conversation_text(db, cid, max_chars=None):
    """Full conversation transcript for event extraction.

    User messages are kept (up to 1500 chars each) across the WHOLE conversation.
    For long conversations (>60k chars) assistant/tool messages are compacted to
    200-char context snippets so pronoun/entity resolution still has surrounding
    context without wasting extraction calls on agent logs. Chunks with no user
    message are skipped by extract() because user events require a user quote.
    """
    try:
        rows = db.execute(
            "select seq, role, body, created_at, coalesce(is_noise,0) from messages where conversation_id=? order by seq",
            (cid,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = [(a, b, c, d, 0) for a, b, c, d in db.execute(
            "select seq, role, body, created_at from messages where conversation_id=? order by seq", (cid,)).fetchall()]
    norm = []
    total = 0
    for seq, role, body, created_at, noisy in rows:
        if noisy:
            continue  # machine wrappers/tool logs never enter event extraction prompts
        t = re.sub(r"\s+", " ", body or "").strip()
        if not t:
            continue
        norm.append((seq, role, t, created_at))
        total += len(t)
    long_conv = total > 60000
    lines, used = [], 0
    for seq, role, t, created_at in norm:
        cap = 1500 if (role == "user" or not long_conv) else 200
        line = f"[#{seq} {role} | {_msg_date(created_at)}] {t[:cap]}"
        if max_chars is not None and used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)

def seq_to_row(db, cid):
    return {seq: rid for rid, seq in db.execute(
        "select id, seq from messages where conversation_id=?", (cid,))}

def _parse_events(raw):
    raw = (raw or "").strip()
    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw).strip()
    m = re.search(r"\[[\s\S]*\]", raw)
    if m:
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            pass
    i = raw.find("[")
    if i >= 0:
        body = raw[i:]
        j = body.rfind("}")
        if j > 0:
            try:
                data = json.loads(body[:j + 1] + "]")
                return data if isinstance(data, list) else []
            except json.JSONDecodeError:
                pass
    return []

def _chunks(text, size=18000):
    buf, used = [], 0
    for raw_ln in text.split("\n"):
        # Split an oversized single line so every chunk stays below CLI/context limits.
        parts = [raw_ln[i:i + size] for i in range(0, len(raw_ln), size)] or [""]
        for ln in parts:
            if used + len(ln) > size and buf:
                yield "\n".join(buf)
                buf, used = [], 0
            buf.append(ln)
            used += len(ln) + 1
    if buf:
        yield "\n".join(buf)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

def call_opencode(model, prompt, timeout=600, attempts=2, fallbacks=None):
    """Run `opencode run` as an extraction backend, retrying transient failures."""
    return run_opencode(model, prompt, timeout=timeout, attempts=attempts, fallbacks=fallbacks)

def extract(db, cid, title, llm):
    """Return (events, failed_chunks, errors). failed_chunks>0 with no events means retry later."""
    text = conversation_text(db, cid)
    if len(text) < 30:
        return [], 0, []
    events, seen, failed, errors = [], set(), 0, []
    for chunk in _chunks(text):
        if not re.search(r"^\[#\d+ user \|", chunk, re.M):
            continue  # no user message -> cannot ground a user event
        prompt = f"标题: {title}\n对话片段(每行 [#seq role] 内容):\n{chunk}"
        try:
            if llm.get("backend") == "opencode":
                raw = call_opencode(llm["model"], EVENT_SYSTEM + "\n\n" + prompt,
                                    fallbacks=llm.get("fallback_models"))
            else:
                raw = call_llm(llm, EVENT_SYSTEM, prompt, max_tokens=3000, timeout=120)
        except Exception as exc:
            failed += 1
            if len(errors) < 3:
                errors.append(str(exc)[-300:])
            continue
        data = _parse_events(raw)
        for ev in data:
            if not isinstance(ev, dict) or not ev.get("event"):
                continue
            key = (str(ev.get("event"))[:60], str(ev.get("quote"))[:60])
            if key in seen:
                continue
            seen.add(key)
            events.append(ev)
    return events[:300], failed, errors

def _event_source(db, ids):
    """Derive source from the roles of the evidence messages, never from the model."""
    if not ids:
        return ""
    roles = {r[0] for r in db.execute(
        "select distinct role from messages where id in (%s)" % ",".join("?" * len(ids)), ids)}
    if roles == {"user"}:
        return "user"
    if roles == {"assistant"}:
        return "ai"
    return "mixed"

def _norm_text(s):
    """Whitespace/quote-insensitive form used for verbatim evidence checks."""
    return re.sub(r"\s+", "", s or "").strip('"\'“”‘’「」『』').lower()

def _normalize_kind(raw):
    k = str(raw or "").strip().lower()
    alias = {
        "fact": "fact", "事实": "fact", "user_fact": "fact",
        "result": "result", "结果": "result", "user_result": "result",
        "plan": "plan", "计划": "plan", "user_plan": "plan", "intent": "plan", "intention": "plan", "意向": "plan",
        "decision": "decision", "决定": "decision", "user_decision": "decision",
        "hypothesis": "hypothesis", "假设": "hypothesis", "user_hypothesis": "hypothesis", "设想": "hypothesis",
        "relay_ai": "relay_ai", "user_relay_ai": "relay_ai", "user_relay": "relay_ai",
        "转发ai": "relay_ai", "转发": "relay_ai", "转述": "relay_ai",
        "ai_analysis": "ai_analysis", "ai": "ai_analysis", "ai分析": "ai_analysis", "分析": "ai_analysis",
    }
    return alias.get(k, "fact")

def _resolve_quote_evidence(db, cid, ids, quote):
    """Return message ids whose text verbatim contains quote (prefer cited user messages).

    A user-sourced event is only kept when its quote can be traced to a real user message;
    otherwise the event would be an unverifiable attribution and is dropped.
    """
    qn = _norm_text(quote)
    if len(qn) < 2:
        return None
    cited = []
    if ids:
        cited = db.execute(
            "select id,role,body from messages where id in (%s)" % ",".join("?" * len(ids)), ids
        ).fetchall()
    hits = [r for r in cited if qn in _norm_text(r[2])]
    if hits:
        users = [r[0] for r in hits if r[1] == "user"]
        return users or [r[0] for r in hits]
    for only_user in (True, False):
        q = "select id,role,body from messages where conversation_id=?" + (" and role='user'" if only_user else "")
        for r in db.execute(q, (cid,)):
            if qn in _norm_text(r[2]):
                return [r[0]]
    return None

def _ground_event_time(raw_time, bodies, stated_at):
    """Verify event_time occurs in the conversation text; never trust the model blindly.

    Returns (stored_time, event_ts, was_dropped). A missing time stays missing (NULL),
    producing a "date unknown" row instead of fabricating one. Month-day expressions are
    accepted when the year can be inferred from the message date (not from "today").
    """
    raw = str(raw_time or "").strip()[:40]
    if not raw:
        return "", None, False
    m = re.match(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", raw)
    if not m:
        return "", None, True
    try:
        y, mo, d = (int(x) for x in m.groups())
        _dt.date(y, mo, d)
    except ValueError:
        return "", None, True
    hm = re.search(r"[ T](\d{1,2}):(\d{2})", raw)
    hour = minute = 0
    if hm:
        hour, minute = int(hm.group(1)), int(hm.group(2))
        if hour > 23 or minute > 59:
            hour = minute = 0
    norm_all = re.sub(r"\s+", "", "\n".join(b or "" for b in bodies))
    fulls = [
        f"{y}-{mo:02d}-{d:02d}", f"{y}-{mo}-{d}",
        f"{y}/{mo:02d}/{d:02d}", f"{y}/{mo}/{d}",
        f"{y}年{mo}月{d}日", f"{y}年{mo:02d}月{d:02d}日",
        f"{y}年{mo}月{d}号", f"{y}年{mo:02d}月{d:02d}号",
    ]
    grounded = any(f in norm_all for f in fulls)
    if not grounded:
        mds = [
            f"{mo}月{d}日", f"{mo:02d}月{d:02d}日", f"{mo}月{d}号", f"{mo:02d}月{d:02d}号",
            f"{mo}月{d}", f"{mo:02d}月{d:02d}",
        ]
        if any(md in norm_all for md in mds) and stated_at:
            stated_date = _dt.datetime.fromtimestamp(stated_at, LOCAL_TZ).date()
            inferred_year = stated_date.year
            try:
                cand = _dt.date(inferred_year, mo, d)
                if (cand - stated_date).days > 2:
                    inferred_year -= 1
            except ValueError:
                pass
            grounded = (y == inferred_year)
    if not grounded:
        return "", None, True
    if hm:
        stored = f"{y:04d}-{mo:02d}-{d:02d} {hour:02d}:{minute:02d}"
    else:
        stored = f"{y:04d}-{mo:02d}-{d:02d}"
    ts = _dt.datetime(y, mo, d, hour, minute, tzinfo=LOCAL_TZ).timestamp()
    return stored, ts, False

def store(db, cid, events, model, include_ai=False):
    rows = seq_to_row(db, cid)
    bodies = [r[0] for r in db.execute("select body from messages where conversation_id=?", (cid,))]
    n = dropped = 0
    for ev in events[:80]:
        if not isinstance(ev, dict) or not ev.get("event"):
            continue
        sr = ev.get("seq_range") or []
        ids = []
        if isinstance(sr, list) and len(sr) == 2:
            try:
                for seq in range(int(sr[0]), int(sr[1]) + 1):
                    if seq in rows:
                        ids.append(rows[seq])
            except (TypeError, ValueError):
                ids = []
        quote = str(ev.get("quote") or "").strip()[:800]
        # Trace the quote back to real messages; never trust the model's claim about the speaker.
        matched = _resolve_quote_evidence(db, cid, ids, quote)
        if not matched:
            dropped += 1
            continue
        ids = matched
        src = _event_source(db, ids)
        if not src:
            dropped += 1
            continue
        if src != "user" and not include_ai:
            dropped += 1
            continue
        if src == "user" and not include_ai:
            # default main index is user evidence only: quote must be in a user message
            roles = {r[0] for r in db.execute(
                "select distinct role from messages where id in (%s)" % ",".join("?" * len(ids)), ids)}
            if roles != {"user"}:
                dropped += 1
                continue
        stated_rows = db.execute(
            "select created_at from messages where id in (%s) and created_at is not null" % ",".join("?" * len(ids)), ids
        ).fetchall()
        stated_at = max((r[0] for r in stated_rows), default=None)
        raw_time = str(ev.get("time") or "")[:40]
        event_time, event_ts, time_dropped = _ground_event_time(raw_time, bodies, stated_at)
        confidence = str(ev.get("confidence") or "")[:10]
        if time_dropped:
            confidence = "low"  # marker: model-provided event_time failed the grounding check
        kind = _normalize_kind(ev.get("kind"))
        db.execute(
            "insert into event_index(conversation_id,event_time,event,entities,status,source,quote,row_ids,confidence,model,created_at,kind,stated_at,event_ts)"
            " values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                event_time,
                str(ev["event"])[:200],
                json.dumps(ev.get("entities") or [], ensure_ascii=False)[:500],
                str(ev.get("status") or "")[:80],
                src,
                quote,
                json.dumps(ids),
                confidence,
                model,
                time.time(),
                kind,
                stated_at,
                event_ts,
            ),
        )
        n += 1
    return n, dropped

def ensure_attempts(db):
    db.execute(
        "create table if not exists event_attempts(cid text primary key, at real, events integer, model text)"
    )
    db.execute(
        "create table if not exists event_conv_state(cid text primary key, content_hash text not null default '', "
        "events integer not null default 0, model text default '', at real)"
    )

def ensure_event_conv_state(db, backfill=False):
    """Track the conversation content hash each event set was extracted from."""
    ensure_event_schema(db)
    if backfill:
        rows = db.execute(
            "select c.id, c.content_hash, (select count(*) from event_index e where e.conversation_id=c.id) ev "
            "from conversations c where c.msg_count>0 and c.id not in (select cid from event_conv_state)"
        ).fetchall()
        now = time.time()
        for r in rows:
            db.execute(
                "insert or ignore into event_conv_state(cid,content_hash,events,model,at) values(?,?,?,?,?)",
                (r[0], r[1] or "", r[2], "backfill", now),
            )
        if rows:
            db.commit()
    return db.execute("select count(*) from event_conv_state").fetchone()[0]

def ensure_event_schema(db):
    cols = {r[1] for r in db.execute("pragma table_info(event_index)")}
    for name, ddl in (("kind", "TEXT DEFAULT ''"), ("stated_at", "REAL"), ("event_ts", "REAL")):
        if name not in cols:
            db.execute(f"alter table event_index add column {name} {ddl}")
    try:
        db.execute("create index if not exists idx_event_ts on event_index(event_ts)")
        db.execute("create index if not exists idx_event_conv on event_index(conversation_id)")
    except sqlite3.OperationalError:
        pass
    ensure_attempts(db)

def build(db, targets, llm, force=False, include_ai=False):
    stats = {"conversations": 0, "events": 0, "dropped": 0, "skipped": 0, "failed": []}
    ensure_event_schema(db)
    for cid, title in targets:
        have = db.execute("select count(*) from event_index where conversation_id=?", (cid,)).fetchone()[0]
        if have and not force:
            stats["skipped"] += 1
            continue
        try:
            from memory_hub.llm.hub_llm import session_for
            ev_llm = {**llm, "session_id": session_for(cid)}
            events, failed_chunks, errors = extract(db, cid, title, ev_llm)
        except Exception as exc:  # keep going; raw search must never depend on this
            stats["failed"].append({"id": cid, "error": str(exc)[:120]})
            continue
        if failed_chunks and not events:
            # every LLM chunk failed: do not mark attempted so it can be retried
            detail = ("; ".join(errors))[:300] if errors else ""
            stats["failed"].append({"id": cid, "error": f"{failed_chunks} chunks failed" + (f": {detail}" if detail else "")})
            continue
        if have:
            db.execute("delete from event_index where conversation_id=?", (cid,))
        kept, dropped = store(db, cid, events, llm.get("model", ""), include_ai=include_ai)
        db.execute(
            "insert into event_attempts(cid,at,events,model) values(?,?,?,?)"
            " on conflict(cid) do update set at=excluded.at, events=excluded.events, model=excluded.model",
            (cid, time.time(), kept, llm.get("model", "")),
        )
        conv_row = db.execute("select content_hash from conversations where id=?", (cid,)).fetchone()
        if conv_row is not None:
            db.execute(
                "insert into event_conv_state(cid,content_hash,events,model,at) values(?,?,?,?,?) "
                "on conflict(cid) do update set content_hash=excluded.content_hash, events=excluded.events, "
                "model=excluded.model, at=excluded.at",
                (cid, conv_row[0] or "", kept, llm.get("model", ""), time.time()),
            )
        stats["events"] += kept
        stats["dropped"] += dropped
        stats["conversations"] += 1
        db.commit()
        print(f"[event] {cid} -> {len(events)} events", file=sys.stderr, flush=True)
    return stats
