#!/usr/bin/env python3
"""Event-level index over conversations: extract, store and search traceable events."""
import argparse
import datetime as _dt
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from memory_hub.core.hub_core import LOCAL_TZ, fmt_ts
from memory_hub.llm.hub_llm import call_llm, load_llm_env, run_opencode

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


_SEM_CACHE = {}
_SEM_MIN = 0.55


def _semantic_sims(db, query):
    """Optional semantic channel: cosine(query, L2 vector) per conversation.

    Any failure (no key, no vectors, network) silently returns {} so keyword
    retrieval keeps working; this never replaces the keyword channel.
    """
    if not query:
        return {}
    if query in _SEM_CACHE:
        return _SEM_CACHE[query]
    try:
        from memory_hub.core import embed_index
        env = embed_index.get_embed_env()
        if not env.get("EMBED_KEY"):
            return {}
        vectors = embed_index.load_vectors(db)
        if not vectors:
            return {}
        qv = embed_index.query_vector(env, query, db=db)
        sims = {cid: embed_index.cosine(qv, vec) for cid, vec in vectors.items()}
    except Exception:
        return {}
    if len(_SEM_CACHE) >= 128:
        _SEM_CACHE.clear()
    _SEM_CACHE[query] = sims
    return sims


def _parse_day(value, end=False):
    s = str(value).strip()
    if not s:
        return None
    if len(s) <= 10:
        d = _dt.date.fromisoformat(s[:10])
        start = _dt.datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ)
    else:
        v = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if v.tzinfo is None:
            v = v.replace(tzinfo=LOCAL_TZ)
        start = v
    return start.timestamp() + (86400 if (end and len(s) <= 10) else 0)


def _keywords(terms):
    """Maximal query terms: drop n-grams that are substrings of longer terms."""
    uniq = sorted({t for t in terms if len(t) >= 2}, key=lambda t: (-len(t), t))
    out = []
    for t in uniq:
        if not any(t != u and t in u for u in uniq):
            out.append(t)
    return out


_COMPANY_CUES = re.compile(
    r"(?:目前|现在|当前|如今|我|我们|新|所在|入职|在职)的?公司|公司(?:的)?产品|现公司|在职公司"
)
_NOT_CURRENT_RE = re.compile(
    r"那个公司|那家公司|那个厂|(?<!目)前公司|上一家|上家|前一家|之前的公司|以前的公司|老公司|前东家"
)
_COMPANY_SUFFIXES = (
    "股份有限公司", "有限责任公司", "有限公司", "软件代理商", "软件代理", "代理商",
    "信息技术", "网络科技", "科技公司", "科技", "软件", "公司", "集团",
)
_CTX_SKIP = {"产品线", "产品", "公司", "业务", "客户", "销售", "工作", "时候"}


def _company_state_terms(db, query):
    """Resolve 'my current company/residence/project/...' slots from dated memory_states."""
    try:
        from memory_hub.core.hub_state_context import context_terms
        return context_terms(db, query)
    except Exception:
        return []


_EVENT_CACHE = {"sig": None, "path": None, "rows": None}


def _load_event_rows(db):
    """Load event rows once and cache normalized text fields (invalidated on data change)."""
    path = ""
    try:
        path = db.execute("pragma database_list").fetchone()[2] or ""
        sig = tuple(db.execute(
            "select (select count(*) from event_index), (select coalesce(max(id),0) from event_index), "
            "(select coalesce(sum(length(event)+length(coalesce(quote,''))+length(coalesce(entities,''))"
            "+length(coalesce(status,''))),0) from event_index), (select count(*) from conversations), "
            "(select coalesce(max(updated_at),0) from conversations)"
        ).fetchone())
    except sqlite3.Error:
        sig = None
    if sig is not None and _EVENT_CACHE["sig"] == sig and _EVENT_CACHE["path"] == path and _EVENT_CACHE["rows"] is not None:
        return _EVENT_CACHE["rows"]
    raw = db.execute(
        "select e.id,e.conversation_id,e.event_time,e.event,e.entities,e.status,e.source,e.quote,"
        "e.row_ids,e.confidence,e.model,e.created_at,e.kind,e.stated_at,e.event_ts,c.title,c.source as platform"
        " from event_index e join conversations c on c.id=e.conversation_id"
    ).fetchall()
    rows = []
    ws = re.compile(r"\s+")
    for r in raw:
        rec = dict(r) if not isinstance(r, dict) else r  # sqlite3.Row -> dict-like via keys
        d = {k: r[k] for k in r.keys()}
        ev_low = str(d["event"] or "").lower()
        quote_low = str(d["quote"] or "").lower()
        ent_low = str(d["entities"] or "").lower()
        status_low = str(d["status"] or "").lower()
        ev_c = ws.sub("", ev_low)
        quote_c = ws.sub("", quote_low)
        ent_c = ws.sub("", ent_low)
        status_c = ws.sub("", status_low)
        all_low = ev_low + " " + ent_low + " " + quote_low + " " + status_low
        all_c = ev_c + ent_c + quote_c + status_c
        d.update({"ev_low": ev_low, "quote_low": quote_low, "ent_low": ent_low, "status_low": status_low,
                  "ev_c": ev_c, "quote_c": quote_c, "ent_c": ent_c, "status_c": status_c,
                  "all_low": all_low, "all_c": all_c, "compact_all": ws.sub("", all_low)})
        rows.append(d)
    if sig is not None:
        _EVENT_CACHE.update({"sig": sig, "path": path, "rows": rows})
    return rows


def _lexical_probe(db, keywords, state_terms):
    """Cheap count of rows matching any keyword/context term (gates the embedding channel)."""
    kws = [k for k in list(keywords) + list(state_terms) if len(k) >= 2][:6]
    if not kws:
        return 0
    cond = " or ".join("(event like ? or quote like ? or entities like ? or status like ?)" for _ in kws)
    params = []
    for k in kws:
        pat = f"%{k}%"
        params += [pat, pat, pat, pat]
    try:
        return db.execute(f"select count(*) from (select 1 from event_index where {cond} limit 5)", params).fetchone()[0]
    except sqlite3.Error:
        return 99


def search_events(db, args):
    """Relevance-ranked event search.

    Ranking combines entity hits, maximal keyword coverage (with a strong bonus when
    all keywords co-occur), verbatim quote/event/status matches, SQLite FTS5 bm25
    position and an optional semantic channel from l2_vectors. Time (actual event
    time, fallback statement time) is only a tie-breaker. Date filters compare
    against the grounded occurrence time event_ts; rows with unknown occurrence
    time are excluded from date-filtered results and counted explicitly.
    """
    from memory_hub.core.hub_recall import _fts_or_expression, query_terms
    query = str(args.get("query") or "").strip()
    entity = str(args.get("entity") or "").strip()
    source = str(args.get("source") or "").strip()
    from_date = args.get("from_date")
    to_date = args.get("to_date")
    limit = max(1, min(int(args.get("limit", 10)), 30))
    if not (query or entity or from_date or to_date):
        raise ValueError("supply a query, entity, or date filter")
    ts_from = _parse_day(from_date, end=False) if from_date else None
    ts_to = _parse_day(to_date, end=True) if to_date else None
    date_filtered = ts_from is not None or ts_to is not None

    terms = query_terms(query) if query else []
    kw_terms = query_terms(query, synonyms=False) if query else []
    keywords = _keywords(kw_terms)
    if query and not keywords:
        keywords = [query.lower()]
    if entity:
        keywords = list(dict.fromkeys(keywords + [entity.lower()]))
    fq_compact = re.sub(r"\s+", "", query).lower()

    state_terms = _company_state_terms(db, query) if query else []
    if query:
        try:
            from memory_hub.core.hub_aliases import expand_query as _expand_aliases
            _alias_terms = _expand_aliases(db, query)
        except Exception:
            _alias_terms = []
        if _alias_terms:
            state_terms = list(dict.fromkeys(list(state_terms) + list(_alias_terms)))[:24]
    try:
        from memory_hub.core.hub_feedback import load_rules as _load_feedback_rules
        fb = _load_feedback_rules(db, query) if query else None
    except Exception:
        fb = None
    fts_rank = {}
    fts_terms = list(dict.fromkeys((terms + state_terms) if state_terms else terms))
    fts_expr = _fts_or_expression(fts_terms + ([entity] if entity else []))
    if fts_expr:
        try:
            for rank, (rid,) in enumerate(db.execute(
                "select rowid from event_fts where event_fts match ? "
                "order by bm25(event_fts, 4.0, 3.0, 1.0, 2.0) limit 500",
                (fts_expr,),
            )):
                fts_rank[rid] = rank
        except sqlite3.Error:
            fts_rank = {}
    # Semantic channel is optional: only spend an embedding call when the lexical
    # probe finds fewer than 3 matching rows (or there is no lexical keyword).
    if query and not entity:
        _probe = _lexical_probe(db, keywords, state_terms)
        sem_sims = _semantic_sims(db, query) if _probe < 3 else {}
    else:
        sem_sims = {}

    rows = _load_event_rows(db)

    _GENERIC = {"用户", "自己", "时候", "什么", "怎么", "现在", "今天", "进行", "开始", "没有",
                "一个", "这个", "那个", "我们", "他们", "可以", "需要", "是否", "关于", "问题"}
    scored = []
    unknown_excluded = 0
    for r in rows:
        if source and r["source"] != source:
            continue
        ev_txt = str(r["event"] or "")
        quote_txt = str(r["quote"] or "")
        ent_txt = str(r["entities"] or "")
        status_txt = str(r["status"] or "")
        ev_low, quote_low, ent_low, status_low = r["ev_low"], r["quote_low"], r["ent_low"], r["status_low"]
        ev_c, quote_c, ent_c, status_c = r["ev_c"], r["quote_c"], r["ent_c"], r["status_c"]
        all_low, all_c = r["all_low"], r["all_c"]
        score = 0.0
        kw_hits = 0
        for kw in keywords:
            kw_c = kw.replace(" ", "")
            in_ev = kw in ev_low or kw_c in ev_c
            in_q = kw in quote_low or kw_c in quote_c
            in_e = kw in ent_low or kw_c in ent_c
            in_st = kw in status_low or kw_c in status_c
            if in_ev or in_q or in_e or in_st:
                kw_hits += 1
            elif len(kw) >= 4:
                # fuzzy paraphrase support for natural-language questions: a long query
                # phrase may be partially worded in the stored event (e.g. 观点变化快 -> 观点).
                subs = [t for t in terms if len(t) >= 2 and t != kw and t not in _GENERIC
                        and t in kw and t in all_c]
                if subs:
                    best = max(subs, key=len)
                    kw_hits += 1
                    score += 4 + len(best)
                    in_ev = in_ev or (best in ev_low) or (best in ev_c)
            else:
                # Partial CJK term overlap: a 2+ char Chinese query word that is not
                # verbatim present may still share a content character with the event
                # (e.g. 招聘 vs 招实施). Small bonus only; never counts as a full hit
                # and never triggers the multi-keyword co-occurrence bonus.
                cjk = {c for c in kw if "\u4e00" <= c <= "\u9fff"}
                if len(cjk) >= 2:
                    seen = sum(1 for c in cjk if c in all_low)
                    if seen:
                        score += 2.0 * seen
            if in_e:
                score += 16 + 3 * min(len(kw), 6)
                if kw == entity.lower():
                    score += 12
            if in_ev:
                score += 7 + 2 * min(len(kw), 6)
            if in_q:
                score += 5 + 2 * min(len(kw), 6)
            if in_st:
                score += 1 + len(kw)
        if keywords:
            if kw_hits == len(keywords):
                score += 30 + 4 * len(keywords)
            elif kw_hits >= 2:
                score += 6 * kw_hits
        if state_terms:
            ctx_hit = 0
            for skw in state_terms:
                skl = skw.lower()
                skc = skl.replace(" ", "")
                if len(skl) <= 2 and skl.isascii():
                    continue
                if skc and skc in all_c:
                    ctx_hit += len(skc)
            if ctx_hit:
                # query explicitly refers to the current company -> employer/product
                # matches are stronger evidence than generic 公司/产品 words.
                score += 20.0 + 3.0 * min(ctx_hit, 20)
            elif score > 0:
                # no match at all to the resolved current employer/product context
                score *= 0.6
        compact_all = r["compact_all"]
        if fq_compact and len(fq_compact) >= 2 and fq_compact in compact_all:
            score += 25
        if entity:
            if entity.lower() not in ent_low:
                continue
            score += 15 + 2 * len(entity)
        rank = fts_rank.get(r["id"])
        if rank is not None:
            score += max(0.0, 8.0 - 0.15 * rank)
        cos = sem_sims.get(r["conversation_id"], 0.0) if sem_sims else 0.0
        if cos >= _SEM_MIN:
            score += 6.0 + 4.0 * (cos - _SEM_MIN)
        elif keywords and kw_hits == 0:
            score = 0.0
        # Delegated subagent sessions (e.g. workbuddy:agent-*) are derivative task logs;
        # keep them searchable but prefer primary user conversations on similar evidence.
        if ":agent-" in (r["conversation_id"] or ""):
            score *= 0.75
        if fb and fb.get("matched"):
            cid_fb = r["conversation_id"]
            g_ev = fb["good_events"].get(r["id"], 0.0)
            b_ev = fb["bad_events"].get(r["id"], 0.0)
            g_cv = fb["good_convs"].get(cid_fb, 0.0)
            b_cv = fb["bad_convs"].get(cid_fb, 0.0)
            # explicit bad feedback suppresses the item for the same query;
            # partial-match rules only demote so unrelated queries stay usable.
            if b_ev >= 0.95 and g_ev <= 0:
                continue
            if b_cv >= 0.95 and g_ev <= 0 and g_cv <= 0:
                continue
            if g_ev:
                score += 80.0 * g_ev
            if g_cv:
                score += 35.0 * g_cv
            if b_ev:
                score -= 120.0 * b_ev
            if b_cv:
                score -= 80.0 * b_cv
        if not keywords and not entity and date_filtered:
            score = 1.0
        if score <= 0:
            continue
        if date_filtered:
            ets = r["event_ts"]
            if ets is None:
                unknown_excluded += 1
                continue
            if ts_from is not None and ets < ts_from:
                continue
            if ts_to is not None and ets >= ts_to:
                continue
        time_aux = r["event_ts"] if r["event_ts"] is not None else (r["stated_at"] if r["stated_at"] is not None else (r["created_at"] or 0))
        scored.append((score, time_aux or 0, r))

    scored.sort(key=lambda x: (-x[0], -x[1], x[2]["id"]))
    if len(scored) > limit:
        # Diversity: prefer not filling the whole list from one conversation
        # (soft penalty only; strong evidence from one conversation can still win).
        pool = list(scored[: max(limit * 4, 24)])
        picked, seen_conv = [], {}
        while pool and len(picked) < limit:
            best_i, best_adj = 0, None
            for i, item in enumerate(pool):
                cid_pen = seen_conv.get(item[2]["conversation_id"], 0)
                adj = item[0] * (1.0 - 0.12 * min(cid_pen, 3)) - 3.0 * min(cid_pen, 3)
                if best_adj is None or adj > best_adj:
                    best_adj, best_i = adj, i
            item = pool.pop(best_i)
            picked.append(item)
            cid = item[2]["conversation_id"]
            seen_conv[cid] = seen_conv.get(cid, 0) + 1
        scored = picked
    hits = []
    for score, _, r in scored[:limit]:
        hits.append({
            "id": r["id"], "conversation_id": r["conversation_id"], "time": r["event_time"],
            "event": r["event"], "entities": json.loads(r["entities"] or "[]"), "status": r["status"],
            "source": r["source"], "quote": r["quote"], "row_ids": json.loads(r["row_ids"] or "[]"),
            "confidence": r["confidence"], "title": r["title"], "platform": r["platform"],
            "kind": r["kind"] or "", "stated_at": fmt_ts(r["stated_at"]) if r["stated_at"] else None,
            "indexed_at": fmt_ts(r["created_at"]) if r["created_at"] else None,
            "score": round(score, 3),
        })
    return {
        "query": query, "entity": entity, "source": source,
        "from_date": from_date, "to_date": to_date,
        "unknown_time_excluded": unknown_excluded,
        "ranking": "relevance_then_event_time",
        "feedback_applied": bool(fb and fb.get("matched")),
        "confirmed_answers": (fb.get("answers") if fb else []) or [],
        "hits": hits,
    }


def main():
    ap = argparse.ArgumentParser()
    from memory_hub import hub_config
    ap.add_argument("--db", type=Path, default=hub_config.DB_PATH)
    ap.add_argument("--conversations", help="comma separated conversation ids")
    ap.add_argument("--query", help="select conversations whose messages match this text")
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--all", action="store_true", help="all conversations not yet indexed (honors --limit/--source)")
    ap.add_argument("--source", help="filter --all by source, e.g. chatgpt")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--include-ai", action="store_true", help="keep AI/mixed-source events too (default: user-only)")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--backend", choices=("api", "opencode"), default="api")
    ap.add_argument("--model", default=hub_config.MODEL_PRIMARY, help="model for --backend opencode (set MEMORY_HUB_MODEL in .env)")
    a = ap.parse_args()
    from memory_hub.core.fast_read import reader
    from memory_hub.core.hub_ingest import connect
    if a.stats:
        db = reader(a.db)
        stats = {
            "events": db.execute("select count(*) from event_index").fetchone()[0],
            "conversations": db.execute("select count(distinct conversation_id) from event_index").fetchone()[0],
        }
        try:
            stats["attempted"] = db.execute("select count(*) from event_attempts").fetchone()[0]
        except sqlite3.OperationalError:
            stats["attempted"] = 0
        print(json.dumps(stats))
        return
    db = connect(a.db)
    ensure_event_schema(db)
    if a.conversations:
        ids = [x.strip() for x in a.conversations.split(",") if x.strip()]
        targets = []
        for cid in ids:
            row = db.execute("select title from conversations where id=?", (cid,)).fetchone()
            targets.append((cid, row[0] if row else cid))
    elif a.query:
        targets = db.execute(
            "select distinct c.id, c.title from conversations c join messages m on m.conversation_id=c.id"
            " where m.body like ? order by c.updated_at desc limit ?",
            ("%" + a.query + "%", a.limit),
        ).fetchall()
    elif a.all:
        cond, params = [], []
        if a.source:
            cond.append("c.source=?")
            params.append(a.source)
        if not a.force:
            cond.append("c.id not in (select distinct conversation_id from event_index)")
            cond.append("c.id not in (select cid from event_attempts)")
        where = (" where " + " and ".join(cond)) if cond else ""
        targets = db.execute(
            "select c.id, c.title from conversations c" + where
            + " order by c.updated_at desc limit ?",
            (*params, a.limit),
        ).fetchall()
    else:
        raise SystemExit("need --conversations, --query or --all")
    llm = hub_llm.pipeline_llm(a.model) if a.backend == "opencode" else load_llm_env()
    stats = build(db, targets, llm, force=a.force, include_ai=a.include_ai)
    print(json.dumps(stats, ensure_ascii=False))


if __name__ == "__main__":
    main()

