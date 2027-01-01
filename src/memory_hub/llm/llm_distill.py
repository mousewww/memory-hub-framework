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
from memory_hub.llm import hub_llm as _facade

"""L2/L1/L0 distillation orchestration."""

def _segment_notes(llm, head, seg, i, total, timeout=600, depth=0):
    """Distill one contiguous segment into notes; split it in half if the model fails.

    Timeout / context-limit / persistent non-JSON answers trigger a recursive split
    (up to depth 2, content fully preserved) instead of dropping or retrying the same
    oversized prompt forever.
    """
    prompt = head + f"对话原文连续分段 {i}/{total}（无重叠、无省略）:\n" + seg
    try:
        obj = _facade._call_json_retry(llm, _facade.L2_SEG_SYSTEM, prompt, max_tokens=6000, timeout=timeout, attempts=2)
        notes = obj.get("notes") if isinstance(obj, dict) else obj
        if not isinstance(notes, list):
            raise ValueError(f"segment {i} notes missing")
        return [x for x in (_facade._clean_note(n) for n in notes) if x]
    except (_facade.ContextLimitError, _facade.ModelTimeoutError, ValueError):
        if depth >= 2 or len(seg) < 6000:
            raise
        parts = _facade._split_two(seg)
        if len(parts) < 2:
            raise
        out = []
        for pi, part in enumerate(parts, 1):
            out.extend(_segment_notes(llm, head, part, f"{i}.{pi}", total,
                                      timeout=max(180, min(timeout, 420)), depth=depth + 1))
        if not out:
            raise
        return out

def session_for(conversation_id: str) -> str:
    """Stable session ID per conversation for Go endpoint routing / prompt caching."""
    import uuid

    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"memoryhub:conv:{conversation_id}"))

def _distill_one(c, msgs, llm, db_path=None):
    """Distill one conversation: full text in one call, or contiguous segments + merge.

    Long conversations checkpoint every finished segment in l2_segment_checkpoints
    (keyed by conversation id + segment index + segment content hash), so an
    interrupted/restarted run resumes without redoing finished segments.
    """
    llm = {**llm, "session_id": session_for(c["id"])}
    norm_msgs = [(m[0], m[1], _facade._norm_quote(m[2] or "")) for m in msgs]
    # Insert order: seq, role, body, created_at, is_noise[, provenance]
    clean_msgs = []
    for m in msgs:
        noise = m[4] if len(m) > 4 else 0
        if noise:
            continue
        prov = m[5] if len(m) > 5 else ""
        clean_msgs.append((m[0], m[1], m[2], m[3], prov))
    head = f"来源: {c['source']}\n标题: {c['title']}\n时间: {fmt_ts(c['updated_at'])}\n"
    segs = _facade.transcript_segments(clean_msgs, source=c.get("source", ""))
    if len(segs) <= 1:
        prompt = head + "完整对话原文:\n" + (segs[0] if segs else "")
        try:
            final = _facade._call_json_retry(llm, _facade.L2_FULL_SYSTEM, prompt, max_tokens=3000, timeout=600, attempts=2)
            out, invalid_total = _facade._normalize_l2(final, norm_msgs)
            return out, invalid_total, 1
        except (_facade.ContextLimitError, _facade.ModelTimeoutError, ValueError):
            parts = _facade._split_two(segs[0] if segs else "")
            if len(parts) < 2:
                raise
            segs = parts
    cid = c["id"]
    try:
        ckpt = _facade._ckpt_open(db_path) if db_path else None
    except Exception:
        ckpt = None
    try:
        all_notes = []
        resumed = 0
        for i, seg in enumerate(segs, 1):
            seg_hash = hashlib.sha1(seg.encode("utf-8", "ignore")).hexdigest()[:16]
            notes = _facade._ckpt_load(ckpt, cid, i, len(segs), seg_hash) if ckpt else None
            if notes is not None:
                resumed += 1
            else:
                notes = _segment_notes(llm, head, seg, i, len(segs))
                if ckpt:
                    _facade._ckpt_save(ckpt, cid, i, len(segs), seg_hash, notes, llm.get("model"))
            for n in notes:
                item = dict(n)
                item["segment"] = i
                all_notes.append(item)
            if ckpt and i % 5 == 0:
                print(f"[distill-seg] {cid} {i}/{len(segs)} segments (resumed={resumed})", file=sys.stderr, flush=True)
        if not all_notes:
            raise ValueError("segmented distillation produced no notes")
        # Very long conversations can yield >45k chars of notes; reduce in contiguous groups
        # (still covering every segment) until the final merge prompt is a manageable size.
        rounds = 0
        while len(json.dumps(all_notes, ensure_ascii=False)) > _facade.L2_MERGE_NOTE_LIMIT and rounds < 12:
            groups, cur, size = [], [], 0
            for n in all_notes:
                ns = len(json.dumps(n, ensure_ascii=False))
                if cur and size + ns > _facade.L2_MERGE_NOTE_LIMIT:
                    groups.append(cur)
                    cur, size = [], 0
                cur.append(n)
                size += ns
            if cur:
                groups.append(cur)
            if len(groups) <= 1:
                break
            reduced = []
            for gi, g in enumerate(groups, 1):
                gp = head + f"分段笔记组 {gi}/{len(groups)}（按对话顺序）:\n" + json.dumps(g, ensure_ascii=False)
                obj = _facade._call_json_retry(llm, _facade.L2_GROUP_SYSTEM, gp, max_tokens=2500, timeout=600, attempts=2)
                ns = obj.get("notes") if isinstance(obj, dict) else obj
                if not isinstance(ns, list):
                    raise ValueError(f"notes group {gi} missing")
                for n in ns:
                    item = _facade._clean_note(n)
                    if item:
                        item["segment"] = 0
                        reduced.append(item)
            if not reduced:
                raise ValueError("note reduction produced no notes")
            all_notes = reduced
            rounds += 1
        merge_prompt = head + f"全部分段笔记（共 {len(segs)} 段，{len(all_notes)} 条，按顺序，无省略）:\n" + json.dumps(all_notes, ensure_ascii=False)
        final = _facade._call_json_retry(llm, _facade.L2_MERGE_SYSTEM, merge_prompt, max_tokens=6000, timeout=600, attempts=2)
        out, invalid_total = _facade._normalize_l2(final, norm_msgs)
        if ckpt:
            _facade._ckpt_clear(ckpt, cid)
        return out, invalid_total, len(segs)
    finally:
        if ckpt:
            ckpt.close()

def distill_l2(db: sqlite3.Connection, limit: int = 0, workers: int = 4, only_missing: bool = True,
               llm: dict | None = None, models: list[str] | None = None,
               only_cids: list[str] | None = None, order: str = "recent") -> dict:
    if llm is None:
        llm = _facade.load_llm_env()
    models = [m for m in (models or llm.get("models") or [llm.get("model")]) if m]
    if not models:
        raise RuntimeError("no distillation model configured")
    if llm.get("backend") != "opencode" and not llm.get("key"):
        raise RuntimeError("No LLM API key found in environment or .env")

    cols = {r[1] for r in db.execute("pragma table_info(l2_digests)")}
    if "quotes" not in cols:
        db.execute("alter table l2_digests add column quotes TEXT DEFAULT '[]'")
        db.commit()
    if "prompt_version" not in cols:
        db.execute("alter table l2_digests add column prompt_version TEXT DEFAULT ''")
        db.commit()
    db.execute("create table if not exists l2_distill_attempts(cid text primary key, attempts integer default 0, last_error text, at real)")
    db.commit()

    where = "WHERE (d.distill_mode NOT IN ('llm','skipped') OR d.source_hash <> c.content_hash)" if only_missing else "WHERE 1=1"
    where += " AND coalesce(d.model,'') <> 'manual'"
    if only_missing:
        where += " AND c.id NOT IN (SELECT cid FROM l2_distill_attempts WHERE attempts >= 3)"
    if only_cids:
        marks = ",".join("?" for _ in only_cids)
        where += f" AND c.id IN ({marks})"
    order_sql = "c.msg_count ASC, c.updated_at DESC" if order == "short" else "c.updated_at DESC"
    sql = f"""
        SELECT c.id, c.source, c.title, c.updated_at, c.content_hash, c.msg_count
        FROM conversations c
        LEFT JOIN l2_digests d ON d.conversation_id = c.id
        {where}
        ORDER BY {order_sql}
    """
    if limit > 0:
        sql += f" LIMIT {int(limit)}"
    params = list(only_cids) if only_cids else []
    targets = db.execute(sql, params).fetchall()
    if not targets:
        return {"processed": 0, "failed": 0, "models": models}

    # Preload messages on the main thread (SQLite connection stays on the main thread).
    jobs = []
    for c in targets:
        try:
            msgs = db.execute(
                "SELECT seq, role, body, created_at, coalesce(is_noise,0), coalesce(provenance,'') "
                "FROM messages WHERE conversation_id = ? ORDER BY seq", (c["id"],),
            ).fetchall()
        except sqlite3.OperationalError:
            try:
                msgs = [tuple(m) + ("",) for m in db.execute(
                    "SELECT seq, role, body, created_at, coalesce(is_noise,0) FROM messages "
                    "WHERE conversation_id = ? ORDER BY seq", (c["id"],)).fetchall()]
            except sqlite3.OperationalError:
                msgs = [tuple(m) + (0, "") for m in db.execute(
                    "SELECT seq, role, body, created_at FROM messages WHERE conversation_id = ? ORDER BY seq",
                    (c["id"],),
                ).fetchall()]
        if not msgs:
            continue
        title = c["title"]
        if not title:
            first_user = next((m[2] for m in msgs if m[1] == "user" and m[2]), "")
            title = (first_user or c["id"])[:60]
        cd = {"id": c["id"], "source": c["source"], "title": title,
              "updated_at": c["updated_at"], "content_hash": c["content_hash"]}
        jobs.append((cd, [tuple(m[:6]) if len(m) > 5 else tuple(m[:5]) + ("",) for m in msgs]))

    try:
        db_path = db.execute("pragma database_list").fetchone()[2]
    except Exception:
        db_path = None

    tier_low = list(llm.get("tier_low_models") or [])
    tier_chars = int(llm.get("tier_short_chars", 3000))
    tier_msgs = int(llm.get("tier_short_msgs", 12))

    def work(idx_item):
        idx, (c, msgs) = idx_item
        total_chars = sum(len((m[2] or "")) for m in msgs)
        if tier_low and total_chars <= tier_chars and len(msgs) <= tier_msgs:
            # short/simple conversations: cheap low-reasoning tier, same provider family
            model = tier_low[idx % len(tier_low)]
            fallbacks = list(dict.fromkeys(
                [m for m in tier_low if m != model] + models + list(llm.get("fallback_models") or [])))
        else:
            model = models[idx % len(models)]
            fallbacks = list(dict.fromkeys(
                [m for m in models if m != model] + list(llm.get("fallback_models") or [])))
        wllm = dict(llm)
        wllm["model"] = model
        wllm["fallback_models"] = fallbacks
        _facade.reset_models_used()
        out, invalid, segs = _distill_one(c, msgs, wllm, db_path=db_path)
        used = _facade.models_used()
        used_model = "+".join(used) if used else model
        return c, out, invalid, segs, used_model

    ok = failed = invalid_total = seg_jobs = 0
    errors = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(work, (i, j)): j[0]["id"] for i, j in enumerate(jobs)}
        for fut in concurrent.futures.as_completed(futs):
            cid = futs[fut]
            try:
                c, out, invalid, segs, model = fut.result()
                db.execute(
                    """INSERT INTO l2_digests (conversation_id, source, title, summary, decisions, entities, tags,
                                               updated_at, source_hash, distill_mode, model, quotes, prompt_version)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'llm', ?, ?, ?)
                       ON CONFLICT(conversation_id) DO UPDATE SET
                         title = excluded.title,
                         summary = excluded.summary,
                         decisions = excluded.decisions,
                         entities = excluded.entities,
                         tags = excluded.tags,
                         prompt_version = excluded.prompt_version,
                         updated_at = excluded.updated_at,
                         source_hash = excluded.source_hash,
                         distill_mode = 'llm',
                         model = excluded.model,
                         quotes = excluded.quotes""",
                    (c["id"], c["source"], out["title"] or c["title"], out["summary"], out["decisions"],
                     out["entities"], out["tags"], c["updated_at"], c["content_hash"], model,
                     json.dumps(out["quotes"], ensure_ascii=False), _facade.L2_PROMPT_VERSION),
                )
                ok += 1
                invalid_total += invalid
                if segs > 1:
                    seg_jobs += 1
                db.execute("delete from l2_distill_attempts where cid=?", (c["id"],))
                db.commit()
                if ok % 10 == 0:
                    print(f"[distill-l2] {ok}/{len(jobs)} done (failed={failed}, segmented={seg_jobs})", file=sys.stderr, flush=True)
            except Exception as e:
                failed += 1
                err = str(e)[:300]
                if len(errors) < 10:
                    errors.append(err)
                try:
                    db.execute(
                        "insert into l2_distill_attempts(cid,attempts,last_error,at) values(?,1,?,?) "
                        "on conflict(cid) do update set attempts=attempts+1, last_error=excluded.last_error, at=excluded.at",
                        (cid, err, time.time()),
                    )
                except sqlite3.Error:
                    pass
                try:
                    _facade.L2_FAIL_LOG.parent.mkdir(parents=True, exist_ok=True)
                    with _facade.L2_FAIL_LOG.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "cid": cid, "error": err}, ensure_ascii=False) + "\n")
                except OSError:
                    pass
    db.commit()
    return {"total_queued": len(jobs), "processed": ok, "failed": failed, "models": models,
            "segmented": seg_jobs, "invalid_quotes_dropped": invalid_total, "sample_errors": errors}

def _safe_l1_batch(llm: dict, lines: list[str], depth: int = 0, max_tokens: int = 900) -> list[dict]:
    """Call LLM on a batch of L2 lines; if contentFilter(1301) triggers, bisect to skip offending lines."""
    if not lines:
        return []
    block = "\n".join(lines)[:8000]
    try:
        raw = _facade.call_llm(llm, _facade.L1_SYSTEM, f"以下是用户的 L2 会话摘要（请输出 2~4 个主题 JSON 数组）：\n{block}", max_tokens=max_tokens, timeout=35)
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
            raw = re.sub(r"\n?```$", "", raw).strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            m = re.search(r"\[[\s\S]*\]", raw)
            try:
                data = json.loads(m.group(0)) if m else []
            except json.JSONDecodeError:
                data = []
        return data if isinstance(data, list) else []
    except RuntimeError as e:
        if "1301" in str(e) and len(lines) > 2 and depth < 3:
            mid = len(lines) // 2
            return _safe_l1_batch(llm, lines[:mid], depth + 1) + _safe_l1_batch(llm, lines[mid:], depth + 1)
        print(f"[l1-skip] batch len={len(lines)} err={str(e)[:120]}", file=sys.stderr, flush=True)
        return []

def distill_l1_l0(db: sqlite3.Connection) -> dict:
    llm = _facade.load_llm_env()
    if not llm["key"]:
        raise RuntimeError("No LLM API key found")

    rows = db.execute(
        """SELECT conversation_id, source, title, summary, decisions, tags, updated_at
           FROM l2_digests
           WHERE distill_mode = 'llm' AND length(summary) > 15
           ORDER BY updated_at DESC LIMIT 100"""
    ).fetchall()
    lines = []
    for r in rows:
        lines.append(
            f"- id={r['conversation_id']} | [{r['tags']}] {r['title'][:30]}: {r['summary'][:100]}"
            + (f" (决策: {r['decisions'][:60]})" if r["decisions"] else "")
        )

    batches = [lines[i : i + 20] for i in range(0, len(lines), 20)]
    raw_topics = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        for res in pool.map(lambda b: _safe_l1_batch(llm, b), batches):
            raw_topics.extend(res)

    merged_input = "\n".join(
        f"- {t.get('id')}: {t.get('title')} ({t.get('category')}) | {t.get('summary')} | {t.get('key_facts')} | convs={t.get('source_conv_ids', [])[:4]}"
        for t in raw_topics
    )[:10000]
    print(f"[distill-l1] merging {len(raw_topics)} candidate topics...", file=sys.stderr, flush=True)
    topics = _safe_l1_batch(
        llm,
        [f"请将以下候选主题去重合并为 8~12 个最核心的 L1 主题知识卡：\n{merged_input}"],
        max_tokens=2500,
    ) or raw_topics[:12]

    now = time.time()
    saved_topics = 0
    for t in topics:
        tid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(t.get("id", f"topic_{saved_topics}")))[:48]
        db.execute(
            """INSERT INTO l1_topics (id, title, category, summary, key_facts, source_conv_ids, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 title = excluded.title,
                 category = excluded.category,
                 summary = excluded.summary,
                 key_facts = excluded.key_facts,
                 source_conv_ids = excluded.source_conv_ids,
                 updated_at = excluded.updated_at""",
            (
                tid,
                str(t.get("title", tid))[:40],
                str(t.get("category", "general"))[:20],
                str(t.get("summary", ""))[:400],
                str(t.get("key_facts", ""))[:400],
                json.dumps(t.get("source_conv_ids", [])[:10], ensure_ascii=False),
                now,
            ),
        )
        saved_topics += 1

    # Synthesize compact L0 core profile fusing legacy cloud USER.md/MEMORY.md + L1 topics
    legacy = db.execute(
        "SELECT key, content FROM l0_profile WHERE key IN ('legacy_cloud_user', 'legacy_cloud_memory')"
    ).fetchall()
    legacy_text = "\n\n".join(f"### {r['key']}\n{r['content'][:2200]}" for r in legacy)
    l1_text = "\n".join(f"- {t.get('title')}: {t.get('summary')} {t.get('key_facts')}" for t in topics)

    l0_sys = (
        "你是个人长期画像整理师。融合用户的历史画像文件与最新跨平台主题摘要，输出一份极精炼、可直接注入 AI 上下文的 L0 长期画像（中文 Markdown，总字数严格控制在 700~950 字以内）。"
        "分 4 个小节：1) 基本画像与关注领域 2) 进行中的核心项目与资产 3) 沟通与工作偏好 4) 重要约束与原则。不要编造未出现的事实。"
        "只把稳定画像写进来；投资风格、职业/项目方向、关系目标等易变观点必须标注「截至日期」并提示时效，"
        "不要用「永远/从不/只做」等绝对化措辞，也不要把某次强烈情绪当成长期立场。"
    )
    try:
        core_profile = _facade.call_llm(
            llm,
            l0_sys,
            f"历史画像材料：\n{legacy_text}\n\n最新主题卡：\n{l1_text}",
            max_tokens=1200,
            timeout=60,
        )
    except RuntimeError:
        # Fallback: synthesize from L1 topics only if legacy text hits filter
        core_profile = _facade.call_llm(llm, l0_sys, f"最新主题卡：\n{l1_text}", max_tokens=1200, timeout=60)

    from memory_hub.core.hub_core import save_l0_profile
    save_l0_profile(
        db, "core_profile", core_profile, category="profile", source=llm["model"],
        change_reason="由 L1 主题卡与历史画像自动重新综合生成 L0 长期画像",
        change_type="auto_regen", updated_at=now, commit=False,
    )
    db.commit()
    return {"l1_topics": saved_topics, "l0_chars": len(core_profile), "model": llm["model"]}
