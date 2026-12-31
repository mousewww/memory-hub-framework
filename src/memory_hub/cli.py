#!/usr/bin/env python3
"""Unified cross-platform CLI for the Memory Hub framework.

Usage:
    python mh.py --init                 # create data dirs, show resolved paths
    python mh.py serve                  # HTTP + MCP server (:8765 by default)
    python mh.py sync -- --extra        # any job with passthrough args
    python mh.py tree | embed | health | backup | auto | l2 | events | audit ...

Same command works on Windows and Linux; behavior is driven by .env / env vars.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from memory_hub.core import hub_errors

SRC = Path(__file__).resolve().parent
ROOT = SRC.parent.parent
from memory_hub import hub_config  # noqa: E402

JOBS: dict[str, tuple[str, list[str]]] = {
    "serve": ("memory_hub.server.cloud_server", []),
    "mcp": ("memory_hub.server.mcp_server", []),
    "query": ("memory_hub.core.hub_query", []),
    "sync": ("memory_hub.pipeline.sync_cloud", []),
    "sync-cc": ("examples.adapters.claude_code.cc_sync", []),
    "upload-cc": ("examples.adapters.claude_code.snapshot_cc", []),
    "tree": ("memory_hub.core.memory_tree", ["build"]),
    "embed": ("memory_hub.core.embed_index", []),
    "health": ("memory_hub.pipeline.health_check", []),
    "backup": ("memory_hub.pipeline.backup_db", []),
    "backup-check": ("memory_hub.pipeline.backup_restore_check", []),
    "auto": ("memory_hub.pipeline.auto_ops", []),
    "l2": ("memory_hub.pipeline.l2_run", []),
    "l2-orchestrator": ("memory_hub.pipeline.l2_orchestrator", []),
    "events": ("memory_hub.events.event_build", []),
    "reextract": ("memory_hub.pipeline.reextract", []),
    "audit": ("memory_hub.pipeline.audit", []),
    "qc": ("memory_hub.pipeline.l2_qc_auto", []),
    "report": ("memory_hub.pipeline.mcp_report", []),
    "secret-scan": ("memory_hub.pipeline.secret_scan", []),
    "snapshot": ("memory_hub.pipeline.finish_snapshot", []),
    "stats": ("memory_hub.core.hub_facade", ["stats"]),
}


def _rust_bin() -> str | None:
    override = os.environ.get("MEMORY_HUB_RUST_BIN")
    cands = [override] if override else []
    cands += [
        str(ROOT / "rust" / "target" / "release" / "hub-rs"),
        str(ROOT / "rust" / "target" / "debug" / "hub-rs"),
    ]
    for cand in cands:
        if not cand:
            continue
        for path in (cand, cand + ".exe"):
            if Path(path).is_file():
                return path
    return None


def show_config() -> None:
    hub_config.ensure_dirs()
    fields = {
        "root": ROOT,
        "src": SRC,
        "data": hub_config.DATA_DIR,
        "db": hub_config.DB_PATH,
        "inbox": hub_config.INBOX_DIR,
        "backups": hub_config.BACKUP_DAILY_DIR,
        "profiles": hub_config.PROFILES_DIR,
        "host": hub_config.HOST,
        "port": hub_config.PORT,
        "token_set": bool(hub_config.TOKEN),
        "model_set": bool(hub_config.MODEL_PRIMARY),
        "embed_set": bool(hub_config.EMBED_KEY),
        "windows": hub_config.is_windows(),
        "systemd": hub_config.has_systemd(),
    }
    for k, v in fields.items():
        print(f"{k:12} = {v}")


def _review(extra: list[str]) -> int:
    """Generate/confirm the human review digest.

    extra: [--collect] [--notify] [--answer ID confirm|reject] [--note TEXT]
    """
    import argparse
    from memory_hub.managers import hub_review
    from memory_hub.core.hub_core import open_db
    from contextlib import closing

    ap = argparse.ArgumentParser(prog="mh.py review")
    ap.add_argument("--collect", action="store_true", help="collect uncertain signals first")
    ap.add_argument("--notify", action="store_true", help="send digest via MEMORY_HUB_ALERT_WEBHOOK")
    ap.add_argument("--answer", nargs=2, metavar=("ID", "VERDICT"))
    ap.add_argument("--note", default="")
    a = ap.parse_args(extra)
    from memory_hub.managers import hub_coord
    with closing(open_db(hub_config.DB_PATH)) as db:
        hub_review.ensure_schema(db, commit=True)
        if a.collect:
            print(json.dumps(hub_review.collect_signals(db), ensure_ascii=False))
        if a.answer:
            try:
                with hub_coord.batch_lease("review"):
                    print(json.dumps(hub_review.answer(db, int(a.answer[0]), a.answer[1], a.note), ensure_ascii=False))
            except hub_coord.LeaseBusy:
                print(json.dumps({"phase": "skip", "reason": "another manager busy"}))
        text = hub_review.digest(db)
        out = hub_config.PROFILES_DIR / "review_latest.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        print(text)
        if a.notify and "待确认：" not in text:
            try:
                from memory_hub.pipeline import health_check
                print("notify:", health_check.notify("Memory Hub 待确认清单：" + text[:300]))
            except Exception as exc:
                print("notify failed:", type(exc).__name__)
    return 0


def _critic(extra: list[str]) -> int:
    """Manager C: re-verify pending profile-level changes against conversations."""
    from memory_hub.managers import hub_critic
    from memory_hub.core.hub_core import open_db
    from contextlib import closing
    ap = argparse.ArgumentParser(prog="mh.py critic")
    ap.add_argument("--item", type=int, default=0)
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--agent", action="store_true",
                    help="enable read-only critic agent for unsure items (or MEMORY_HUB_CRITIC_AGENT=1)")
    a = ap.parse_args(extra)
    from memory_hub.managers import hub_coord
    use_agent = True if a.agent else None
    try:
        with hub_coord.batch_lease("critic"):
            with closing(open_db(hub_config.DB_PATH)) as db:
                res = (hub_critic.verify_item(db, a.item, notify=not a.no_notify, use_agent=use_agent)
                       if a.item else hub_critic.review_pending(db, notify=not a.no_notify, use_agent=use_agent))
    except hub_coord.LeaseBusy:
        res = {"phase": "skip", "reason": "another manager busy"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _profile(extra: list[str]) -> int:
    """Show the two default profile blocks injected into normal chat."""
    from memory_hub.managers import hub_profile
    from memory_hub.core.hub_core import open_db
    from contextlib import closing
    ap = argparse.ArgumentParser(prog="mh.py profile")
    ap.parse_args(extra)
    with closing(open_db(hub_config.DB_PATH)) as db:
        ctx = hub_profile.default_context(db)
    print("== 长期画像 core_profile ==")
    print(ctx["core_profile"] or "(空)")
    print("\n" + hub_profile.render_focus_block(ctx["recent_focus"]) or "近期关注：(空)")
    return 0


def _migrate() -> int:
    """Additively initialize/upgrade the SQLite schema (never drops tables)."""
    from memory_hub import hub_schema
    from memory_hub.core.hub_core import open_db
    from contextlib import closing

    with closing(open_db(hub_config.DB_PATH)) as db:
        print(json.dumps(hub_schema.ensure_schema(db), ensure_ascii=False, indent=2))
    return 0


def _growth(extra: list[str]) -> int:
    """Harvest implicit growth signals and print the zero-effort digest."""
    import argparse
    from memory_hub.managers import hub_growth
    from memory_hub.core.hub_core import open_db
    from contextlib import closing

    ap = argparse.ArgumentParser(prog="mh.py growth")
    ap.add_argument("--log", type=Path, default=None, help="optional mcp_calls.jsonl path")
    a = ap.parse_args(extra)
    with closing(open_db(hub_config.DB_PATH)) as db:
        res = hub_growth.harvest_all(db)
        if a.log:
            res["mcp"] = hub_growth.harvest_mcp_log(db, a.log)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        print(hub_growth.digest(db))
    return 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception as e:
        hub_errors.warn("cli.stderr_encoding", e)
    ap = argparse.ArgumentParser(description="Memory Hub framework CLI")
    ap.add_argument("--init", action="store_true", help="create data directories and print resolved config")
    ap.add_argument("--config", action="store_true", help="alias for --init")
    ap.add_argument("job", nargs="?", choices=sorted(JOBS) + ["review", "critic", "profile", "growth", "migrate", "backup-prune"], help="job to run")
    ap.add_argument("extra", nargs=argparse.REMAINDER, help="arguments passed to the job (use -- separator)")
    args = ap.parse_args()

    if args.init or args.config or not args.job:
        show_config()
        if not args.job:
            print("\nJobs:", ", ".join(sorted(JOBS) + ["review", "critic", "profile", "growth", "migrate", "backup-prune"]))
        return 0

    hub_config.ensure_dirs()
    extra = args.extra[1:] if args.extra and args.extra[0] == "--" else args.extra
    if args.job == "review":
        return _review(extra)
    if args.job == "critic":
        return _critic(extra)
    if args.job == "profile":
        return _profile(extra)
    if args.job == "migrate":
        return _migrate()
    if args.job == "growth":
        return _growth(extra)
    if args.job == "backup-prune":
        module = "memory_hub.pipeline.backup_prune"
        default_args = []
    else:
        if os.environ.get("MEMORY_HUB_IMPL", "").lower() == "rust" and args.job in ("health", "secret-scan"):
            rust = _rust_bin()
            if rust:
                return subprocess.call([rust, args.job, *extra], cwd=str(ROOT))
        module, default_args = JOBS[args.job]
    cmd = [sys.executable, "-m", module, *default_args, *extra]
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    src_parent = str(SRC.parent)
    env["PYTHONPATH"] = src_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.call(cmd, cwd=str(ROOT), env=env)


if __name__ == "__main__":
    sys.exit(main())
