#!/usr/bin/env python3
"""Layered low-token recall, query normalization and the dated state ledger readers."""
import re
import json
import sqlite3
from pathlib import Path

from memory_hub.core.fast_read import finish_recall, preview
from memory_hub.core.hub_core import fmt_ts

# -------------------- Layered Retrieval (Low Token) --------------------

def fts_escape(q: str) -> str:
    q = q.strip().replace('"', '""')
    return f'"{q}"'


_QUERY_STOP_PHRASES = sorted([
    "帮我回忆一下", "帮我回忆", "回忆一下", "我想问", "我之前", "有什么", "为什么", "怎么样",
    "关于", "有关", "之前", "以前", "当时", "后来", "现在", "目前", "最近", "今天", "昨天", "明天",
    "帮我", "请问", "一下", "回忆", "记得", "什么", "怎么", "怎样", "如何", "哪些", "哪个", "是否",
    "可以", "需要", "进行", "一个", "这个", "那个", "我们", "你们", "他们", "自己", "觉得", "认为",
    "知道", "告诉", "问问", "过程", "原因", "想法", "看法", "时候", "的话", "以及", "或者", "因为",
    "所以", "但是", "不过", "然后", "还有", "如果", "那么", "一些", "有点", "比较", "非常", "真的",
    "其实", "就是", "还是", "已经", "没有", "不是", "问题", "内容", "东西", "事情", "地方", "时间",
    "具体", "清楚", "简单", "主要", "可能", "应该", "大概", "来说", "方面", "相关",
], key=len, reverse=True)
_QUERY_EDGE_STOP = "我你他她它的了和与及或也就都还又把被给在从到里上下中吗呢吧啊呀哦嗯这那哪些有是"
_QUERY_STOP_GRAMS = {
    "什么", "怎么", "怎样", "如何", "哪些", "哪个", "这个", "那个", "我们", "你们", "他们", "自己",
    "一下", "一个", "一些", "有点", "比较", "非常", "真的", "其实", "然后", "因为", "所以", "但是",
    "不过", "还有", "或者", "以及", "如果", "那么", "的话", "关于", "有关", "之前", "以前", "当时",
    "后来", "现在", "目前", "最近", "今天", "昨天", "明天", "记得", "回忆", "帮我", "请问", "觉得",
    "认为", "知道", "告诉", "问题", "内容", "东西", "事情", "地方", "时间", "具体", "清楚", "简单",
    "主要", "可能", "应该", "大概", "过程", "原因", "想法", "看法", "时候",
}
from memory_hub import hub_config

_DEFAULT_SYNONYMS = {
    "换工作": ["离职", "辞职", "求职", "面试", "入职", "跳槽"],
    "离职": ["辞职", "换工作", "裸辞", "求职"],
    "辞退": ["开除", "解雇", "解除", "试用期", "劳动仲裁"],
    "劳动仲裁": ["仲裁", "仲裁申请", "赔偿"],
    "数据中心": ["记忆中心", "记忆库", "记忆管理", "memory-hub", "memory hub"],
    "记忆中心": ["数据中心", "记忆管理", "memory-hub"],
    "记忆管理": ["记忆中心", "记忆库", "memory-hub"],
    "api key": ["apikey", "密钥", "凭据", "api_key"],
    "api_key": ["apikey", "密钥", "凭据", "api key"],
    "服务器": ["云服务器", "ecs", "主机"],
}
_SYN_FILE = hub_config.env("MEMORY_HUB_SYNONYMS")
_QUERY_SYNONYMS = dict(_DEFAULT_SYNONYMS)
if _SYN_FILE:
    _QUERY_SYNONYMS.update(json.loads(Path(_SYN_FILE).read_text(encoding="utf-8")))
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_.+-]{1,}")
_NUM_CJK = re.compile(r"\d+(?:\.\d+)?(?:[\u4e00-\u9fff]{1,2})?")
_NUM_BARE = re.compile(r"\d+(?:\.\d+)?")


def query_terms(query: str, synonyms: bool = True) -> list[str]:
    """Cheap, dependency-free query terms for Chinese + English.

    Natural-language questions rarely appear verbatim in stored text.  We keep
    ASCII words, numeric tokens (amounts/distances like 450, 2.3公里) and build
    2-4 character CJK n-grams after removing common question/stop phrases.
    Longest terms are tried first by FTS OR; short/whole terms are used by the
    LIKE fallback.
    """
    q = (query or "").strip().lower()
    if not q:
        return []
    terms = set()
    for token in _ASCII_TOKEN.findall(q):
        if token not in _QUERY_STOP_GRAMS:
            terms.add(token)
    for token in _NUM_CJK.findall(q):
        terms.add(token)
        for bare in _NUM_BARE.findall(token):
            if len(bare) >= 2:
                terms.add(bare)
    chunks = []
    for run in _CJK_RUN.findall(q):
        cleaned = run
        for phrase in _QUERY_STOP_PHRASES:
            cleaned = cleaned.replace(phrase, " ")
        for chunk in cleaned.split():
            chunk = chunk.strip(_QUERY_EDGE_STOP)
            if len(chunk) >= 2:
                chunks.append(chunk)
    parts = []
    for chunk in chunks:
        # Chinese possessive/attributive particle "的" splits phrases:
        # "我目前公司的产品" -> 公司 + 产品 (not one long keyword "公司的产品").
        if len(chunk) >= 4 and "的" in chunk[1:-1]:
            parts.extend(p for p in chunk.split("的") if len(p) >= 2)
        else:
            parts.append(chunk)
    for chunk in parts:
        chunk = chunk.strip(_QUERY_EDGE_STOP)
        if len(chunk) < 2:
            continue
        if len(chunk) <= 10:
            terms.add(chunk)
        for n in (2, 3, 4):
            for i in range(0, max(0, len(chunk) - n + 1)):
                gram = chunk[i:i + n]
                if gram in _QUERY_STOP_GRAMS:
                    continue
                if all(ch in _QUERY_EDGE_STOP for ch in gram):
                    continue
                terms.add(gram)
    if synonyms:
        for cue, expansions in _QUERY_SYNONYMS.items():
            if cue in q:
                terms.update(expansions)
    return sorted((t for t in terms if len(t) >= 2), key=lambda t: (-len(t), t))


def _fts_or_expression(terms: list[str], max_terms: int = 16) -> str:
    picked = [t for t in terms if len(t) >= 3][:max_terms]
    return " OR ".join(fts_escape(t) for t in picked)


def _like_score(fields: list[tuple[str, int]], terms: list[str]) -> int:
    score = 0
    for text, weight in fields:
        low = (text or "").lower()
        if not low:
            continue
        for term in terms:
            if term in low:
                score += weight * len(term)
    return score


def _score_l2_rows(rows, terms: list[str]) -> list:
    scored = []
    for r in rows:
        score = _like_score([
            (r["title"], 4), (r["summary"], 3), (r["decisions"], 2),
            (r["entities"], 1), (r["tags"], 1),
        ], terms)
        if score >= 4:
            scored.append((score, r["updated_at"] or 0, r))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [x[2] for x in scored]


_MACHINE_STARTS = ("<", "[important", "this is an automatically generated checkpoint", "# conversation info")


def _is_user_text(body: str) -> bool:
    b = (body or "").lstrip()
    if not b:
        return False
    low = b[:400].lower()
    if b.startswith("<") or low.startswith("[important") or b.lower().startswith("# conversation info"):
        return False
    if "system-reminder" in low or "teammate-message" in low or "compacted-summary" in low:
        return False
    return True


def user_words(db: sqlite3.Connection, args: dict) -> dict:
    """Search only the user's own messages, returning each hit with nearby context."""
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query required")
    terms = query_terms(query)
    limit = max(1, min(int(args.get("limit", 8)), 20))
    window = max(0, min(int(args.get("context", 2)), 5))
    budget = max(500, min(int(args.get("max_chars", 16000)), 40000))
    cond = ["m.role='user'", "coalesce(m.is_noise,0)=0"]
    params = []
    expr = _fts_or_expression(terms)
    if expr:
        cond.append("m.id in (select rowid from messages_fts where messages_fts match ?)")
        params.append(expr)
    if args.get("source"):
        cond.append("c.source=?")
        params.append(str(args["source"]))
    import datetime as _dt
    tz = _dt.timezone(_dt.timedelta(hours=8))
    for key, op, extra in (("from_date", ">=", 0), ("to_date", "<", 86400)):
        if args.get(key):
            v = _dt.datetime.fromisoformat(str(args[key]))
            if v.tzinfo is None:
                v = v.replace(tzinfo=tz)
            cond.append("m.created_at" + op + "?")
            params.append(v.timestamp() + extra)
    if len(cond) == 1:
        raise ValueError("supply a query or filter")
    mcols = {rw[1] for rw in db.execute("pragma table_info(messages)")}
    prov_sel = ",coalesce(m.provenance,'') provenance" if "provenance" in mcols else ",'' provenance"
    pool = db.execute(
        "select m.id,m.conversation_id,m.seq,m.created_at,m.body,c.source,c.title" + prov_sel +
        " from messages m join conversations c on c.id=m.conversation_id where "
        + " and ".join(cond) + " order by m.created_at desc limit ?",
        (*params, limit * 40),
    ).fetchall()
    scored = []
    for r in pool:
        if not _is_user_text(r["body"]):
            continue
        if r["source"] == "claude-code" and (r["provenance"] or "unknown") != "human_explicit":
            continue  # agent instructions / system notices / unverified provenance are not "my words"
        body = r["body"].lower()
        score = sum(1 for t in terms if t in body)
        scored.append((score, r["created_at"] if r["created_at"] is not None else float("-inf"), r))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    hits, used = [], 0
    for score, _, r in scored[:limit]:
        entry = {
            "row_id": r["id"],
            "conversation_id": r["conversation_id"],
            "seq": r["seq"],
            "source": r["source"],
            "title": r["title"],
            "date": fmt_ts(r["created_at"]),
            "my_words": (r["body"] or "").strip()[:2000],
            "provenance": (r["provenance"] or "human_explicit") if r["source"] == "claude-code" else "",
            "context": [],
        }
        if r["seq"] is not None and window:
            for c in db.execute(
                "select seq,role,created_at,body from messages where conversation_id=? "
                "and seq between ? and ? and coalesce(is_noise,0)=0 order by seq",
                (r["conversation_id"], r["seq"] - window, r["seq"] + window),
            ):
                if c["seq"] == r["seq"] and c["role"] == "user":
                    continue
                text = (c["body"] or "").strip()
                if not text:
                    continue
                entry["context"].append({
                    "seq": c["seq"],
                    "role": c["role"],
                    "date": fmt_ts(c["created_at"]),
                    "text": text[:600],
                })
        size = len(json.dumps(entry, ensure_ascii=False))
        if hits and used + size > budget:
            break
        hits.append(entry)
        used += size
    return {"query": query, "terms": terms[:12], "hits": hits, "hit_chars": used}


def get_states(db: sqlite3.Connection, domain: str | None = None, key: str | None = None,
               include_history: bool = False) -> list:
    """Return dated stance/state records. Current means valid_to IS NULL."""
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_states'"
    ).fetchone()
    if not exists:
        return []
    clauses, params = [], []
    if not include_history:
        from memory_hub.core.hub_read_policy import credible_current_rows
        return credible_current_rows(db, domain, key)
    if domain:
        clauses.append("domain = ?")
        params.append(domain)
    if key:
        clauses.append("key = ?")
        params.append(key)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    order = " ORDER BY domain, key, effective_from DESC" if include_history else " ORDER BY effective_from DESC"
    return db.execute(
        "SELECT * FROM memory_states" + where + order, params
    ).fetchall()


def state_block_for_query(db: sqlite3.Connection, terms: list[str], max_items: int = 3,
                          past: bool = False, force_states=None) -> str:
    rows = get_states(db, include_history=True) if past else get_states(db)
    if past:
        rows = [r for r in rows if r["valid_to"] is not None]
    if not rows or not (terms or force_states):
        return ""
    forced = {(s["domain"], s["key"]) for s in (force_states or [])}
    scored = []
    for r in rows:
        hay = f"{r['domain']} {r['key']} {r['value']} {r['note']}".lower()
        score = sum(len(t) for t in (terms or []) if t in hay)
        if (r["domain"], r["key"]) in forced:
            score += 1000
        if score > 0:
            scored.append((score, r["effective_from"] or 0, r))
    if not scored:
        return ""
    scored.sort(key=lambda x: (-x[0], -x[1]))
    limit = max(max_items, len(forced)) if forced else max_items
    header = "[历史状态（已失效，仅代表当时）]" if past else "[当前状态 · 有时效，以最新明确陈述为准]"
    lines = [header]
    for _, _, r in scored[:limit]:
        period = (f"{fmt_ts(r['effective_from'])} → {fmt_ts(r['valid_to'])}" if past
                  else f"自 {fmt_ts(r['effective_from'])}")
        lines.append(f"- {r['domain']}/{r['key']}（{period}，置信度 {r['confidence']}）：{r['value']}")
        if r["note"]:
            lines.append(f"  注：{r['note']}")
    return "\n".join(lines)


def current_state_profile(db: sqlite3.Connection, max_items: int = 8) -> str:
    rows = get_states(db)
    if not rows:
        return ""
    lines = ["[当前状态 · 有时效，随最新陈述更新]"]
    for r in rows[:max_items]:
        lines.append(
            f"- {r['domain']}/{r['key']}（自 {fmt_ts(r['effective_from'])}，置信度 {r['confidence']}）：{r['value']}"
        )
    return "\n".join(lines)


def recall_memory(
    db: sqlite3.Connection,
    query: str,
    layers: str = "L0,L1,L2",
    max_chars: int = 1500,
    source: str | None = None,
    include_raw: bool = False,
    include_noise: bool = False,
) -> str:
    from memory_hub.core.fast_read import finish_recall,preview
    max_chars=max(1,min(int(max_chars),6000))
    wanted = {x.strip().upper() for x in layers.split(",") if x.strip()}
    out = []
    used = 0

    def append_block(text: str) -> bool:
        nonlocal used
        if not text:
            return True
        if used + len(text) > max_chars:
            rem = max_chars - used
            if rem > 80:
                out.append(preview(text,rem))
                used = max_chars
            return False
        out.append(text)
        used += len(text) + 2
        return True

    q = (query or "").strip()
    qterms = query_terms(q)
    # "我目前公司/住处/项目..." style queries: add current-slot terms + entity aliases
    ctx_states = []
    past_intent = False
    if q:
        try:
            from memory_hub.core.hub_state_context import context_slots, context_terms, has_past_intent
            ctx_states = context_slots(db, q)
            ctx = context_terms(db, q)
            past_intent = has_past_intent(q)
        except Exception:
            ctx = []
        try:
            from memory_hub.core.hub_aliases import expand_query as _expand_aliases
            aliases = _expand_aliases(db, q)
        except Exception:
            aliases = []
        extra = list(dict.fromkeys(list(ctx) + list(aliases)))
        if extra:
            qterms = list(dict.fromkeys(list(qterms) + extra))
    fb = None
    if q:
        try:
            from memory_hub.core.hub_feedback import load_rules as _load_feedback_rules
            fb = _load_feedback_rules(db, q)
        except Exception:
            fb = None

    if source:
        wanted.difference_update({'L0','L1'})
    if include_raw or 'L3' in wanted:
        # Reserve space for the evidence even when an earlier layer fills the budget.
        upper=','.join(sorted(wanted-{'L3'}))
        partial=recall_memory(db,q,upper,max_chars//2,source,False,include_noise) if upper else ''
        return finish_recall(db,q,[partial] if partial and not partial.startswith(('[L3','未在')) else [],source,wanted,True,max_chars,include_noise)

    # Current, dated stance records go first: historical L0/L1/L2 text is evidence,
    # not a statement of what the user currently believes.
    if q and not past_intent and not source and "L0" in wanted:
        from memory_hub.core import hub_read_policy
        if re.search(r"财务|余额|资产|还款|欠款|负债|收入|支出|存款|账本|花了|多少钱", q):
            append_block("[财务] 对话记录仅供追溯，当前金额须查询已授权的账本。")
        if not append_block(hub_read_policy.render_questionable(db, qterms, q, max_items=2)):
            return "\n\n".join(out)
        if ctx_states or re.search(r"当前|现在|最近|目前|最新|今天", q):
            if not append_block("\n".join(hub_read_policy.profile_stale_warnings(db))):
                return "\n\n".join(out)
    if q and (qterms or ctx_states) and not source:
        state_block = state_block_for_query(db, qterms, past=past_intent,
                                            force_states=(None if past_intent else ctx_states))
        if state_block and not append_block(state_block):
            return "\n\n".join(out)
    if fb and fb.get("answers"):
        if not append_block("[检索反馈 · 已确认答案]\n" + "\n".join(f"- {a[:500]}" for a in fb["answers"][:3])):
            return "\n\n".join(out)

    # L0: all profile notes, newest first; capped so it cannot crowd out L1/L2.
    if "L0" in wanted and q and qterms:
        rows = db.execute(
            "SELECT key, content, updated_at FROM l0_profile ORDER BY updated_at DESC"
        ).fetchall()
        matched = []
        seen_lines = set()
        for r in rows:
            for line in (r["content"] or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                low = line.lower()
                score = sum(len(t) for t in qterms if t in low)
                if score > 0 and line not in seen_lines:
                    seen_lines.add(line)
                    matched.append((score, r["updated_at"] or 0, line[:240]))
        matched.sort(key=lambda x: (-x[0], -x[1]))
        if matched:
            l0_budget = max(120, int(max_chars * 0.25))
            picked, used_l0 = [], 0
            for _, _, line in matched[:8]:
                if picked and used_l0 + len(line) > l0_budget:
                    break
                picked.append(line)
                used_l0 += len(line) + 1
            if picked:
                if not append_block("[L0 历史画像 / 手工记忆（可能含过去观点，当前状态见上）]\n" + "\n".join(picked)):
                    return "\n\n".join(out)

    # L1: small table, score all cards with n-gram terms (works for natural questions)
    if "L1" in wanted and q and qterms:
        rows = db.execute(
            "SELECT id, title, category, summary, key_facts, updated_at FROM l1_topics"
        ).fetchall()
        scored = []
        for r in rows:
            score = _like_score([
                (r["title"], 4), (r["category"], 2), (r["summary"], 3), (r["key_facts"], 3),
            ], qterms)
            if score >= 4:
                scored.append((score, r["updated_at"] or 0, r))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        l1_rows = [x[2] for x in scored[:4]]
        if l1_rows:
            lines = ["[L1 主题知识卡（历史归纳，可能滞后）]"]
            l1_budget = max(160, int(max_chars * 0.30))
            used_l1 = 0
            for r in l1_rows:
                line = f"- {r['title']} ({r['category']}): {r['summary']}" + (f" | 关键事实: {r['key_facts']}" if r["key_facts"] else "")
                line = line[:360]
                if len(lines) > 1 and used_l1 + len(line) > l1_budget:
                    break
                lines.append(line)
                used_l1 += len(line) + 1
            if not append_block("\n".join(lines)):
                return "\n\n".join(out)

    # L2: BM25 phrase -> BM25 OR of query n-grams -> LIKE weighted scoring
    if "L2" in wanted and q and qterms:
        l2_rows = []
        src_sql = " AND d.source = ?" if source else ""
        src_params = [source] if source else []
        select_fields = """SELECT d.conversation_id, d.source, d.title, d.summary, d.decisions,
                                  d.entities, d.tags, d.updated_at,
                                  (d.distill_mode='stale' OR d.source_hash IS NOT c.content_hash
                                    OR d.updated_at<c.updated_at) AS stale,
                                  c.updated_at AS conv_updated_at
                           FROM l2_digests d JOIN conversations c ON c.id = d.conversation_id"""
        used_fts = False
        if len(q) >= 3:
            try:
                l2_rows = db.execute(
                    f"""{select_fields}
                        WHERE d.rowid IN (SELECT rowid FROM l2_fts WHERE l2_fts MATCH ?) {src_sql}
                        ORDER BY d.updated_at DESC LIMIT 8""",
                    [fts_escape(q), *src_params],
                ).fetchall()
                used_fts = bool(l2_rows)
            except sqlite3.Error:
                l2_rows = []
        if not l2_rows and len(q) >= 3:
            expr = _fts_or_expression(qterms)
            if expr:
                try:
                    l2_rows = db.execute(
                        f"""SELECT d.conversation_id, d.source, d.title, d.summary, d.decisions,
                                   d.entities, d.tags, d.updated_at,
                                   (d.distill_mode='stale' OR d.source_hash IS NOT c.content_hash
                                    OR d.updated_at<c.updated_at) AS stale,
                                   c.updated_at AS conv_updated_at
                            FROM l2_fts
                            JOIN l2_digests d ON d.rowid = l2_fts.rowid
                            JOIN conversations c ON c.id = d.conversation_id
                            WHERE l2_fts MATCH ? {src_sql}
                            ORDER BY bm25(l2_fts, 4.0, 3.0, 2.0, 1.0, 1.0) ASC,
                                     d.updated_at DESC LIMIT 8""",
                        [expr, *src_params],
                    ).fetchall()
                    used_fts = bool(l2_rows)
                except sqlite3.Error:
                    l2_rows = []
        if not l2_rows:
            all_rows = db.execute(
                f"""{select_fields} {(' WHERE d.source = ?' if source else '')}
                    ORDER BY d.updated_at DESC""",
                src_params,
            ).fetchall()
            l2_rows = _score_l2_rows(all_rows, qterms)[:8]
            used_fts = False
        # Semantic channel is optional: only fuse when keyword recall is weak
        # (few/no FTS hits), so normal queries skip the embedding API entirely.
        if l2_rows and (not used_fts or len(l2_rows) <= 2):
            lex_ids = [r["conversation_id"] for r in l2_rows]
            try:
                from memory_hub.core.embed_index import fuse_vectors
                fused = fuse_vectors(db, q, lex_ids)
            except Exception:
                fused = lex_ids
            if fused != lex_ids:
                by_id = {r["conversation_id"]: r for r in l2_rows}
                missing = [cid for cid in fused if cid not in by_id]
                if missing:
                    ph = ",".join("?" * len(missing))
                    for r in db.execute(f"{select_fields} WHERE d.conversation_id IN ({ph})", missing):
                        by_id[r["conversation_id"]] = r
                l2_rows = [by_id[cid] for cid in fused if cid in by_id]
        if l2_rows and fb and (fb["good_convs"] or fb["bad_convs"]):
            def _fb_pos(idx_r):
                idx, r = idx_r
                cid = r["conversation_id"]
                g = fb["good_convs"].get(cid, 0.0)
                b = fb["bad_convs"].get(cid, 0.0)
                keep = not (b >= 0.95 and g <= 0)
                return (0 if (keep and g > 0) else (1 if keep else 2), -g, b, idx)
            ordered = sorted(list(enumerate(l2_rows)), key=_fb_pos)
            l2_rows = [r for _, r in ordered
                       if not (fb["bad_convs"].get(r["conversation_id"], 0.0) >= 0.95
                               and fb["good_convs"].get(r["conversation_id"], 0.0) <= 0)]
        if l2_rows:
            lines = ["[L2 会话摘要（历史证据，按日期；不代表当前立场）]"]
            from memory_hub.core import provenance as _prov
            for r in l2_rows:
                dec = f" | 决策: {r['decisions']}" if r["decisions"] else ""
                stale = "；摘要旧于原会话，待重新提炼" if r["stale"] else ""
                pnote = ""
                if r["source"] == "claude-code":
                    pnote = _prov.label_suffix(db, r["conversation_id"], "claude-code")
                lines.append(
                    f"- [{r['source']} | {fmt_ts(r['updated_at'])}] {r['title']} (id={r['conversation_id']}){stale}"
                    + (f" {pnote}" if pnote else "") +
                    f"\n  {r['summary']}{dec}"
                )
            if not append_block("\n".join(lines)):
                return "\n\n".join(out)

    return finish_recall(db,q,out,source,wanted,include_raw,max_chars,include_noise)
