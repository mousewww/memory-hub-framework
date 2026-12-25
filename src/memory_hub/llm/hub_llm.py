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

# Submodule re-exports (public API & test-compatible facade)
from memory_hub.llm.llm_prompts import (
    L2_SYSTEM, L2_FULL_SYSTEM, L2_SEG_SYSTEM, L2_MERGE_SYSTEM, L2_GROUP_SYSTEM, L2_SEGMENT_CHARS,
    L2_PROMPT_VERSION, L2_MERGE_NOTE_LIMIT, L2_FAIL_LOG, _JSON_REMINDER, L1_SYSTEM,
)
from memory_hub.llm.llm_transcript import (
    _QUOTE_WS, _norm_quote, _parse_json_output, _msg_line, transcript_segments, _verify_quotes,
    _normalize_l2, _split_two, _clean_note,
)
from memory_hub.llm.llm_checkpoint import _CKPT_SQL, _ckpt_open, _ckpt_load, _ckpt_save, _ckpt_clear

# Lazy wrappers keep llm_distill -> hub_llm as _facade acyclic.
def _segment_notes(*args, **kwargs):
    from memory_hub.llm import llm_distill
    return llm_distill._segment_notes(*args, **kwargs)

def session_for(*args, **kwargs):
    from memory_hub.llm import llm_distill
    return llm_distill.session_for(*args, **kwargs)

def _distill_one(*args, **kwargs):
    from memory_hub.llm import llm_distill
    return llm_distill._distill_one(*args, **kwargs)

def distill_l2(*args, **kwargs):
    from memory_hub.llm import llm_distill
    return llm_distill.distill_l2(*args, **kwargs)

def _safe_l1_batch(*args, **kwargs):
    from memory_hub.llm import llm_distill
    return llm_distill._safe_l1_batch(*args, **kwargs)

def distill_l1_l0(*args, **kwargs):
    from memory_hub.llm import llm_distill
    return llm_distill.distill_l1_l0(*args, **kwargs)
