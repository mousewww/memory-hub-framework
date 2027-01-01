#!/usr/bin/env python3
"""Local stdio MCP server for Personal Memory Hub (low-token layered recall)."""

import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from memory_hub.core.hub_facade import (
    DEFAULT_DB,
    LOCAL_TZ,
    current_state_profile,
    fmt_ts,
    get_states,
    get_stats,
    open_db,
    recall_memory,
)
from uuid import uuid4

from memory_hub.core import hub_errors, memory_tree
from memory_hub.core.fast_read import drilldown_conversation, read_original, reader, search_exact, status
from memory_hub.core.hub_ingest import connect
from memory_hub.core.hub_recall import user_words
from memory_hub.events.event_build import search_events
from memory_hub.core import hub_read_policy
from memory_hub.server.tools_catalog import TOOLS, available_tools, call_plugin_tool, has_plugin_tool


def _handle_tool_impl(db_path: Path, name: str, args: dict) -> dict:
    if has_plugin_tool(name):
        return call_plugin_tool(name, db_path, args)
    with closing(connect(db_path) if name in ("memory_save", "memory_state_set", "memory_feedback", "memory_review") else reader(db_path)) as db:
        if name in ('memory_read_original','memory_sync_status'):
            payload=status(db) if name=='memory_sync_status' else read_original(db,args)
            return {"content":[{"type":"text","text":json.dumps(payload,ensure_ascii=False)}]}
        if name == "memory_search_exact":
            return {"content":[{"type":"text","text":search_exact(db,args)}]}
        if name == "memory_user_words":
            return {"content":[{"type":"text","text":json.dumps(user_words(db,args),ensure_ascii=False)}]}
        if name == "memory_events":
            return {"content":[{"type":"text","text":json.dumps(search_events(db,args),ensure_ascii=False)}]}
        if name == "memory_review":
            from memory_hub.managers import hub_review
            from memory_hub import hub_config
            action = str(args.get("action") or "list").strip().lower()
            if action in ("confirm", "reject"):
                if not hub_config.MCP_REVIEW_DECISIONS:
                    res = {"error": "human_confirmation_required",
                           "hint": "Confirm/reject requires a human: python mh.py review --answer <ID> confirm|reject"}
                else:
                    res = hub_review.answer(db, int(args.get("id") or 0), action,
                                            str(args.get("note") or ""), source="mcp_confirmed")
            else:
                res = {"digest": hub_review.digest(db, int(args.get("limit") or 10)),
                       "items": hub_review.pending(db, int(args.get("limit") or 10))}
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        if name == "finance_record":
            from memory_hub.managers import hub_finance

            res = hub_finance.record_entry(args if isinstance(args, dict) else {}, require_operation=True)
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        if name == "memory_finance_snapshot":
            from memory_hub.managers import hub_finance

            snap = hub_finance.snapshot()
            res = {"snapshot": snap, "text": hub_finance.render(snap) or hub_finance.NO_CURRENT}
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        if name == "memory_feedback":
            from memory_hub.core import hub_feedback
            res = hub_feedback.record(
                db, str(args.get("query") or ""), str(args.get("verdict") or ""),
                tool=str(args.get("tool") or ""), event_ids=args.get("event_ids") or [],
                conversation_ids=args.get("conversation_ids") or [], row_ids=args.get("row_ids") or [],
                note=str(args.get("note") or ""), corrected_fact=str(args.get("corrected_fact") or ""),
            )
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        if name == "memory_state":
            rows = get_states(
                db,
                domain=args.get("domain"),
                key=args.get("key"),
                include_history=bool(args.get("include_history", False)),
            )
            payload = [
                {
                    "id": r["id"], "domain": r["domain"], "key": r["key"], "value": r["value"],
                    "stability": r["stability"], "confidence": r["confidence"],
                    **hub_read_policy.state_display_status(db, r),
                    "stated_at": fmt_ts(r["stated_at"]),
                    "effective_from": fmt_ts(r["effective_from"]),
                    "valid_to": fmt_ts(r["valid_to"]) if r["valid_to"] else None,
                    "source": r["source"], "source_conv_id": r["source_conv_id"],
                    "source_row_id": r["source_row_id"], "quote": r["quote"], "note": r["note"],
                }
                for r in rows
            ]
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

        if name == "memory_state_set":
            domain = str(args.get("domain", "")).strip().lower()
            key = str(args.get("key", "")).strip().lower()
            value = str(args.get("value", "")).strip()
            if not domain or not key or not value:
                raise ValueError("domain, key and value are required")
            if len(domain) > 64 or len(key) > 96 or len(value) > 4000:
                raise ValueError("state field too long")
            now = time.time()

            def parse_ts(raw, default):
                if raw in (None, ""):
                    return default
                if isinstance(raw, (int, float)):
                    return float(raw)
                dt = datetime.fromisoformat(str(raw))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=LOCAL_TZ)
                return dt.timestamp()

            stated = parse_ts(args.get("stated_at"), now)
            effective = parse_ts(args.get("effective_from"), stated)
            stability = str(args.get("stability") or "evolving")[:40]
            confidence = str(args.get("confidence") or "medium").lower()
            if confidence not in ("high", "medium", "low"):
                raise ValueError("confidence must be high/medium/low")
            db.execute("begin immediate")
            current = db.execute(
                "SELECT id, effective_from FROM memory_states WHERE domain=? AND key=? AND valid_to IS NULL ORDER BY effective_from DESC",
                (domain, key),
            ).fetchone()
            if current and effective <= float(current["effective_from"]):
                effective = float(current["effective_from"]) + 1.0
            db.execute(
                "UPDATE memory_states SET valid_to=?, updated_at=? WHERE domain=? AND key=? AND valid_to IS NULL",
                (effective, now, domain, key),
            )
            cur = db.execute(
                """INSERT INTO memory_states
                   (domain, key, value, stability, confidence, stated_at, effective_from, valid_to,
                    source, source_conv_id, source_row_id, quote, note, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)""",
                (domain, key, value, stability, confidence, stated, effective,
                 str(args.get("source") or "mcp")[:32], str(args.get("source_conv_id") or "")[:512],
                 int(args["source_row_id"]) if args.get("source_row_id") not in (None, "") else None,
                 str(args.get("quote") or "")[:1200], str(args.get("note") or "")[:1200], now, now),
            )
            db.commit()
            return {"content": [{"type": "text", "text": json.dumps({
                "id": cur.lastrowid, "domain": domain, "key": key,
                "effective_from": fmt_ts(effective), "superseded_previous": bool(current),
            }, ensure_ascii=False)}]}

        if name == "memory_tree":
            node_id = args.get("node_id")
            if node_id not in (None, ""):
                result = memory_tree.node_detail(
                    db, int(node_id), child_limit=min(max(int(args.get("limit", 40)), 1), 60)
                )
                if result is None:
                    raise ValueError("unknown tree node")
            elif args.get("query"):
                result = memory_tree.tree_search(
                    db, str(args["query"]), limit=min(max(int(args.get("limit", 8)), 1), 20)
                )
            elif args.get("domain"):
                dom = str(args["domain"]).strip().lower()
                row = db.execute(
                    "SELECT id FROM memory_nodes WHERE kind='domain' AND domain=? LIMIT 1", (dom,)
                ).fetchone()
                result = memory_tree.node_detail(db, row["id"], child_limit=40) if row else None
                if result is None:
                    result = []
            else:
                result = memory_tree.tree_overview(db)
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

        if name == "memory_profile":
            state_summary = hub_read_policy.profile_header(db, current_state_profile(db))
            key = args.get("key") or "core_profile"
            include_history = bool(args.get("include_history", False))
            want_version = args.get("version")

            def _l0_history_rows(where="", params=()):
                try:
                    return db.execute(
                        "SELECT key, version, updated_at, source, change_type, change_reason, evidence, length(content) AS chars "
                        "FROM l0_profile_history " + where + " ORDER BY key, version DESC", params
                    ).fetchall()
                except sqlite3.Error:
                    return []

            if want_version not in (None, ""):
                try:
                    v = int(want_version)
                except (TypeError, ValueError):
                    raise ValueError("version must be an integer")
                try:
                    row = db.execute(
                        "SELECT key, version, updated_at, source, change_type, change_reason, evidence, content "
                        "FROM l0_profile_history WHERE key=? AND version=?", (key, v)
                    ).fetchone()
                except sqlite3.Error:
                    row = None
                if not row:
                    return {"content": [{"type": "text", "text": f"No L0 version {v} for key {key}."}]}
                text = (
                    f"[L0 历史版本 | key={key} v{row['version']} | 更新于 {fmt_ts(row['updated_at'])} | source={row['source']} | 类型={row['change_type']}]\n"
                    f"[本版变更原因] {row['change_reason'] or '—'}\n"
                    + (f"[证据] {row['evidence']}\n" if row['evidence'] else "")
                    + f"\n{row['content']}"
                )
                return {"content": [{"type": "text", "text": text}]}

            if include_history:
                rows = _l0_history_rows("WHERE key = ?", (key,)) if key != "all" else _l0_history_rows()
                if not rows:
                    return {"content": [{"type": "text", "text": "No L0 version history yet."}]}
                lines = [f"[L0 版本历史 | {key} | 共 {len(rows)} 版]"]
                for r in rows:
                    lines.append(
                        f"- {r['key']} v{r['version']} | {fmt_ts(r['updated_at'])} | {r['source']} | {r['change_type']} | {r['chars']} chars\n"
                        f"  变更原因: {r['change_reason'] or '—'}"
                        + (f"\n  证据: {str(r['evidence'])[:240]}" if r['evidence'] else "")
                    )
                return {"content": [{"type": "text", "text": "\n".join(lines)}]}

            if key == "all":
                rows = db.execute("SELECT key, category, length(content) AS chars, updated_at FROM l0_profile ORDER BY key").fetchall()
                lines = []
                for r in rows:
                    hist = _l0_history_rows("WHERE key = ?", (r["key"],))
                    v = hist[0]["version"] if hist else 1
                    reason = (hist[0]["change_reason"] if hist else "") or ""
                    lines.append(
                        f"- {r['key']} v{v} ({r['category']}, {r['chars']} chars, {fmt_ts(r['updated_at'])})"
                        + (f" 本版原因: {str(reason)[:120]}" if reason else "")
                    )
                text = "\n".join(lines)
                if state_summary:
                    text = state_summary + "\n\n" + text
                return {"content": [{"type": "text", "text": text or "No L0 profile entries yet."}]}

            row = db.execute("SELECT content, updated_at FROM l0_profile WHERE key = ?", (key,)).fetchone()
            if not row:
                # Fallback to legacy if core_profile not yet synthesized
                rows = db.execute("SELECT key, content FROM l0_profile ORDER BY updated_at DESC LIMIT 2").fetchall()
                text = "\n\n".join(f"[历史资料 {r['key']}]\n{r['content'][:1200]}" for r in rows if r["key"] != "current_status")
                if state_summary:
                    text = state_summary + "\n\n" + text
                return {"content": [{"type": "text", "text": text or "Profile not ready."}]}
            hist = _l0_history_rows("WHERE key = ?", (key,))
            ver_line = ""
            if hist:
                h0 = hist[0]
                ver_line = f"｜版本 v{h0['version']}｜本版变更: {str(h0['change_reason'] or '')[:300]}"
            parts = []
            if state_summary:
                parts.append(state_summary)
            parts.append(f"[长期画像｜历史资料，含时点观点；当前状态见上方]\n[更新于 {fmt_ts(row['updated_at'])}{ver_line}]\n{row['content']}")
            if key == "core_profile":
                # Manual L0 notes are stored under generated keys; make them visible
                # to the default profile read so memory_save(L0) is actually useful.
                manual = db.execute(
                    """SELECT key, content, updated_at FROM l0_profile
                       WHERE source = 'mcp' AND key <> 'core_profile'
                       ORDER BY updated_at DESC LIMIT 12"""
                ).fetchall()
                for m in manual:
                    parts.append(f"\n[手工记忆:{m['key']} | {fmt_ts(m['updated_at'])}]\n{m['content']}")
            try:
                from memory_hub.managers import hub_profile
                block = hub_profile.render_focus_block(hub_profile.default_context(db)["recent_focus"])
                if block:
                    parts.append("\n" + block)
            except Exception as e:
                hub_errors.warn("mcp.l0_history", e)
            return {"content": [{"type": "text", "text": "\n".join(parts)}]}

        if name == "memory_recall":
            text = recall_memory(
                db,
                query=str(args.get("query", "")),
                layers=str(args.get("layers", "L0,L1,L2")),
                max_chars=min(int(args.get("max_chars", 1500)), 6000),
                source=args.get("source"),
                include_raw=bool(args.get("include_raw", False)),
                include_noise=bool(args.get("include_noise", False)),
            )
            return {"content": [{"type": "text", "text": text}]}

        if name == "memory_timeline":
            conds, params = [], []
            if args.get("source"):
                conds.append("source = ?")
                params.append(args["source"])
            if args.get("from_date"):
                ts = datetime.fromisoformat(args["from_date"]).replace(tzinfo=LOCAL_TZ).timestamp()
                conds.append("updated_at >= ?")
                params.append(ts)
            if args.get("to_date"):
                ts = datetime.fromisoformat(args["to_date"]).replace(tzinfo=LOCAL_TZ).timestamp() + 86400
                conds.append("updated_at < ?")
                params.append(ts)
            where = ("WHERE " + " AND ".join(conds)) if conds else ""
            limit = min(max(int(args.get("limit", 12)), 1), 30)
            rows = db.execute(
                "SELECT conversation_id, source, title, summary, tags, updated_at, "
                "(distill_mode='stale' or exists(select 1 from conversations c where c.id=d.conversation_id "
                "and (c.content_hash is not d.source_hash or c.updated_at>d.updated_at))) as stale "
                f"FROM l2_digests d {where} ORDER BY updated_at DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
            from memory_hub.core import provenance as _prov
            lines = []
            for r in rows:
                pnote = _prov.label_suffix(db, r['conversation_id'], r['source']) if r['source'] == 'claude-code' else ''
                lines.append(
                    f"- [{fmt_ts(r['updated_at'])} | {r['source']} | {'过期摘要，待重新提炼' if r['stale'] else '历史摘要'}] "
                    f"{r['title']} (id={r['conversation_id']})" + (f" {pnote}" if pnote else "") +
                    f"\n  {r['summary']}"
                )
            return {"content": [{"type": "text", "text": "\n".join(lines) or "No matching timeline items."}]}

        if name == "memory_drilldown":
            text = drilldown_conversation(
                db,
                conversation_id=str(args["conversation_id"]),
                around_seq=int(args["around_seq"]) if args.get("around_seq") is not None else None,
                window=min(max(int(args.get("window", 2)), 0), 8),
                max_chars=min(int(args.get("max_chars", 2500)), 8000),
                include_noise=bool(args.get("include_noise", False)),
            )
            return {"content": [{"type": "text", "text": text}]}

        if name == "memory_save":
            layer = str(args.get("layer", "L1")).upper()
            title = str(args.get("title", "")).strip()
            content = str(args.get("content", "")).strip()
            tags = str(args.get("tags", "")).strip()
            now = time.time()
            if layer not in ("L0","L1","L2") or not title or not content:raise ValueError("invalid note")
            supplied=str(args.get("key") or "").strip()
            slug=supplied or "note_"+uuid4().hex
            if len(slug)>128 or any(ord(x)<32 for x in slug):raise ValueError("bad key")
            db.execute("begin immediate")
            if supplied:
                sql = {
                    "L0": "select * from l0_profile where key=?",
                    "L1": "select * from l1_topics where id=?",
                    "L2": "select * from l2_digests where conversation_id=?",
                }[layer]
                before=db.execute(sql,("manual:"+slug if layer=="L2" else slug,)).fetchone()
                if before:
                    if args.get("expected_updated_at") is None:
                        raise ValueError("existing key, supply expected_updated_at="+str(before["updated_at"]))
                    if float(args["expected_updated_at"])!=before["updated_at"]:raise ValueError("stale note revision")
                    db.execute("insert into hub_note_log values(?,?,?,?)",(layer,slug,now,json.dumps(dict(before),ensure_ascii=False)))
            if layer == "L0":
                from memory_hub.core.hub_core import save_l0_profile
                save_l0_profile(
                    db, slug, f"{title}\n{content}", category=tags or "profile", source="mcp",
                    change_reason=str(args.get("reason") or args.get("change_reason") or "手工/用户记忆保存 L0")[:2000],
                    change_type="manual", updated_at=now, commit=False,
                )
            elif layer == "L1":
                db.execute(
                    """INSERT INTO l1_topics (id, title, category, summary, key_facts, source_conv_ids, updated_at)
                       VALUES (?, ?, ?, ?, '', '[]', ?)
                       ON CONFLICT(id) DO UPDATE SET title = excluded.title,
                         category = excluded.category, summary = excluded.summary,
                         updated_at = excluded.updated_at""",
                    (slug, title, tags or "note", content, now),
                )
            else:
                cid = f"manual:{slug}"
                db.execute(
                    """INSERT INTO conversations (id, source, external_id, title, url, created_at, updated_at, msg_count, char_count, content_hash)
                       VALUES (?, 'manual', ?, ?, '', ?, ?, 1, ?, 'manual')
                       ON CONFLICT(id) DO UPDATE SET title = excluded.title, updated_at = excluded.updated_at,
                         msg_count = excluded.msg_count, char_count = excluded.char_count, content_hash = 'manual'""",
                    (cid, slug, title, now, now, len(content)),
                )
                # Keep one real message row for manual L2 notes, so exact search
                # and drilldown use the same path as normal conversations.
                db.execute(
                    """INSERT INTO messages (conversation_id, external_id, seq, role, created_at, body)
                       VALUES (?, 'note', 0, 'note', ?, ?)
                       ON CONFLICT(conversation_id, external_id) DO UPDATE SET
                         role = 'note',
                         created_at = COALESCE(messages.created_at, excluded.created_at),
                         body = excluded.body""",
                    (cid, now, content),
                )
                db.execute(
                    """INSERT INTO l2_digests (conversation_id, source, title, summary, decisions, entities, tags, updated_at, source_hash, distill_mode, model)
                       VALUES (?, 'manual', ?, ?, '', '', ?, ?, 'manual', 'llm', 'manual')
                       ON CONFLICT(conversation_id) DO UPDATE SET title = excluded.title,
                         summary = excluded.summary, tags = excluded.tags,
                         updated_at = excluded.updated_at""",
                    (cid, title, content, tags, now),
                )
            db.commit()
            return {"content": [{"type": "text", "text": f"Saved to {layer} (id={slug}, updated_at={now})."}]}

        raise ValueError(f"Unknown tool: {name}")


def _log_mcp_call(name: str, ms: float, result, err=None) -> None:
    """Append a compact latency/zero-hit metric line (no query text, no memory content)."""
    try:
        from memory_hub import hub_config
        base = hub_config.PROFILES_DIR
        base.mkdir(exist_ok=True)
        logp = base / "mcp_calls.jsonl"
        try:
            if logp.exists() and logp.stat().st_size > 20 * 1024 * 1024:
                logp.replace(base / "mcp_calls.jsonl.1")
        except OSError:
            pass
        text, zero, fb = "", None, None
        if isinstance(result, dict):
            try:
                text = result["content"][0]["text"]
            except Exception:
                text = ""
            if name == "memory_events" and text.startswith("{"):
                try:
                    d = json.loads(text)
                    zero = len(d.get("hits") or []) == 0
                    fb = d.get("feedback_applied")
                except Exception as e:
                    hub_errors.warn("mcp.feedback_applied", e)
            elif name in ("memory_search_exact", "memory_recall", "memory_user_words", "memory_drilldown"):
                t = text.strip()
                zero = t.startswith("No matching") or t.startswith("未在") or '"hits": []' in t[:100] or '"hits":[]' in t[:100]
        from memory_hub.managers import hub_obs

        rid, stage = hub_obs.current_run_id()
        rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "run_id": rid, "tool": name,
               "ms": round(ms, 1), "ok": err is None, "out_chars": len(text), "zero": zero}
        if fb is not None:
            rec["feedback_applied"] = bool(fb)
        if err is not None:
            rec["error"] = str(err)[:200]
        with logp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        try:
            from memory_hub.core.hub_core import open_db
            from contextlib import closing

            with closing(open_db(hub_config.DB_PATH)) as obs_db:
                hub_obs.emit(obs_db, "mcp", name,
                             {"run_id": rid, "ok": err is None, "zero": zero, "ms": round(ms, 1)},
                             run_id=rid, ms=round(ms, 1))
        except Exception as e:
            hub_errors.warn("mcp.call_observe", e)
    except Exception as e:
        hub_errors.warn("mcp.call_log", e)


def handle_tool(db_path: Path, name: str, args: dict) -> dict:
    t0 = time.time()
    try:
        res = _handle_tool_impl(db_path, name, args)
    except Exception as exc:
        _log_mcp_call(name, (time.time() - t0) * 1000, None, err=exc)
        raise
    _log_mcp_call(name, (time.time() - t0) * 1000, res)
    return res


def send(obj: dict):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    from memory_hub import hub_config
    db_path = Path(sys.argv[1]) if len(sys.argv) > 1 else hub_config.DB_PATH
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = msg.get("id")
        if req_id is None:
            continue
        method = msg.get("method")
        try:
            if method == "initialize":
                from memory_hub import __version__ as SERVER_VERSION
                from memory_hub.server.cloud_server import negotiate_protocol

                res = {
                    "protocolVersion": negotiate_protocol((msg.get("params") or {}).get("protocolVersion") or ""),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "memory-hub", "version": SERVER_VERSION},
                }
            elif method == "ping":
                res = {}
            elif method == "tools/list":
                res = {"tools": available_tools()}
            elif method == "tools/call":
                p = msg.get("params") or {}
                res = handle_tool(db_path, p.get("name", ""), p.get("arguments") or {})
            else:
                raise ValueError(f"Unknown method: {method}")
            send({"jsonrpc": "2.0", "id": req_id, "result": res})
        except Exception as e:
            sys.stderr.write(f"[memory-hub] {type(e).__name__}: {str(e)[:300]}\n")
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "request failed"}})


if __name__ == "__main__":
    main()