"""Deterministic provenance-aware transcript and evidence helpers for events."""
import datetime as _dt
import re
import sqlite3

from memory_hub.core.hub_core import LOCAL_TZ
from memory_hub.core import provenance


def _msg_date(ts):
    if ts is None:
        return "?"
    return _dt.datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d")

def conversation_text(db, cid, max_chars=None):
    """Full conversation transcript for event extraction.

    User messages are kept (up to 1500 chars each) across the WHOLE conversation.
    For long conversations (>60k chars) assistant/tool messages are compacted to
    200-char context snippets. CC lines carry an explicit provenance tag so the
    model cannot mistake SDK/agent instructions for the owner's own words.
    """
    source = ""
    try:
        row = db.execute("select source from conversations where id=?", (cid,)).fetchone()
        source = row[0] if row else ""
    except sqlite3.Error:
        pass
    mcols = {r[1] for r in db.execute("pragma table_info(messages)")}
    has_prov = "provenance" in mcols
    try:
        if has_prov:
            rows = db.execute(
                "select seq, role, body, created_at, coalesce(is_noise,0), coalesce(provenance,'unknown') "
                "from messages where conversation_id=? order by seq", (cid,),
            ).fetchall()
            rows = [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]
        else:
            rows = [(r[0], r[1], r[2], r[3], r[4], "unknown") for r in db.execute(
                "select seq, role, body, created_at, coalesce(is_noise,0) from messages "
                "where conversation_id=? order by seq", (cid,)).fetchall()]
    except sqlite3.OperationalError:
        rows = [(a, b, c, d, 0, "unknown") for a, b, c, d in db.execute(
            "select seq, role, body, created_at from messages where conversation_id=? order by seq", (cid,)).fetchall()]
    norm = []
    total = 0
    for seq, role, body, created_at, noisy, prov in rows:
        if noisy:
            continue  # machine wrappers/tool logs never enter event extraction prompts
        t = re.sub(r"\s+", " ", body or "").strip()
        if not t:
            continue
        if source == "claude-code":
            if role == "assistant":
                prov = provenance.ASSISTANT
            elif prov not in provenance.VALID:
                prov = provenance.UNKNOWN
        else:
            prov = ""
        norm.append((seq, role, t, created_at, prov))
        total += len(t)
    long_conv = total > 60000
    lines, used = [], 0
    for seq, role, t, created_at, prov in norm:
        cap = 1500 if (role == "user" or not long_conv) else 200
        tag = ""
        if prov:
            if prov == provenance.HUMAN_EXPLICIT:
                tag = " | CC:human"
            elif prov == provenance.PROGRAMMATIC:
                tag = " | CC:programmatic(任务指令/非本人陈述)"
            elif prov == provenance.SYSTEM:
                tag = " | CC:system(非本人陈述)"
            elif prov == provenance.ASSISTANT:
                tag = " | CC:assistant(AI回复)"
            else:
                tag = " | CC:unknown(来源待核)"
        line = f"[#{seq} {role} | {_msg_date(created_at)}{tag}] {t[:cap]}"
        if max_chars is not None and used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)

def _norm_text(s):
    """Whitespace/quote-insensitive form used for verbatim evidence checks."""
    return re.sub(r"\s+", "", s or "").strip('"\'“”‘’「」『』').lower()

def _resolve_quote_evidence(db, cid, ids, quote):
    """Return message ids whose text verbatim contains quote (prefer human user messages).

    For Claude Code conversations only explicitly-human user messages are
    preferred as personal evidence; non-human matches are still returned so the
    caller can classify/block or mark them pending instead of silently
    attributing the quote to the owner.
    """
    qn = _norm_text(quote)
    if len(qn) < 2:
        return None
    source = ""
    try:
        r = db.execute("select source from conversations where id=?", (cid,)).fetchone()
        source = r[0] if r else ""
    except sqlite3.Error:
        pass
    mcols = {r[1] for r in db.execute("pragma table_info(messages)")}
    has_prov = "provenance" in mcols
    cols = "id,role,body,coalesce(provenance,'')" if has_prov else "id,role,body,''"
    cited = []
    if ids:
        cited = db.execute(
            "select %s from messages where id in (%s)" % (cols, ",".join("?" * len(ids))), ids
        ).fetchall()
    hits = [r for r in cited if qn in _norm_text(r[2])]
    if hits:
        if source == "claude-code":
            human = [r[0] for r in hits if r[1] == "user" and r[3] == provenance.HUMAN_EXPLICIT]
            if human:
                return human
            users = [r[0] for r in hits if r[1] == "user"]
            return users or [r[0] for r in hits]
        users = [r[0] for r in hits if r[1] == "user"]
        return users or [r[0] for r in hits]
    if source == "claude-code" and has_prov:
        # First look for a real human quote; if none, return a non-human match
        # so the deterministic gate can classify it as blocked/pending.
        for cond, params_note in ((" and role='user' and provenance='human_explicit'", "human"),
                                  (" and role='user'", "user"), ("", "any")):
            for r in db.execute("select id,role,body from messages where conversation_id=?" + cond, (cid,)):
                if qn in _norm_text(r[2]):
                    return [r[0]]
        return None
    for only_user in (True, False):
        q = "select id,role,body from messages where conversation_id=?" + (" and role='user'" if only_user else "")
        for r in db.execute(q, (cid,)):
            if qn in _norm_text(r[2]):
                return [r[0]]
    return None

def _evidence_gate(db, cid, ids, include_ai=False):
    """Deterministic personal-evidence gate for one quote's matched messages.

    Returns (decision, source, evidence_provenance, lifecycle, review_status):
      allow       -> explicit human CC user message / legacy non-CC user / AI when requested
      pending     -> CC unknown provenance, stored only as pending_review
      block       -> CC programmatic/system instruction (dropped from personal events)
    """
    if not ids:
        return "block", "", "", "active", ""
    try:
        conv = db.execute("select source from conversations where id=?", (cid,)).fetchone()
        source = conv[0] if conv else ""
    except sqlite3.Error:
        source = ""
    mcols = {r[1] for r in db.execute("pragma table_info(messages)")}
    has_prov = "provenance" in mcols
    prov_expr = "coalesce(m.provenance,'unknown')" if has_prov else "''"
    rows = db.execute(
        "select m.id,m.role,%s from messages m where m.id in (%s)" % (prov_expr, ",".join("?" * len(ids))),
        ids).fetchall()
    if not rows:
        return "block", "", "", "active", ""
    if source != "claude-code":
        roles = {r[1] for r in rows}
        if roles == {"user"}:
            return "allow", "user", "non_cc_role_user", "active", ""
        if roles == {"assistant"}:
            return ("allow", "ai", "assistant", "active", "") if include_ai else ("block", "", "", "active", "")
        return ("allow", "mixed", "mixed", "active", "") if include_ai else ("block", "", "", "active", "")
    roles = {r[1] for r in rows}
    provs = {r[2] if r[2] in provenance.VALID else provenance.UNKNOWN for r in rows}
    human = [r for r in rows if r[1] == "user" and r[2] == provenance.HUMAN_EXPLICIT]
    if human and roles == {"user"} and provs == {provenance.HUMAN_EXPLICIT}:
        return "allow", "user", provenance.HUMAN_EXPLICIT, "active", "confirmed_human"
    if roles == {"assistant"}:
        # AI analyses are not the owner's personal facts; keep only when the
        # caller explicitly requested AI/mixed events, clearly labelled.
        return ("allow", "ai", provenance.ASSISTANT, "active", "") if include_ai else ("block", "", "", "active", "")
    if human and "user" in roles:
        # Mixed range where the verbatim quote is grounded in explicit human
        # messages: narrow evidence to those human message ids.
        ids[:] = [r[0] for r in human]
        return "allow", "user", provenance.HUMAN_EXPLICIT, "active", "confirmed_human"
    if provenance.SYSTEM in provs:
        return "block", "", provenance.SYSTEM, "active", ""
    if provenance.PROGRAMMATIC in provs:
        return "block", "", provenance.PROGRAMMATIC, "active", ""
    if provenance.UNKNOWN in provs:
        return "pending", "user", provenance.UNKNOWN, "pending_review", "pending_review"
    return "block", "", "", "active", ""
