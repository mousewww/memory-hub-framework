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
from memory_hub.llm.llm_prompts import L2_SEGMENT_CHARS

"""Transcript segmentation, quote verification and L2 normalization."""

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

def _msg_line(seq: int, role: str, body: str, created_at, provenance: str = "") -> str:
    import datetime as _dt
    date = "?"
    if created_at:
        try:
            date = _dt.datetime.fromtimestamp(created_at, LOCAL_TZ).strftime("%Y-%m-%d")
        except Exception as e:
            hub_errors.warn("llm.msg_date", e)
    tag = ""
    if provenance in ("programmatic", "system", "unknown"):
        label = {"programmatic": "程序/Agent任务指令，非本人陈述",
                 "system": "系统通知，非本人陈述",
                 "unknown": "来源待核，不作本人定论"}[provenance]
        tag = f" | CC:{label}"
    return f"[#{seq} {role} | {date}{tag}] {(body or '').strip()}"

def transcript_segments(msgs, limit: int = L2_SEGMENT_CHARS, source: str = "") -> list[str]:
    """Split a full conversation into contiguous, non-overlapping transcript chunks.

    Every message (and every character of an oversized single message) lands in
    exactly one segment; nothing is dropped or sampled. Provenance tags are
    only applied to Claude Code sources.
    """
    segs, cur, cur_len = [], [], 0
    for m in msgs:
        seq, role, body, created_at = m[0], m[1], m[2], m[3]
        prov = m[4] if len(m) > 4 and source == "claude-code" else ""
        text = body or ""
        parts = [text[i:i + limit] for i in range(0, len(text), limit)] or [""]
        for part in parts:
            line = _msg_line(seq, role, part, created_at, prov)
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
