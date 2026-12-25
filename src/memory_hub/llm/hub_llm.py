#!/usr/bin/env python3
"""LLM distillation over an OpenAI-compatible API, plus the zero-cost rule digest."""
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from memory_hub import hub_config
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from memory_hub.core.hub_core import LOCAL_TZ, fmt_ts
from memory_hub.core import hub_errors

# -------------------- Zero-Cost Rule Digest --------------------

def build_rule_digest(db: sqlite3.Connection) -> int:
    rows = db.execute(
        """SELECT c.id, c.source, c.title, c.updated_at, c.content_hash
           FROM conversations c
           LEFT JOIN l2_digests d ON d.conversation_id = c.id
           WHERE d.conversation_id IS NULL OR d.source_hash <> c.content_hash"""
    ).fetchall()
    count = 0
    for c in rows:
        msgs = db.execute(
            "SELECT role, body FROM messages WHERE conversation_id = ? ORDER BY seq",
            (c["id"],),
        ).fetchall()
        user_msgs = [m["body"].strip().replace("\n", " ") for m in msgs if m["role"] == "user" and m["body"].strip()]
        asst_msgs = [m["body"].strip().replace("\n", " ") for m in msgs if m["role"] == "assistant" and m["body"].strip()]
        first_u = user_msgs[0][:140] if user_msgs else ""
        last_u = user_msgs[-1][:100] if len(user_msgs) > 1 else ""
        last_a = asst_msgs[-1][:140] if asst_msgs else ""
        parts = []
        if first_u:
            parts.append(f"起意: {first_u}")
        if last_u and last_u != first_u:
            parts.append(f"后续: {last_u}")
        if last_a:
            parts.append(f"结论片段: {last_a}")
        summary = " | ".join(parts)[:320]
        # Extract simple entities: capitalized terms, file paths, domains, Chinese bracketed terms
        blob = " ".join(user_msgs[:3])[:1000]
        entities = sorted(set(re.findall(r"[A-Za-z][A-Za-z0-9_.-]{2,24}|「[^」]{2,14}」", blob)))[:10]
        db.execute(
            """INSERT INTO l2_digests (conversation_id, source, title, summary, decisions, entities, tags, updated_at, source_hash, distill_mode, model)
               VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, 'rule', 'rule-v1')
               ON CONFLICT(conversation_id) DO UPDATE SET
                 title = excluded.title,
                 summary = CASE WHEN l2_digests.distill_mode = 'llm' THEN l2_digests.summary ELSE excluded.summary END,
                 entities = CASE WHEN l2_digests.distill_mode = 'llm' THEN l2_digests.entities ELSE excluded.entities END,
                 updated_at = CASE WHEN l2_digests.distill_mode = 'llm'
                     AND l2_digests.source_hash <> excluded.source_hash
                     THEN l2_digests.updated_at ELSE excluded.updated_at END,
                 source_hash = CASE WHEN l2_digests.distill_mode = 'llm'
                     AND l2_digests.source_hash <> excluded.source_hash
                     THEN l2_digests.source_hash ELSE excluded.source_hash END,
                 distill_mode = CASE WHEN l2_digests.distill_mode = 'llm' THEN 'llm' ELSE 'rule' END""",
            (c["id"], c["source"], c["title"], summary, ", ".join(entities), c["source"], c["updated_at"], c["content_hash"]),
        )
        count += 1
    return count


# -------------------- LLM Distillation (OpenAI-Compatible) --------------------

def load_llm_env() -> dict:
    """Resolve LLM settings from env or optional .env files (no hardcoded paths)."""
    from memory_hub import hub_config

    env_file = hub_config.ENV_FILE
    file_vars = {}
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            file_vars[k.strip()] = v.strip().strip('"').strip("'")

    base = hub_config.LLM_BASE or file_vars.get("OPC_LLM_BASE", "")
    key = hub_config.LLM_KEY or file_vars.get("OPC_LLM_KEY", "")
    model = hub_config.LLM_MODEL or file_vars.get("OPC_LLM_MODEL", "")

    if not key and hub_config.LLM_ENV.exists():
        for line in hub_config.LLM_ENV.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                file_vars[k.strip()] = v.strip().strip('"').strip("'")
        key = file_vars.get("MEMORY_LLM_KEY", "")
        if key:
            base = file_vars.get("MEMORY_LLM_BASE", base)
            model = file_vars.get("MEMORY_LLM_MODEL", model)

    return {"base": base.rstrip("/"), "key": key, "model": model}

class ModelTimeoutError(RuntimeError):
    """Single opencode call exceeded its timeout."""


class ContextLimitError(RuntimeError):
    """Model rejected the prompt as too long."""


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_FREE_LIMIT_COOLDOWN = hub_config.FREE_LIMIT_COOLDOWN_S
_free_down_until = 0.0
_tls = threading.local()


def reset_models_used():
    _tls.models_used = []


def models_used():
    return list(getattr(_tls, "models_used", None) or [])


def _quota_error(text: str) -> bool:
    t = (text or "").lower()
    return "free usage limit" in t or "usage limit reached" in t or "quota exceeded" in t


def run_opencode(model: str, prompt: str, timeout: int = 600, attempts: int = 3,
                 fallbacks: list[str] | None = None) -> str:
    """Run `opencode run` with the prompt on stdin (avoids argv/ARG_MAX limits).

    Tries `model` first and falls back to approved fallback models when a
    free-tier model reports its usage limit. The free model is re-probed after
    a short cooldown, so it is used again automatically once quota resets.
    """
    global _free_down_until
    from memory_hub.llm.llm_session import current_host

    host = current_host()
    cands = []
    for m in [model] + list(fallbacks or []):
        if m and m not in cands:
            cands.append(m)
    if (hub_config.FREE_TIER_PREFIX and len(cands) > 1
            and cands[0].startswith(hub_config.FREE_TIER_PREFIX) and time.time() < _free_down_until):
        cands = [m for m in cands if not m.startswith(hub_config.FREE_TIER_PREFIX)] + [m for m in cands if m.startswith(hub_config.FREE_TIER_PREFIX)]
    last = None
    for ci, m in enumerate(cands):
        is_last = ci == len(cands) - 1
        timed_out = False
        for i in range(attempts):
            host.touch()
            run_env = os.environ.copy()
            run_env.update(host.env)
            try:
                opencode_bin = shutil.which("opencode") or "opencode"
                proc = subprocess.run(
                    [opencode_bin, "run", "-m", m, "--agent", hub_config.DISTILL_AGENT]
                    + (["--archived"] if hub_config.DISTILL_ARCHIVED else [])
                    + list(host.extra_args),
                    input=prompt, capture_output=True, text=True, timeout=timeout,
                    env=run_env,
                )
            except subprocess.TimeoutExpired:
                last = ModelTimeoutError(f"opencode timeout after {timeout}s (model={m})")
                timed_out = True
                break
            out = _ANSI.sub("", proc.stdout or "")
            if proc.returncode == 0:
                used = getattr(_tls, "models_used", None)
                if used is None:
                    used = _tls.models_used = []
                if m not in used:
                    used.append(m)
                return out
            err = (proc.stderr or out or f"exit={proc.returncode}")[-500:]
            last = RuntimeError(err)
            if _quota_error(err):
                if hub_config.FREE_TIER_PREFIX and m.startswith(hub_config.FREE_TIER_PREFIX):
                    _free_down_until = time.time() + _FREE_LIMIT_COOLDOWN
                break
            time.sleep(1.5 * (i + 1))
        if timed_out:
            break  # do not burn another full timeout on a hung call; caller may split the prompt
    raise last or RuntimeError("opencode failed")


_run_opencode = run_opencode


def pipeline_llm(model: str | None = None, fallbacks: list[str] | None = None) -> dict:
    """Build the llm config used by L2/event pipelines (opencode CLI or direct API)."""
    cfg = hub_config
    if cfg.LLM_BACKEND == "api" and cfg.LLM_KEY:
        import uuid

        sid = cfg.LLM_SESSION_ID or str(uuid.uuid5(uuid.NAMESPACE_URL, "memoryhub:batch"))
        return {
            "backend": "api",
            "base": cfg.LLM_BASE,
            "key": cfg.LLM_KEY,
            "model": model or cfg.LLM_MODEL or cfg.MODEL_PRIMARY,
            "fallback_models": list(fallbacks or []),
            "session_id": sid,
        }
    env_llm = load_llm_env()
    return {
        "backend": "opencode",
        "model": model or cfg.MODEL_PRIMARY or env_llm.get("model", ""),
        "models": [model or cfg.MODEL_PRIMARY] if (model or cfg.MODEL_PRIMARY) else [],
        "fallback_models": list(fallbacks or ([cfg.MODEL_FALLBACK] if cfg.MODEL_FALLBACK else [])),
        "key": "opencode-cli",
    }


def call_llm(llm: dict, system_prompt: str, user_prompt: str, max_tokens: int = 500, timeout: int = 35) -> str:
    if llm.get("backend") == "opencode":
        # The CLI has no separate system-prompt flag; concatenate system + user.
        return run_opencode(llm["model"], system_prompt + "\n\n" + user_prompt,
                            timeout=max(timeout, 600), fallbacks=llm.get("fallback_models"))
    if not llm.get("base"):
        raise RuntimeError("MEMORY_LLM_BASE is not configured; set your own OpenAI-compatible endpoint (e.g. local Ollama)")

    role = str(llm.get("role") or "default")
    prompt_chars = len(system_prompt) + len(user_prompt)
    from memory_hub.llm import budget

    try:
        from contextlib import closing
        from memory_hub.core.hub_core import open_db

        with closing(open_db(hub_config.DB_PATH)) as bdb:
            if not budget.allow(bdb, role):
                raise RuntimeError(f"LLM daily budget exceeded for role '{role}'")
    except RuntimeError:
        raise
    except Exception as e:
        hub_errors.warn("llm.budget_check", e)

    url = f"{llm['base'].rstrip('/')}/chat/completions"
    models = [llm["model"]] + [m for m in (llm.get("fallback_models") or []) if m and m != llm["model"]]
    payload = {
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {llm['key']}",
        "User-Agent": "MemoryHubFramework/0.1",
        "Accept": "application/json",
    }
    if llm.get("session_id"):
        headers["x-opencode-session"] = str(llm["session_id"])
    last_err = None
    for mi, model in enumerate(models):
        payload["model"] = model
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                ch = (body.get("choices") or [{}])[0]
                msg = ch.get("message") or {}
                out = (msg.get("content") or "").strip()
                # Some models spend the entire max_tokens budget on reasoning and
                # return empty content (finish_reason='length'). Retry once with a
                # larger budget so the JSON body can actually be emitted.
                if not out and (msg.get("reasoning_content") or ch.get("finish_reason") == "length"):
                    payload["max_tokens"] = min(max(int(max_tokens) * 3, 6000), 16000)
                    data = json.dumps(payload).encode("utf-8")
                    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
                    with urllib.request.urlopen(req, timeout=timeout) as resp2:
                        body = json.loads(resp2.read().decode("utf-8"))
                    ch = (body.get("choices") or [{}])[0]
                    out = ((ch.get("message") or {}).get("content") or "").strip()
                    if not out:
                        raise RuntimeError("model returned empty content (reasoning consumed token budget)")
                try:
                    from contextlib import closing
                    from memory_hub.core.hub_core import open_db

                    with closing(open_db(hub_config.DB_PATH)) as bdb:
                        budget.record(bdb, role, model, prompt_chars)
                except Exception as e:
                    hub_errors.warn("llm.budget_record", e)
                return out
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}: {e.read().decode('utf-8', errors='ignore')[:200]}"
                if e.code in (429, 500, 502, 503, 504):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if e.code in (402, 403) and mi < len(models) - 1:
                    break  # quota/entitlement: try next model
                raise RuntimeError(last_err)
            except Exception as e:
                last_err = str(e)
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"LLM failed after retries/fallbacks: {last_err}")


def extract_json_obj(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", raw)
        if m:
            return json.loads(m.group(0))
        raise


def build_conv_excerpt(msgs: list[tuple[str, str]], max_chars: int = 3600) -> str:
    """Compact conversation excerpt prioritizing user intent and final assistant conclusions."""
    if not msgs:
        return ""
    picked = []
    if len(msgs) <= 12:
        picked = msgs
    else:
        # Sample across the WHOLE conversation: head, evenly spaced middle, tail.
        head, tail, slots = 2, 3, 6
        picked = msgs[:head]
        middle = msgs[head:len(msgs) - tail]
        step = max(1, len(middle) / slots)
        picked += [middle[int(i * step)] for i in range(slots) if int(i * step) < len(middle)]
        picked += [("system", f"...(共 {len(msgs)} 条，中间为等距抽样)...")]
        picked += msgs[-tail:]
    lines = []
    budget = max_chars
    per_msg = max(240, max_chars // max(len(picked), 1))
    for role, body in picked:
        t = re.sub(r"\s+", " ", body).strip()
        if len(t) > per_msg:
            t = t[:per_msg] + "..."
        line = f"[{role}] {t}"
        if len(line) > budget:
            line = line[:budget]
        lines.append(line)
        budget -= len(line) + 1
        if budget <= 0:
            break
    return "\n".join(lines)


L2_SYSTEM = (
    "你是个人记忆提炼器。把一段历史对话压缩成高密度的中文 JSON 摘要，便于未来低 Token 检索。"
    "只输出严格合法的 JSON 对象，不要 markdown 代码块，不要任何多余文字。"
    "字段：summary(<=120字，概括用户背景、核心问题和最终结果)、"
    "decisions(<=80字，达成的决定/偏好/待办，没有则空字符串)、"
    "entities(字符串数组，最多6个关键项目/工具/股票/人名/概念)、"
    "tags(字符串数组，最多4个中文主题标签，如 投资、架构、记忆管理、建站、运维、效率)。"
    "涉及偏好、立场、计划时，要写成有时点的表述（如「当时认为」「截至X月」），"
    "不要把一时情绪或阶段状态写成长期事实；区分稳定偏好、当前状态和已作决定。"
)


L2_FULL_SYSTEM = (
    "你是个人记忆提炼器。请阅读完整对话原文，输出严格合法 JSON 对象（不要 markdown，不要任何多余文字）。"
    "目标是给未来低 Token 检索留下高可信、可追溯的记忆；摘要长度由信息量决定，信息多可以长、信息少就短，禁止机械按原文长度扩写。"
    "必须保留：关键事实、用户观点（含时间点与前后变化）、决策及其理由、结果、未完成事项。"
    "严格区分说话人：只把 user 消息的第一人称内容写成用户事实/观点/决定；AI 的分析、建议、预测只写入 ai_analysis 并标明是 AI 的判断，"
    "不得写成用户的决定或事实；用户消息里转发/复述的 AI 或他人内容不是用户本人事实。"
    "区分已发生事实、计划、假设、已作决定；观点变化写清「先…后…」；不得编造原文没有的日期或事实。"
    "只保留对用户有价值的重要信息，避免把工具调用、命令输出、文件路径、代码细节写成流水账；摘要长度随信息量动态变化。"
    "quotes 必须逐字摘自对话原文（不得改写、拼接），seq 为消息序号，role 为 user 或 assistant；关键事实/决定尽量各附 1 条引文。"
    "字段：title(<=40字)、summary(动态长度中文摘要)、decisions(用户明确决定及理由，没有则空字符串)、ai_analysis(仅 AI 分析/建议/预测，没有则空字符串)、"
    "entities(最多10个)、tags(最多6个)、quotes(数组，每项 {seq:int, role:\"user\"|\"assistant\", quote:\"逐字原文\", note:\"支撑什么\"}，最多12条)"
)

L2_SEG_SYSTEM = (
    "你是个人记忆分段提炼器。下面只是长对话「连续分段」中的一段，不是全文。"
    "输出严格合法 JSON 对象 {\"notes\": [...]}，不要 markdown、不要多余文字。"
    "提取本段对用户本人有价值的重要信息，不得忽略中段，但忽略工具调用、命令输出、文件路径、代码细节等过程日志；"
    "notes 最多 18 条，优先保留用户的第一人称事实、观点及变化、决定及理由、结果、计划、未完成事项；AI 分析仅保留对用户有直接影响的结论。"
    "notes 每项字段 kind(fact/result/view/decision/plan/open_item/ai_analysis)、speaker(user/ai)、"
    "text(<=140字)、time(原文出现的日期 YYYY-MM-DD，没有则空字符串)、"
    "seq(消息序号 int)、quote(逐字原文片段：user 内容写用户原话，ai 内容写 AI 原话，不得改写)。"
    "只把 role=user 的第一人称内容视为用户陈述；AI 的分析/建议必须 speaker=ai、kind=ai_analysis；用户转发/复述的 AI 内容不得记成用户事实。"
    "区分已发生事实、结果、计划、假设、决定与观点变化。"
)

L2_MERGE_SYSTEM = (
    "你是个人记忆汇总提炼器。输入是一段长对话按连续顺序分段提炼的全部笔记（按分段顺序，没有任何分段被省略）。"
    "请合并为严格合法 JSON 对象（不要 markdown、不要多余文字），不得丢失任何分段里的用户关键事实、观点、决定、理由、结果和未完成事项。"
    "保留时间顺序和观点/决策变化（如「先…后…」）并带时间点。"
    "严格区分用户陈述与 AI 分析：用户观点/事实/决定写进 summary/decisions；AI 的分析/建议/预测只写进 ai_analysis 并标明是 AI 的判断，不得写成用户决定或事实。"
    "只保留对用户有价值的重要信息，避免流水账；摘要长度随信息量动态变化。"
    "quotes 必须逐字引用输入笔记中的 quote 原文，seq/role 沿用，不得编造。"
    "字段：title(<=40字)、summary(动态长度中文摘要，信息多可长、信息少则短)、decisions(用户明确决定及理由或空字符串)、"
    "ai_analysis(AI 分析/建议/预测或空字符串)、entities(最多10个)、tags(最多6个)、"
    "quotes(数组，每项 {seq:int, role:\"user\"|\"assistant\", quote:\"逐字原文\", note:\"支撑什么\"}，最多16条)"
)

L2_GROUP_SYSTEM = (
    "你是个人记忆笔记归并器。输入是一组按对话顺序排列的分段笔记（来自长对话的连续部分）。"
    "输出严格合法 JSON 对象 {\"notes\": [...]}，不要 markdown、不要多余文字。"
    "合并去重但不得丢掉任何用户关键事实、观点及变化、决定及理由、结果、未完成事项，保留时间点和 orig 序号。"
    "严格区分用户陈述与 AI 分析（speaker=user/ai，kind 同输入）；quote 必须逐字沿用输入中的 quote 原文，seq 沿用。"
    "每条字段：kind、speaker、text、time、seq、quote。"
)

L2_SEGMENT_CHARS = 40000
L2_PROMPT_VERSION = "v21.2"
L2_MERGE_NOTE_LIMIT = 45000
L2_FAIL_LOG = hub_config.PROFILES_DIR / "v21_l2_distill_failures.jsonl"
_QUOTE_WS = re.compile(r"\s+")


def _norm_quote(s: str) -> str:
    return _QUOTE_WS.sub("", s or "").lower()


def _parse_json_output(raw: str):
    raw = (raw or "").strip()
    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    for pat in (r"\{[\s\S]*\}", r"\[[\s\S]*\]"):
        m = re.search(pat, raw)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                continue
    raise ValueError("no JSON found in model output")


def _msg_line(seq: int, role: str, body: str, created_at) -> str:
    import datetime as _dt
    date = "?"
    if created_at:
        try:
            date = _dt.datetime.fromtimestamp(created_at, LOCAL_TZ).strftime("%Y-%m-%d")
        except Exception as e:
            hub_errors.warn("llm.msg_date", e)
    return f"[#{seq} {role} | {date}] {(body or '').strip()}"


def transcript_segments(msgs, limit: int = L2_SEGMENT_CHARS) -> list[str]:
    """Split a full conversation into contiguous, non-overlapping transcript chunks.

    Every message (and every character of an oversized single message) lands in
    exactly one segment; nothing is dropped or sampled.
    """
    segs, cur, cur_len = [], [], 0
    for seq, role, body, created_at in msgs:
        text = body or ""
        parts = [text[i:i + limit] for i in range(0, len(text), limit)] or [""]
        for part in parts:
            line = _msg_line(seq, role, part, created_at)
            if cur and cur_len + len(line) + 1 > limit:
                segs.append("\n".join(cur))
                cur, cur_len = [], 0
            cur.append(line)
            cur_len += len(line) + 1
    if cur:
        segs.append("\n".join(cur))
    return segs


def _verify_quotes(quotes, norm_msgs):
    """Keep only verbatim quotes; fix seq/role from the real message that contains them."""
    out, invalid = [], 0
    if not isinstance(quotes, list):
        return out, invalid
    for q in quotes[:20]:
        if not isinstance(q, dict):
            continue
        quote = str(q.get("quote") or "").strip()
        qn = _norm_quote(quote)
        if len(qn) < 2:
            continue
        want_seq = q.get("seq")
        want_role = str(q.get("role") or "").strip()
        try:
            want_seq = int(want_seq) if want_seq is not None else None
        except (TypeError, ValueError):
            want_seq = None
        # Try the indicated seq first, then every message (role match first).
        candidates = []
        if want_seq is not None:
            candidates = [m for m in norm_msgs if m[0] == want_seq]
        candidates += [m for m in norm_msgs if m[0] != want_seq]
        found = None
        for seq, role, norm in candidates:
            if want_role and role != want_role:
                continue
            if qn in norm:
                found = (seq, role)
                break
        if not found and want_role:
            for seq, role, norm in candidates:
                if qn in norm:
                    found = (seq, role)
                    break
        if not found:
            invalid += 1
            continue
        out.append({
            "seq": found[0], "role": found[1], "quote": quote[:800],
            "note": str(q.get("note") or "")[:120],
        })
    return out, invalid


def _normalize_l2(final, norm_msgs):
    if not isinstance(final, dict):
        raise ValueError("L2 output is not a JSON object")
    summary = str(final.get("summary") or "").strip()
    decisions = str(final.get("decisions") or "").strip()
    ai = str(final.get("ai_analysis") or "").strip()
    if not summary and not decisions and not ai:
        raise ValueError("empty L2 summary")
    if ai and ai[:80] not in summary:
        summary = (summary + "\n[AI分析（非用户事实）] " + ai).strip()
    entities = final.get("entities", [])
    if isinstance(entities, list):
        entities = ", ".join(str(x)[:40] for x in entities[:10])
    tags = final.get("tags", [])
    if isinstance(tags, list):
        tags = ", ".join(str(x)[:24] for x in tags[:6])
    quotes, invalid = _verify_quotes(final.get("quotes") or [], norm_msgs)
    return {
        "title": str(final.get("title") or "").strip()[:80],
        "summary": summary[:12000],
        "decisions": decisions[:4000],
        "entities": str(entities)[:600],
        "tags": str(tags)[:240],
        "quotes": quotes,
    }, invalid



_JSON_REMINDER = (
    "\n\n再次强调：不要回答、续写或评论上面的对话内容，只输出严格合法的 JSON"
    "（以 { 开头、以 } 结尾），不要 markdown 代码块，不要任何解释文字。"
)


def _call_json_retry(llm, system, prompt, max_tokens=4000, timeout=600, attempts=3):
    """Call the model and parse JSON; retry with a strict reminder when output is not JSON.

    Timeouts and context-limit errors propagate immediately (as ModelTimeoutError /
    ContextLimitError) so the caller can split an oversized or stubborn segment
    instead of re-sending the same huge prompt again.
    """
    last = None
    for i in range(attempts):
        p = prompt if i == 0 else prompt + _JSON_REMINDER
        raw = call_llm(llm, system, p, max_tokens=max_tokens, timeout=timeout)
        if "long_context_pricing_limit" in raw or "context is too long" in raw:
            raise ContextLimitError("model context limit exceeded")
        try:
            return _parse_json_output(raw)
        except Exception as exc:
            last = exc
            time.sleep(1.0 * (i + 1))
    raise last or ValueError("no JSON found in model output")

_CKPT_SQL = """create table if not exists l2_segment_checkpoints(
    cid text not null, seg_idx integer not null, seg_count integer not null,
    seg_hash text not null, notes text not null, model text, at real,
    primary key(cid, seg_idx, seg_hash))"""


def _split_two(text: str) -> list[str]:
    """Split text into two non-empty parts near the middle, preferring a line break."""
    if len(text) < 40:
        return [text]
    mid = len(text) // 2
    best = None
    for delta in range(0, min(3000, mid)):
        for pos in (mid - delta, mid + delta):
            if 0 < pos < len(text) and text[pos] == "\n":
                best = pos
                break
        if best is not None:
            break
    if best is None:
        best = mid
    a, b = text[:best], text[best:]
    if not a.strip() or not b.strip():
        return [text]
    return [a, b]


def _clean_note(n):
    if not isinstance(n, dict) or not (n.get("text") or n.get("quote")):
        return None
    return {
        "kind": str(n.get("kind") or "")[:20],
        "speaker": str(n.get("speaker") or "")[:12], "text": str(n.get("text") or "")[:400],
        "time": str(n.get("time") or "")[:20], "seq": n.get("seq"),
        "quote": str(n.get("quote") or "")[:500],
    }


def _segment_notes(llm, head, seg, i, total, timeout=600, depth=0):
    """Distill one contiguous segment into notes; split it in half if the model fails.

    Timeout / context-limit / persistent non-JSON answers trigger a recursive split
    (up to depth 2, content fully preserved) instead of dropping or retrying the same
    oversized prompt forever.
    """
    prompt = head + f"对话原文连续分段 {i}/{total}（无重叠、无省略）:\n" + seg
    try:
        obj = _call_json_retry(llm, L2_SEG_SYSTEM, prompt, max_tokens=6000, timeout=timeout, attempts=2)
        notes = obj.get("notes") if isinstance(obj, dict) else obj
        if not isinstance(notes, list):
            raise ValueError(f"segment {i} notes missing")
        return [x for x in (_clean_note(n) for n in notes) if x]
    except (ContextLimitError, ModelTimeoutError, ValueError):
        if depth >= 2 or len(seg) < 6000:
            raise
        parts = _split_two(seg)
        if len(parts) < 2:
            raise
        out = []
        for pi, part in enumerate(parts, 1):
            out.extend(_segment_notes(llm, head, part, f"{i}.{pi}", total,
                                      timeout=max(180, min(timeout, 420)), depth=depth + 1))
        if not out:
            raise
        return out


def _ckpt_open(db_path):
    con = sqlite3.connect(str(db_path), timeout=60)
    con.execute("pragma busy_timeout=60000")
    con.execute(_CKPT_SQL)
    con.commit()
    return con


def _ckpt_load(con, cid, idx, count, seg_hash):
    try:
        row = con.execute(
            "select notes from l2_segment_checkpoints where cid=? and seg_idx=? and seg_count=? and seg_hash=?",
            (cid, idx, count, seg_hash)).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    try:
        notes = json.loads(row[0])
    except Exception:
        return None
    return notes if isinstance(notes, list) else None


def _ckpt_save(con, cid, idx, count, seg_hash, notes, model):
    try:
        con.execute(
            "insert or replace into l2_segment_checkpoints(cid,seg_idx,seg_count,seg_hash,notes,model,at) values(?,?,?,?,?,?,?)",
            (cid, idx, count, seg_hash, json.dumps(notes, ensure_ascii=False), model or "", time.time()))
        con.commit()
    except sqlite3.Error:
        try:
            con.rollback()
        except Exception as e:
            hub_errors.warn("llm.checkpoint_save_rollback", e)


def _ckpt_clear(con, cid):
    try:
        con.execute("delete from l2_segment_checkpoints where cid=?", (cid,))
        con.commit()
    except sqlite3.Error:
        try:
            con.rollback()
        except Exception as e:
            hub_errors.warn("llm.checkpoint_clear_rollback", e)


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
    norm_msgs = [(m[0], m[1], _norm_quote(m[2] or "")) for m in msgs]
    clean_msgs = [(m[0], m[1], m[2], m[3]) for m in msgs if not (len(m) > 4 and m[4])]
    head = f"来源: {c['source']}\n标题: {c['title']}\n时间: {fmt_ts(c['updated_at'])}\n"
    segs = transcript_segments(clean_msgs)
    if len(segs) <= 1:
        prompt = head + "完整对话原文:\n" + (segs[0] if segs else "")
        try:
            final = _call_json_retry(llm, L2_FULL_SYSTEM, prompt, max_tokens=3000, timeout=600, attempts=2)
            out, invalid_total = _normalize_l2(final, norm_msgs)
            return out, invalid_total, 1
        except (ContextLimitError, ModelTimeoutError, ValueError):
            parts = _split_two(segs[0] if segs else "")
            if len(parts) < 2:
                raise
            segs = parts
    cid = c["id"]
    try:
        ckpt = _ckpt_open(db_path) if db_path else None
    except Exception:
        ckpt = None
    try:
        all_notes = []
        resumed = 0
        for i, seg in enumerate(segs, 1):
            seg_hash = hashlib.sha1(seg.encode("utf-8", "ignore")).hexdigest()[:16]
            notes = _ckpt_load(ckpt, cid, i, len(segs), seg_hash) if ckpt else None
            if notes is not None:
                resumed += 1
            else:
                notes = _segment_notes(llm, head, seg, i, len(segs))
                if ckpt:
                    _ckpt_save(ckpt, cid, i, len(segs), seg_hash, notes, llm.get("model"))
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
        while len(json.dumps(all_notes, ensure_ascii=False)) > L2_MERGE_NOTE_LIMIT and rounds < 12:
            groups, cur, size = [], [], 0
            for n in all_notes:
                ns = len(json.dumps(n, ensure_ascii=False))
                if cur and size + ns > L2_MERGE_NOTE_LIMIT:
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
                obj = _call_json_retry(llm, L2_GROUP_SYSTEM, gp, max_tokens=2500, timeout=600, attempts=2)
                ns = obj.get("notes") if isinstance(obj, dict) else obj
                if not isinstance(ns, list):
                    raise ValueError(f"notes group {gi} missing")
                for n in ns:
                    item = _clean_note(n)
                    if item:
                        item["segment"] = 0
                        reduced.append(item)
            if not reduced:
                raise ValueError("note reduction produced no notes")
            all_notes = reduced
            rounds += 1
        merge_prompt = head + f"全部分段笔记（共 {len(segs)} 段，{len(all_notes)} 条，按顺序，无省略）:\n" + json.dumps(all_notes, ensure_ascii=False)
        final = _call_json_retry(llm, L2_MERGE_SYSTEM, merge_prompt, max_tokens=6000, timeout=600, attempts=2)
        out, invalid_total = _normalize_l2(final, norm_msgs)
        if ckpt:
            _ckpt_clear(ckpt, cid)
        return out, invalid_total, len(segs)
    finally:
        if ckpt:
            ckpt.close()


def distill_l2(db: sqlite3.Connection, limit: int = 0, workers: int = 4, only_missing: bool = True,
               llm: dict | None = None, models: list[str] | None = None,
               only_cids: list[str] | None = None, order: str = "recent") -> dict:
    if llm is None:
        llm = load_llm_env()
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
                "SELECT seq, role, body, created_at, coalesce(is_noise,0) FROM messages WHERE conversation_id = ? ORDER BY seq",
                (c["id"],),
            ).fetchall()
        except sqlite3.OperationalError:
            msgs = [tuple(m) + (0,) for m in db.execute(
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
        jobs.append((cd, [tuple(m[:5]) for m in msgs]))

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
        reset_models_used()
        out, invalid, segs = _distill_one(c, msgs, wllm, db_path=db_path)
        used = models_used()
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
                     json.dumps(out["quotes"], ensure_ascii=False), L2_PROMPT_VERSION),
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
                    L2_FAIL_LOG.parent.mkdir(parents=True, exist_ok=True)
                    with L2_FAIL_LOG.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "cid": cid, "error": err}, ensure_ascii=False) + "\n")
                except OSError:
                    pass
    db.commit()
    return {"total_queued": len(jobs), "processed": ok, "failed": failed, "models": models,
            "segmented": seg_jobs, "invalid_quotes_dropped": invalid_total, "sample_errors": errors}


L1_SYSTEM = (
    "你是个人知识架构师。根据下面一批单会话摘要，归纳出 6~12 个最核心的「L1 主题知识卡」。"
    "只输出严格合法的 JSON 数组，不要 markdown 代码块。每个元素包含："
    "id(简短英文slug，如 investing_options, memory_architecture)、"
    "title(中文主题名，<=16字)、category(如 投资/技术/项目/工作/生活)、"
    "summary(<=160字，概括当前进展、核心方法和结论)、"
    "key_facts(<=160字，关键事实/决策/偏好)、"
    "source_conv_ids(相关的 conversation_id 数组，最多8个)。"
    "主题卡中的偏好、立场和结论必须带时间或状态限定；遇到前后变化时保留演变轨迹，"
    "不要把一次极端表述固化为当前画像。"
)


def _safe_l1_batch(llm: dict, lines: list[str], depth: int = 0, max_tokens: int = 900) -> list[dict]:
    """Call LLM on a batch of L2 lines; if contentFilter(1301) triggers, bisect to skip offending lines."""
    if not lines:
        return []
    block = "\n".join(lines)[:8000]
    try:
        raw = call_llm(llm, L1_SYSTEM, f"以下是用户的 L2 会话摘要（请输出 2~4 个主题 JSON 数组）：\n{block}", max_tokens=max_tokens, timeout=35)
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
    llm = load_llm_env()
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
        core_profile = call_llm(
            llm,
            l0_sys,
            f"历史画像材料：\n{legacy_text}\n\n最新主题卡：\n{l1_text}",
            max_tokens=1200,
            timeout=60,
        )
    except RuntimeError:
        # Fallback: synthesize from L1 topics only if legacy text hits filter
        core_profile = call_llm(llm, l0_sys, f"最新主题卡：\n{l1_text}", max_tokens=1200, timeout=60)

    from memory_hub.core.hub_core import save_l0_profile
    save_l0_profile(
        db, "core_profile", core_profile, category="profile", source=llm["model"],
        change_reason="由 L1 主题卡与历史画像自动重新综合生成 L0 长期画像",
        change_type="auto_regen", updated_at=now, commit=False,
    )
    db.commit()
    return {"l1_topics": saved_topics, "l0_chars": len(core_profile), "model": llm["model"]}
