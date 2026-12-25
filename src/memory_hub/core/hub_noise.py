#!/usr/bin/env python3
"""Shared classifier for machine wrappers / tool logs in L3 raw messages.

L3 rows are never deleted. Noisy rows are flagged (messages.is_noise /
noise_kind) so search/read tools hide them by default, while audits can still
inspect them with include_noise=True.
"""
import re

_PREFIXES = (
    "<cb_summary>", "<environment_context>", "<send_user_message", "<system",
    "<tool", "<instructions>", "<permissions", "<user_instructions>",
    "<system-reminder>", "<ide_", "<context>", "<turn_aborted>",
    "<user_shell_command>", "# agents.md instructions", "# files mentioned by the user:",
    "# context from my ide setup:", "the following is the codex agent history",
    "repeated tool call detected", "[important",
    "this is an automatically generated checkpoint", "# conversation info",
)
_WRAPPER_PREFIXES = (
    "<environment_context>", "<permissions", "<instructions>", "<user_instructions>",
    "<system-reminder>", "<ide_", "<context>", "# agents.md instructions",
    "# files mentioned by the user:", "# context from my ide setup:",
)
_STRONG_RE = re.compile(
    r"<tool_call>|</tool_call>|<function_call>|</function_call>|<tool_result>|</tool_result>"
    r"|\"tool_calls\"\s*:\s*\[|\[tool exec call[:|\]]"
    r"|repeated tool call detected",
    re.I,
)
_EXIT_RE = re.compile(r"\"exit_code\"\s*:\s*-?\d+")
_OUT_RE = re.compile(r"\"(?:stdout|stderr|output)\"\s*:")


def classify_noise(role, body):
    """Return (0/1, kind). Conservative: normal user/assistant text stays 0."""
    if role == "note":
        return 0, ""
    s = (body or "").strip()
    if not s:
        return 1, "empty"
    low = s[:500].lower()
    if low.startswith("<cb_summary>"):
        return 1, "summary_wrapper"
    if low.startswith(_WRAPPER_PREFIXES):
        return 1, "machine_wrapper"
    if low.startswith("repeated tool call detected"):
        return 1, "tool_trace"
    if low.startswith("the following is the codex agent history"):
        return 1, "agent_history"
    if any(low.startswith(p) for p in _PREFIXES):
        return 1, "machine_wrapper"
    if _STRONG_RE.search(s):
        return 1, "tool_trace"
    if _EXIT_RE.search(s) and _OUT_RE.search(s):
        return 1, "tool_output"
    head = low[:4000]
    marks = sum(1 for x in ("<tool", "function_call", "tool exec call", '"exit_code"', '"stdout"', '"tool_calls"') if x in head)
    if marks >= 2:
        return 1, "tool_trace"
    return 0, ""


def ensure_noise_columns(db):
    cols = {r[1] for r in db.execute("pragma table_info(messages)")}
    if "is_noise" not in cols:
        db.execute("alter table messages add column is_noise integer not null default 0")
    if "noise_kind" not in cols:
        db.execute("alter table messages add column noise_kind text not null default ''")
    cols = {r[1] for r in db.execute("pragma table_info(messages)")}
    return "is_noise" in cols and "noise_kind" in cols


def backfill(db, commit=True):
    """(Re)classify every message row; idempotent."""
    ensure_noise_columns(db)
    rows = db.execute("select id, role, body, is_noise, noise_kind from messages").fetchall()
    changed = 0
    for r in rows:
        mid, role, body, cur, kind = r[0], r[1], r[2], r[3], r[4]
        flag, k = classify_noise(role, body)
        if flag != cur or k != (kind or ""):
            db.execute("update messages set is_noise=?, noise_kind=? where id=?", (flag, k, mid))
            changed += 1
    if commit:
        db.commit()
    return {"checked": len(rows), "changed": changed}
