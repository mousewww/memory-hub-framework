#!/usr/bin/env python3
"""Lightweight incremental memory pyramid for Memory Hub.

Level 0: domain nodes (investment, memory, career, ...)
Level 1: cluster nodes (domain x calendar month)
Level 2: leaf nodes (one L2 digest leaf for short conversations, or
         ~8k-char chunk leaves for long conversations)
Raw L3 messages remain untouched; every leaf keeps conversation id and
message/seq range so any summary can be audited against the original.

Only changed conversations get new leaf nodes.  Cluster/domain summaries are
cheap extractive condensations recomputed from current children.  An LLM
upgrade can later replace a node summary in place while keeping the same id.
"""
import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
DB = hub_config.DB_PATH
TZ = timezone(timedelta(hours=8))
from memory_hub.core.hub_facade import fmt_ts, open_db, query_terms  # noqa: E402

CHUNK_CHARS = 8000
SHORT_CONV_CHARS = 12000

# Persistent cache of LLM-upgraded summaries for long-conversation leaves.
# Keyed by the source leaf's stable natural key + a hash of its raw messages,
# so a later incremental rebuild reuses the summary only when the chunk is
# unchanged; otherwise it falls back to the extractive summary until upgraded.
LEAF_SUMMARY_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_leaf_summaries (
    source_conv_id TEXT NOT NULL,
    source_seq_start INTEGER NOT NULL,
    source_seq_end INTEGER NOT NULL,
    chunk_hash TEXT NOT NULL,
    summary TEXT NOT NULL,
    key_facts TEXT NOT NULL DEFAULT '',
    input_chars INTEGER NOT NULL DEFAULT 0,
    truncated INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ready',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source_conv_id, source_seq_start, source_seq_end)
)
"""


def ensure_leaf_summary_table(db):
    db.execute(LEAF_SUMMARY_SCHEMA)


def chunk_content_hash(chunk):
    """Stable hash of the raw chunk messages (independent of DB row ids)."""
    h = hashlib.sha256()
    for m in chunk:
        h.update(str(m["seq"]).encode("utf-8"))
        h.update(b"\0")
        h.update(str(m["role"] or "").encode("utf-8"))
        h.update(b"\0")
        h.update((m["body"] or "").encode("utf-8", "ignore"))
        h.update(b"\0")
    return h.hexdigest()[:24]

DOMAIN_ORDER = ["investment", "memory", "projects", "career", "relationships", "life", "ai_tech", "other"]
DOMAIN_LABELS = {
    "investment": "投资与交易",
    "memory": "记忆与个人系统",
    "projects": "项目与业务",
    "career": "工作与职业",
    "relationships": "关系与家人",
    "life": "生活与健康",
    "ai_tech": "AI 与技术",
    "other": "其他",
}
DOMAIN_KEYWORDS = {
    "investment": ["投资", "股票", "基金", "期货", "期权", "量化", "价值投资", "估值", "a股", "沪深300",
                   "中证500", "红利", "保险", "券商", "半导体", "仓位", "回撤", "交易",
                   "宏观", "基本面", "科创50", "分红", "债券", "止损", "牛市", "熊市"],
    "memory": ["记忆", "memory-hub", "memory hub", "数据中心", "画像", "数据管理", "知识库", "上下文",
               "l0", "l1", "l2", "l3", "persona", "归档", "rag", "检索", "数据仓", "数据中心"],
    "projects": ["数字员工", "教程", "自媒体", "网站", "客服", "跨境", "项目", "产品",
                 "变现", "副业", "创业", "产品", "客户", "商业", "甲方", "交付", "项目", "店铺", "电商", "订单"],
    "career": ["工作", "求职", "面试", "简历", "离职", "入职", "辞职", "裸辞", "仲裁", "老板", "公司",
               "薪资", "工资", "试用期", "转正", "职业", "加班", "同事", "offer", "招聘", "boss", "岗位",
               "劳动合同", "赔偿"],
    "relationships": ["恋爱", "女友", "女朋友", "对象", "姐姐", "家人", "父母", "爸爸", "妈妈", "表哥",
                      "结婚", "伴侣", "朋友", "社交", "孤独", "相亲"],
    "life": ["生活", "健身", "篮球", "羽毛球", "钢琴", "护肤", "早餐", "早饭", "公寓", "租房", "睡眠",
             "饮食", "健康", "游戏", "旅行", "回家", "体态", "减肥", "跑步", "头发", "衣服", "手机", "电脑"],
    "ai_tech": ["ai", "agent", "模型", "llm", "mcp", "rag", "n8n", "代码", "编程", "开发", "架构", "服务器",
                "部署", "数据库", "接口", "自动化", "浏览器", "插件", "工具", "提示词", "gpu", "算力"],
}


def month_of(ts):
    if not ts:
        return "unknown"
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m")


def clip(text, n):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def clip_tail(text, n):
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= n:
        return text
    half = max(20, (n - 1) // 2)
    return text[:half] + "…" + text[-half:]


def classify_domain(title, summary, tags=(), entities=()):
    hay = " ".join([title or "", summary or "", tags or "", entities or ""]).lower()
    title_low = (title or "").lower()
    best, best_score = "other", 0
    for domain in DOMAIN_ORDER:
        if domain == "other":
            continue
        score = 0
        for kw in DOMAIN_KEYWORDS.get(domain, []):
            if kw in title_low:
                score += 2
            if kw in hay:
                score += 1
        if score > best_score:
            best, best_score = domain, score
    return best, best_score


def _is_nonhuman(m, cc=True):
    if not cc:
        return False
    try:
        p = m["provenance"]
    except (KeyError, IndexError, TypeError):
        p = ""
    return bool(p) and p != "human_explicit"


def extractive_summary(msgs, max_chars=700, source=""):
    cc = source == "claude-code"
    users = [m for m in msgs if m["role"] == "user" and m["body"].strip() and not _is_nonhuman(m, cc)]
    tasks = [m for m in msgs if m["role"] == "user" and m["body"].strip() and _is_nonhuman(m, cc)]
    assistants = [m for m in msgs if m["role"] == "assistant" and m["body"].strip()]
    parts = []
    if tasks:
        kinds = sorted({(m["provenance"] if m["provenance"] else "unknown") for m in tasks})
        parts.append("程序任务/非本人来源(" + ",".join(kinds) + ")：" + clip_tail(tasks[0]["body"], 180))
    if users:
        parts.append("问：" + clip_tail(users[0]["body"], 220))
    if len(users) > 1:
        parts.append("后问：" + clip(users[-1]["body"], 180))
    if assistants:
        parts.append("答(AI)：" + clip_tail(assistants[-1]["body"], 250))
    if not parts:
        parts.append(clip_tail(msgs[0]["body"], 300))
        if len(msgs) > 1:
            parts.append(clip(msgs[-1]["body"], 250))
    return " | ".join(parts)[:max_chars]


def split_chunks(msgs, chunk_chars=CHUNK_CHARS):
    chunks, current, chars = [], [], 0
    for m in msgs:
        n = len(m["body"] or "")
        if current and chars + n > chunk_chars:
            chunks.append(current)
            current, chars = [], 0
        current.append(m)
        chars += n
    if current:
        chunks.append(current)
    return chunks


def _conversation_signature(c, l2, domain, month):
    raw = "\x1f".join([
        c["content_hash"] or "", c["title"] or "", domain, month,
        (l2["summary"] if l2 else "") or "", (l2["decisions"] if l2 else "") or "",
        (l2["entities"] if l2 else "") or "", (l2["tags"] if l2 else "") or "",
        (l2["distill_mode"] if l2 else "") or "", str((l2["updated_at"] if l2 else "") or ""),
    ])
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:24]


def ensure_domain(db, domain, now):
    row = db.execute(
        """SELECT id FROM memory_nodes WHERE kind='domain' AND domain=? AND month=''
           AND source_conv_id='' AND source_seq_start=-1 AND source_seq_end=-1""",
        (domain,),
    ).fetchone()
    if row:
        return row["id"]
    cur = db.execute(
        """INSERT INTO memory_nodes (parent_id, level, kind, domain, month, title, summary, key_facts,
               source_conv_id, source_seq_start, source_seq_end, generated_at, updated_at)
           VALUES (NULL, 0, 'domain', ?, '', ?, '', '', '', -1, -1, ?, ?)""",
        (domain, DOMAIN_LABELS.get(domain, domain), now, now),
    )
    return cur.lastrowid


def ensure_cluster(db, domain, month, domain_id, now):
    row = db.execute(
        """SELECT id FROM memory_nodes WHERE kind='cluster' AND domain=? AND month=?
           AND source_conv_id='' AND source_seq_start=-1 AND source_seq_end=-1""",
        (domain, month),
    ).fetchone()
    title = f"{DOMAIN_LABELS.get(domain, domain)} · {month}"
    if row:
        db.execute("UPDATE memory_nodes SET parent_id=?, title=?, updated_at=? WHERE id=?",
                   (domain_id, title, now, row["id"]))
        return row["id"]
    cur = db.execute(
        """INSERT INTO memory_nodes (parent_id, level, kind, domain, month, title, summary, key_facts,
               source_conv_id, source_seq_start, source_seq_end, generated_at, updated_at)
           VALUES (?, 1, 'cluster', ?, ?, ?, '', '', '', -1, -1, ?, ?)""",
        (domain_id, domain, month, title, now, now),
    )
    return cur.lastrowid


def recompute_groups(db, now):
    clusters = db.execute(
        "SELECT id, domain, month, title FROM memory_nodes WHERE kind='cluster'"
    ).fetchall()
    live_clusters = []
    for cl in clusters:
        children = db.execute(
            """SELECT title, summary, key_facts, time_start, time_end, char_count
               FROM memory_nodes WHERE kind='leaf' AND parent_id=? ORDER BY time_end DESC""",
            (cl["id"],),
        ).fetchall()
        if not children:
            db.execute("DELETE FROM memory_nodes WHERE id=?", (cl["id"],))
            continue
        live_clusters.append(cl["id"])
        parts = []
        for ch in children[:10]:
            parts.append(f"{clip(ch['title'], 44)}：{clip(ch['summary'], 120)}")
        start = min((c["time_start"] for c in children if c["time_start"]), default=None)
        end = max((c["time_end"] for c in children if c["time_end"]), default=None)
        summary = (
            f"{len(children)} 个片段/会话，时间 {fmt_ts(start)}–{fmt_ts(end)}。"
            + " ｜ ".join(parts)
        )[:1400]
        facts = "；".join(clip(c["title"], 36) for c in children[:12])[:800]
        chars = sum((c["char_count"] or 0) for c in children)
        old = db.execute(
            "SELECT summary, key_facts, child_count, char_count, time_start, time_end FROM memory_nodes WHERE id=?",
            (cl["id"],),
        ).fetchone()
        sig = (old["summary"], old["key_facts"], old["child_count"],
               old["char_count"], old["time_start"], old["time_end"])
        if sig != (summary, facts, len(children), chars, start, end):
            db.execute(
                """UPDATE memory_nodes SET summary=?, key_facts=?, child_count=?, char_count=?,
                       time_start=?, time_end=?, version=version+1, generated_at=?, updated_at=? WHERE id=?""",
                (summary, facts, len(children), chars, start, end, now, now, cl["id"]),
            )
    domains = db.execute("SELECT id, domain, title FROM memory_nodes WHERE kind='domain'").fetchall()
    for dom in domains:
        children = db.execute(
            """SELECT id, title, summary, time_start, time_end, char_count, child_count
               FROM memory_nodes WHERE kind='cluster' AND parent_id=? ORDER BY month DESC""",
            (dom["id"],),
        ).fetchall()
        if not children:
            db.execute("DELETE FROM memory_nodes WHERE id=?", (dom["id"],))
            continue
        parts = []
        for ch in children:
            parts.append(f"{ch['title']}：{clip(ch['summary'], 150)}")
        start = min((c["time_start"] for c in children if c["time_start"]), default=None)
        end = max((c["time_end"] for c in children if c["time_end"]), default=None)
        leaves = sum((c["child_count"] or 0) for c in children)
        summary = (
            f"{len(children)} 个主题簇 / {leaves} 个片段，覆盖 {fmt_ts(start)}–{fmt_ts(end)}。"
            + " ｜ ".join(parts)
        )[:1700]
        facts = "；".join(clip(c["title"], 40) for c in children[:16])[:900]
        chars = sum((c["char_count"] or 0) for c in children)
        old = db.execute(
            "SELECT summary, key_facts, child_count, char_count, time_start, time_end FROM memory_nodes WHERE id=?",
            (dom["id"],),
        ).fetchone()
        sig = (old["summary"], old["key_facts"], old["child_count"],
               old["char_count"], old["time_start"], old["time_end"])
        if sig != (summary, facts, len(children), chars, start, end):
            db.execute(
                """UPDATE memory_nodes SET summary=?, key_facts=?, child_count=?, char_count=?,
                       time_start=?, time_end=?, version=version+1, generated_at=?, updated_at=? WHERE id=?""",
                (summary, facts, len(children), chars, start, end, now, now, dom["id"]),
            )


def build(db=None, db_path=DB, now=None):
    """Incremental tree build.  Opens its own connection when db is None."""
    own = db is None
    db = open_db(Path(db_path)) if own else db
    if own:
        db.row_factory = sqlite3.Row
    ensure_leaf_summary_table(db)
    now = time.time() if now is None else now
    stats = {"conversations": 0, "conversations_rebuilt": 0, "leaves_inserted": 0, "leaves_deleted": 0,
             "domains": 0, "clusters": 0, "leaves": 0}
    convs = db.execute(
        """SELECT c.id, c.source, c.title, c.created_at, c.updated_at, c.content_hash, c.msg_count, c.char_count,
                  d.summary, d.decisions, d.entities, d.tags, d.updated_at AS digest_updated_at,
                  d.distill_mode, d.source_hash
           FROM conversations c LEFT JOIN l2_digests d ON d.conversation_id = c.id
           ORDER BY c.updated_at"""
    ).fetchall()
    stats["conversations"] = len(convs)
    domain_ids, cluster_ids = {}, {}
    current_conv_ids = set()
    for c in convs:
        cid = c["id"]
        current_conv_ids.add(cid)
        l2 = c if c["distill_mode"] else None
        domain, _ = classify_domain(c["title"], (c["summary"] if l2 else "") or "",
                                    (c["tags"] if l2 else "") or "", (c["entities"] if l2 else "") or "")
        month = month_of(c["updated_at"] or c["created_at"])
        sig = _conversation_signature(c, l2, domain, month)
        mcols = {r[1] for r in db.execute("pragma table_info(messages)")}
        prov_col = "coalesce(provenance,'') provenance" if "provenance" in mcols else "'' provenance"
        msgs = db.execute(
            "SELECT id, seq, role, body, created_at, " + prov_col + " FROM messages WHERE conversation_id=? ORDER BY seq, id",
            (cid,),
        ).fetchall()
        if not msgs:
            continue
        if c["source"] == "claude-code":
            # Force only CC leaves to refresh when verified authorship changes.
            prov_sig = json.dumps([[m["id"], m["provenance"]] for m in msgs], separators=(",", ":"))
            sig = hashlib.sha256((sig + "|cc-provenance-v1|" + prov_sig).encode()).hexdigest()
        existing = db.execute(
            "SELECT id, source_hash FROM memory_nodes WHERE kind='leaf' AND source_conv_id=?", (cid,)
        ).fetchall()
        if existing and all(r["source_hash"] == sig for r in existing):
            continue
        # Replace this conversation's leaves only.
        for r in existing:
            db.execute("DELETE FROM memory_nodes WHERE id=?", (r["id"],))
            stats["leaves_deleted"] += 1
        if domain not in domain_ids:
            domain_ids[domain] = ensure_domain(db, domain, now)
        if (domain, month) not in cluster_ids:
            cluster_ids[(domain, month)] = ensure_cluster(db, domain, month, domain_ids[domain], now)
        cluster_id = cluster_ids[(domain, month)]
        total_chars = sum(len(m["body"] or "") for m in msgs)
        if total_chars <= SHORT_CONV_CHARS:
            chunks = [msgs]
        else:
            chunks = split_chunks(msgs)
        n_chunks = len(chunks)
        for idx, chunk in enumerate(chunks, 1):
            if total_chars <= SHORT_CONV_CHARS and l2 and (c["summary"] or "").strip():
                summary = (c["summary"] or "").strip()
                summary_mode = "l2_llm" if c["distill_mode"] == "llm" else "l2_rule"
                facts = ((c["decisions"] or "") + "；" + (c["tags"] or "")).strip("；")[:800]
                title = clip(c["title"] or "会话", 80)
            else:
                chunk_hash = chunk_content_hash(chunk)
                llm_row = db.execute(
                    """SELECT summary, key_facts FROM memory_leaf_summaries
                       WHERE source_conv_id=? AND source_seq_start=? AND source_seq_end=?
                         AND chunk_hash=? AND status='ready'""",
                    (cid, chunk[0]["seq"], chunk[-1]["seq"], chunk_hash),
                ).fetchone()
                mode = "l2_llm" if l2 and c["distill_mode"] == "llm" else "l2_rule" if l2 else "extractive"
                default_facts = f"seq {chunk[0]['seq']}–{chunk[-1]['seq']} · {len(chunk)} 条 · {sum(len(m['body'] or '') for m in chunk)} 字"[:800]
                if llm_row and (llm_row["summary"] or "").strip():
                    summary = llm_row["summary"].strip()
                    summary_mode = "chunk_llm"
                    facts = (llm_row["key_facts"] or "").strip()[:800] or default_facts
                else:
                    summary = extractive_summary(chunk, source=c["source"])
                    summary_mode = "chunk_extractive" if n_chunks > 1 else mode
                    facts = default_facts
                title = clip(c["title"] or "会话", 72) + (f" · 片段{idx}/{n_chunks}" if n_chunks > 1 else "")
            if c["source"] == "claude-code":
                from memory_hub.core import provenance as _prov
                note = _prov.label_suffix(db, cid, "claude-code")
                if note and note not in summary:
                    summary = (note + " " + summary)[:1900]
                    facts = ("历史任务/摘要，不能作为本人事实；" + facts)[:800]
            t_start = min((m["created_at"] for m in chunk if m["created_at"]), default=None)
            t_end = max((m["created_at"] for m in chunk if m["created_at"]), default=None)
            db.execute(
                """INSERT INTO memory_nodes
                   (parent_id, level, kind, domain, month, title, summary, key_facts, source_conv_id,
                    source_seq_start, source_seq_end, source_row_start, source_row_end, time_start, time_end,
                    child_count, char_count, source_hash, summary_mode, status, version, generated_at, updated_at)
                   VALUES (?, 2, 'leaf', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 'ready', 1, ?, ?)""",
                (cluster_id, domain, month, title, summary, facts, cid,
                 chunk[0]["seq"], chunk[-1]["seq"], chunk[0]["id"], chunk[-1]["id"], t_start, t_end,
                 sum(len(m["body"] or "") for m in chunk), sig, summary_mode, now, now),
            )
            stats["leaves_inserted"] += 1
        stats["conversations_rebuilt"] += 1
    # Remove leaves for conversations that no longer exist.
    if current_conv_ids:
        placeholders = ",".join("?" * len(current_conv_ids))
        stale = db.execute(
            f"SELECT id FROM memory_nodes WHERE kind='leaf' AND source_conv_id NOT IN ({placeholders})",
            tuple(current_conv_ids),
        ).fetchall()
    else:
        stale = db.execute("SELECT id FROM memory_nodes WHERE kind='leaf'").fetchall()
    for r in stale:
        db.execute("DELETE FROM memory_nodes WHERE id=?", (r["id"],))
        stats["leaves_deleted"] += 1
    recompute_groups(db, now)
    stats["leaves"] = db.execute("SELECT COUNT(*) FROM memory_nodes WHERE kind='leaf'").fetchone()[0]
    stats["clusters"] = db.execute("SELECT COUNT(*) FROM memory_nodes WHERE kind='cluster'").fetchone()[0]
    stats["domains"] = db.execute("SELECT COUNT(*) FROM memory_nodes WHERE kind='domain'").fetchone()[0]
    if own:
        db.commit()
        db.close()
    return stats


def _score_texts(fields, terms):
    score = 0
    for text, weight in fields:
        low = (text or "").lower()
        for t in terms:
            if t in low:
                score += weight * len(t)
    return score


def _node_dict(r):
    return {
        "id": r["id"], "parent_id": r["parent_id"], "level": r["level"], "kind": r["kind"],
        "domain": r["domain"], "month": r["month"], "title": r["title"], "summary": r["summary"],
        "key_facts": r["key_facts"], "time_start": fmt_ts(r["time_start"]), "time_end": fmt_ts(r["time_end"]),
        "child_count": r["child_count"], "char_count": r["char_count"], "summary_mode": r["summary_mode"],
        "status": r["status"], "source_conv_id": r["source_conv_id"],
        "source_seq_start": r["source_seq_start"], "source_seq_end": r["source_seq_end"],
        "source_row_start": r["source_row_start"], "source_row_end": r["source_row_end"],
    }


def tree_search(db, query, limit=8):
    terms = query_terms(query)
    if not terms:
        return []
    clusters = db.execute(
        "SELECT * FROM memory_nodes WHERE kind='cluster' ORDER BY time_end DESC"
    ).fetchall()
    cscored = []
    for r in clusters:
        sc = _score_texts([(r["title"], 4), (r["key_facts"], 2), (r["summary"], 3)], terms)
        if sc > 0:
            cscored.append((sc, r))
    cscored.sort(key=lambda x: (-x[0], -(x[1]["time_end"] or 0)))
    chosen = [x[1] for x in cscored[:3]]
    cluster_map = {r["id"]: r for r in clusters}
    leaves = []
    if chosen:
        placeholders = ",".join("?" * len(chosen))
        leaves = db.execute(
            f"SELECT * FROM memory_nodes WHERE kind='leaf' AND parent_id IN ({placeholders})",
            tuple(r["id"] for r in chosen),
        ).fetchall()
    scored = []
    for r in leaves:
        sc = _score_texts([(r["title"], 4), (r["key_facts"], 2), (r["summary"], 3)], terms)
        if sc > 0:
            scored.append((sc, r))
    if not scored:
        # Rare detail may not survive cluster summaries; fall back to all leaves.
        for r in db.execute("SELECT * FROM memory_nodes WHERE kind='leaf'").fetchall():
            sc = _score_texts([(r["title"], 4), (r["key_facts"], 2), (r["summary"], 3)], terms)
            if sc > 0:
                scored.append((sc, r))
    scored.sort(key=lambda x: (-x[0], -(x[1]["time_end"] or 0)))
    out = []
    for sc, r in scored[:limit]:
        cl = cluster_map.get(r["parent_id"])
        d = _node_dict(r)
        d["score"] = sc
        d["path"] = f"{DOMAIN_LABELS.get(r['domain'], r['domain'])} > {r['month']} > {r['title']}"
        d["cluster_id"] = r["parent_id"]
        d["cluster_title"] = cl["title"] if cl else ""
        out.append(d)
    return out


def tree_overview(db):
    result = []
    for d in db.execute("SELECT * FROM memory_nodes WHERE kind='domain' ORDER BY child_count DESC, domain").fetchall():
        dct = _node_dict(d)
        dct["clusters"] = [
            {"id": c["id"], "month": c["month"], "title": c["title"], "child_count": c["child_count"],
             "summary": clip(c["summary"], 220)}
            for c in db.execute(
                "SELECT id, month, title, child_count, summary FROM memory_nodes WHERE kind='cluster' AND parent_id=? ORDER BY month DESC",
                (d["id"],),
            ).fetchall()
        ]
        result.append(dct)
    return result


def node_detail(db, node_id, child_limit=40):
    node = db.execute("SELECT * FROM memory_nodes WHERE id=?", (node_id,)).fetchone()
    if not node:
        return None
    out = _node_dict(node)
    if node["level"] < 2:
        children = db.execute(
            "SELECT * FROM memory_nodes WHERE parent_id=? ORDER BY time_end DESC, id LIMIT ?",
            (node_id, child_limit),
        ).fetchall()
        out["children"] = [_node_dict(c) for c in children]
    return out


def main():
    parser = argparse.ArgumentParser(description="Memory Hub pyramid builder/navigator")
    parser.add_argument("--db", type=Path, default=DB)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build")
    sub.add_parser("stats")
    sub.add_parser("overview")
    p_search = sub.add_parser("search")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=8)
    p_node = sub.add_parser("node")
    p_node.add_argument("node_id", type=int)
    args = parser.parse_args()
    db_path = Path(args.db)
    with closing(open_db(db_path)) as db:
        if args.cmd == "build":
            print(json.dumps(build(db, db_path), ensure_ascii=False))
            db.commit()
        elif args.cmd == "stats":
            print(json.dumps({
                "nodes": db.execute("SELECT COUNT(*) FROM memory_nodes").fetchone()[0],
                "domains": db.execute("SELECT COUNT(*) FROM memory_nodes WHERE kind='domain'").fetchone()[0],
                "clusters": db.execute("SELECT COUNT(*) FROM memory_nodes WHERE kind='cluster'").fetchone()[0],
                "leaves": db.execute("SELECT COUNT(*) FROM memory_nodes WHERE kind='leaf'").fetchone()[0],
                "by_mode": [tuple(r) for r in db.execute("SELECT summary_mode, COUNT(*) FROM memory_nodes WHERE kind='leaf' GROUP BY 1")],
            }, ensure_ascii=False))
        elif args.cmd == "overview":
            print(json.dumps(tree_overview(db), ensure_ascii=False, indent=2))
        elif args.cmd == "search":
            print(json.dumps(tree_search(db, args.query, args.limit), ensure_ascii=False, indent=2))
        elif args.cmd == "node":
            print(json.dumps(node_detail(db, args.node_id), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
