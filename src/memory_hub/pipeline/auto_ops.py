#!/usr/bin/env python3
"""Automatic incremental maintenance for Memory Hub V2.1.

Run by memory-hub-v21-auto.timer (every 3 hours, Persistent). Each run is
bounded and memory-safe (<=2 opencode clients for L2, 1 for events):

  1. detect backlog: non-fresh/outdated/stale L2 digests and new/changed
     conversations whose events are missing or extracted from an older hash
  2. up to --rounds bounded passes: distill <=--l2-limit conversations
     (shortest first, checkpoints kept) + (re)extract events for
     <=--event-limit changed conversations; stops when backlog is empty or the
     time budget is reached; alerts if backlog still remains
  3. deterministic state maintenance (onboarding / resignation / moving) and
     versioned L0 `current_status` update with factual change reasons
  4. daily: backup restore drill + credential-pattern scan summary
  5. refresh L2 vectors and audit events
  6. write a JSON status record to profiles/v21_auto_ops_state.json

A flock prevents overlap; if a manual V2.1 runner is active or MemAvailable is
low the run is skipped cleanly.
"""
import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
from memory_hub.events import event_build  # noqa: E402
from memory_hub.core import hub_ingest  # noqa: E402
from memory_hub.core.hub_core import ensure_l0_history  # noqa: E402
from memory_hub.pipeline import state_maint  # noqa: E402
from memory_hub.pipeline.pipeline_common import event_backlog_cids, l2_backlog, mark_l2_pending_stale, other_runners  # noqa: E402
from memory_hub.core import hub_errors

DB = hub_config.DB_PATH
LOCK = hub_config.V21_AUTO_LOCK
STATUS = hub_config.PROFILES_DIR / "v21_auto_ops_state.json"
ALERTS = hub_config.ALERT_LOG
PY = sys.executable
MODEL = hub_config.MODEL_PRIMARY
FALLBACK = hub_config.MODEL_FALLBACK


def log(obj):
    rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), **obj}
    print(json.dumps(rec, ensure_ascii=False), flush=True)
    return rec


def alert(msg):
    try:
        with ALERTS.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} Memory Hub 异常: {msg}\n")
    except OSError:
        pass


def mem_available_mb():
    return hub_config.mem_available_mb()


def run_l2_round(db, a, timeout=900):
    marked = mark_l2_pending_stale(db)
    cmd = [PY, "-m", "memory_hub.pipeline.l2_run", "--limit", str(a.l2_limit),
           "--batch", str(min(4, a.l2_limit)), "--workers", str(a.workers), "--sleep", "2",
           "--order", "short", "--models", MODEL, "--fallback-models", FALLBACK]
    try:
        p = subprocess.run(cmd, cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(), capture_output=True, text=True, timeout=timeout)
        tail = ((p.stdout or "") + "\n" + (p.stderr or ""))[-700:]
        if p.returncode != 0:
            alert(f"v21 auto-ops L2 runner rc={p.returncode}: {tail[-200:]}")
        return p.returncode, tail, marked
    except subprocess.TimeoutExpired:
        alert("v21 auto-ops L2 runner timed out (checkpoints saved)")
        return 124, "", marked


def run_event_round(db, a, targets, timeout=900):
    cf = hub_config.PROFILES_DIR / "v21_auto_event_cids.json"
    cf.write_text(json.dumps(targets, ensure_ascii=False), encoding="utf-8")
    cmd = [PY, "-m", "memory_hub.pipeline.reextract", "--model", MODEL, "--fallback-models", FALLBACK,
           "--cids-file", str(cf), "--force"]
    try:
        p = subprocess.run(cmd, cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(), capture_output=True, text=True, timeout=timeout)
        tail = ((p.stdout or "") + "\n" + (p.stderr or ""))[-700:]
        if p.returncode != 0:
            alert(f"v21 auto-ops event runner rc={p.returncode}: {tail[-200:]}")
        return p.returncode, tail
    except subprocess.TimeoutExpired:
        alert("v21 auto-ops event runner timed out")
        return 124, ""


def daily_checks(db):
    """Once per day: verify the latest backup restores cleanly and refresh the
    credential-pattern scan summary (pattern names/counts only, no secrets)."""
    today = time.strftime("%Y-%m-%d")
    out = {}
    if state_maint.get_marker(db, "last_restore_check") != today:
        try:
            p = subprocess.run([PY, "-m", "memory_hub.pipeline.backup_restore_check"], cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(),
                               capture_output=True, text=True, timeout=240)
            out["restore_check_rc"] = p.returncode
            if p.returncode != 0:
                alert(f"v21 auto-ops backup restore check failed rc={p.returncode}")
        except Exception as exc:
            out["restore_check_rc"] = "error"
            alert(f"v21 auto-ops backup restore check error: {exc}")
        state_maint.set_marker(db, "last_restore_check", today)
        db.commit()
    if state_maint.get_marker(db, "last_secret_scan") != today:
        try:
            p = subprocess.run([PY, "-m", "memory_hub.pipeline.secret_scan"], cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(),
                               capture_output=True, text=True, timeout=240)
            if p.returncode == 0:
                try:
                    data = json.loads(p.stdout or "{}")
                    summary = {k: {"messages": v.get("messages"), "conversations": v.get("conversations"),
                                   "by_source": v.get("by_source")} for k, v in data.items()}
                    (hub_config.PROFILES_DIR / "secret_scan_latest.json").write_text(
                        json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "summary": summary},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
                    out["secret_scan"] = {k: v.get("messages") for k, v in data.items() if v.get("messages")}
                except Exception as e:
                    hub_errors.warn("auto_ops.secret_scan", e)
            else:
                alert(f"v21 auto-ops secret scan rc={p.returncode}")
        except Exception as exc:
            alert(f"v21 auto-ops secret scan error: {exc}")
        state_maint.set_marker(db, "last_secret_scan", today)
        db.commit()
    if state_maint.get_marker(db, "last_mcp_report") != today:
        try:
            p = subprocess.run([PY, "-m", "memory_hub.pipeline.mcp_report"],
                               cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(),
                               capture_output=True, text=True, timeout=60)
            out["mcp_report_rc"] = p.returncode
            if p.returncode != 0:
                alert(f"v21 auto-ops mcp report rc={p.returncode}")
        except Exception as exc:
            out["mcp_report_rc"] = "error"
            alert(f"v21 auto-ops mcp report error: {exc}")
        state_maint.set_marker(db, "last_mcp_report", today)
        db.commit()
    week = time.strftime("%G-W%V")
    if state_maint.get_marker(db, "last_l2_qc_week") != week:
        try:
            p = subprocess.run([PY, "-m", "memory_hub.pipeline.l2_qc_auto"],
                               cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(),
                               capture_output=True, text=True, timeout=180)
            out["l2_qc_rc"] = p.returncode
            try:
                q = json.loads((p.stdout or "").strip().splitlines()[-1])
                out["l2_qc"] = {k: q.get(k) for k in ("sampled", "quotes_invalid", "hard_failures", "flag_counts")}
            except Exception as e:
                hub_errors.warn("auto_ops.l2_qc", e)
            if p.returncode != 0:
                alert(f"v21 auto-ops L2 QC hard failures rc={p.returncode}: {(p.stdout or '')[-200:]}")
        except Exception as exc:
            out["l2_qc_rc"] = "error"
            alert(f"v21 auto-ops L2 QC error: {exc}")
        state_maint.set_marker(db, "last_l2_qc_week", week)
        db.commit()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--l2-limit", type=int, default=12)
    ap.add_argument("--event-limit", type=int, default=8)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--time-budget", type=int, default=2400)
    ap.add_argument("--skip-llm", action="store_true", help="maintenance/audit only")
    a = ap.parse_args()
    started = time.time()
    from memory_hub.managers import hub_coord
    hub_coord.consume_trigger()

    try:
        lock_cm = hub_config.file_lock(LOCK, blocking=False)
        lock_cm.__enter__()
    except BlockingIOError:
        log({"phase": "skip", "reason": "auto-ops lock busy"})
        return 0
    try:
        runners = other_runners()
        if runners:
            log({"phase": "skip", "reason": "manual V2.1 runner active", "runners": runners[:3]})
            return 0
        amb = mem_available_mb()
        if amb < 150:
            log({"phase": "skip", "reason": "low memory", "mem_available_mb": amb})
            alert(f"v21 auto-ops skipped: low memory ({amb} MB available)")
            return 0

        db = hub_ingest.connect(DB)
        ensure_l0_history(db)
        state_maint.ensure_ops_schema(db)
        event_build.ensure_event_schema(db)

        if state_maint.get_marker(db, "event_conv_state_backfill_done") != "1":
            n = event_build.ensure_event_conv_state(db, backfill=True)
            state_maint.set_marker(db, "event_conv_state_backfill_done", "1")
            db.commit()
            log({"phase": "event_state_backfill", "rows": n})

        missing = [r[0] for r in db.execute(
            "select c.id from conversations c where not exists (select 1 from l2_digests d where d.conversation_id=c.id)"
        ).fetchall()]
        for cid in missing:
            try:
                hub_ingest.refresh(db, cid, True)
            except Exception as exc:
                log({"phase": "l2_missing_refresh_error", "cid": cid, "error": str(exc)[:200]})
        if missing:
            db.commit()

        l2_before = l2_backlog(db)
        ev_before = len(event_backlog_cids(db, 1000))
        log({"phase": "start", "l2_pending_before": l2_before, "event_pending_before": ev_before})

        rounds = []
        if not a.skip_llm and (l2_before or ev_before):
            for rnd in range(1, max(1, a.rounds) + 1):
                if time.time() - started > a.time_budget:
                    break
                l2_now = l2_backlog(db)
                ev_now = event_backlog_cids(db, a.event_limit)
                if not l2_now and not ev_now:
                    break
                rec_r = {"round": rnd, "l2_before": l2_now, "events_targeted": len(ev_now)}
                if l2_now:
                    rc, tail, marked = run_l2_round(db, a)
                    rec_r["l2_rc"] = rc
                    rec_r["stale_marked"] = marked
                    log({"phase": "l2_round_done", "round": rnd, "rc": rc, "tail": tail[-300:]})
                if time.time() - started < a.time_budget:
                    ev_targets = event_backlog_cids(db, a.event_limit)
                    if ev_targets:
                        rc, tail = run_event_round(db, a, ev_targets)
                        rec_r["event_rc"] = rc
                        rec_r["events_attempted"] = len(ev_targets)
                        log({"phase": "event_round_done", "round": rnd, "rc": rc,
                             "targets": len(ev_targets), "tail": tail[-300:]})
                rec_r["l2_after"] = l2_backlog(db)
                rec_r["events_after"] = len(event_backlog_cids(db, 1000))
                rounds.append(rec_r)
                if rec_r["l2_after"] == rec_r["l2_before"] and rec_r["events_after"] == ev_before and rnd >= 1:
                    # no progress at all this round: stop looping
                    break

        try:
            maint = state_maint.maintain(db)
        except Exception as exc:
            maint = {"error": str(exc)[:300]}
            alert(f"v21 auto-ops state maintenance failed: {exc}")
        log({"phase": "state_maintenance",
             "changes": len(maint.get("state_changes") or []) if isinstance(maint, dict) else 0,
             "l0": (maint.get("l0_current_status") or {}) if isinstance(maint, dict) else None,
             "error": maint.get("error") if isinstance(maint, dict) else None})

        daily = daily_checks(db)
        if daily:
            log({"phase": "daily_checks", **daily})

        state_changed = bool(isinstance(maint, dict) and (maint.get("state_changes") or (maint.get("l0_current_status") or {}).get("changed")))
        did_work = bool(l2_before or ev_before or rounds or state_changed)
        embed_rc = None
        audit_tail = ""
        if did_work:
            try:
                p = subprocess.run([PY, "-m", "memory_hub.core.embed_index"],
                                   cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(),
                                   capture_output=True, text=True, timeout=300)
                embed_rc = p.returncode
            except subprocess.TimeoutExpired:
                embed_rc = 124
            try:
                p = subprocess.run([PY, "-m", "memory_hub.pipeline.audit"],
                                   cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(),
                                   capture_output=True, text=True, timeout=120)
                audit_tail = (p.stdout or "")[-400:]
            except subprocess.TimeoutExpired:
                audit_tail = "audit timeout"

        maint_error = None
        try:
            from memory_hub.managers import hub_critic, hub_growth, hub_profile, hub_review
            hub_profile.expire_stale(db)
            hub_critic.review_pending(db)
            hub_review.collect_signals(db)
            if hub_config.GROWTH_ENABLED:
                hub_growth.harvest_all(db)
            (hub_config.PROFILES_DIR / "review_latest.md").write_text(
                hub_review.digest(db), encoding="utf-8")
        except Exception as e:
            maint_error = f"{type(e).__name__}: {str(e)[:200]}"
            hub_errors.alert("auto_ops.manager_maintenance", e)
            alert(f"v21 auto-ops manager maintenance failed: {maint_error}")
        l2_after = l2_backlog(db)
        ev_after = len(event_backlog_cids(db, 1000))
        retry_scheduled = False
        if (l2_after or ev_after) and not a.skip_llm:
            retry_scheduled = hub_config.schedule_retry(
                [PY, "-m", "memory_hub.pipeline.auto_ops", "--l2-limit", str(a.l2_limit),
                 "--event-limit", str(a.event_limit), "--workers", str(a.workers),
                 "--rounds", "1", "--time-budget", "1200"], minutes=20)
            alert(f"v21 auto-ops backlog remains after {len(rounds)} round(s): l2={l2_after}, events={ev_after}; retry_scheduled={retry_scheduled}")
        summary = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "l2_pending_before": l2_before, "l2_pending_after": l2_after,
            "event_pending_before": ev_before, "event_pending_after": ev_after,
            "rounds": rounds,
            "embed_rc": embed_rc,
            "state_changes": len(maint.get("state_changes") or []) if isinstance(maint, dict) else 0,
            "l0_changed": bool((maint.get("l0_current_status") or {}).get("changed")) if isinstance(maint, dict) else False,
            "l0_version": (maint.get("l0_current_status") or {}).get("version") if isinstance(maint, dict) else None,
            "daily_checks": daily,
            "maintenance_error": maint_error,
            "backlog_remaining": bool(l2_after or ev_after),
            "retry_scheduled": retry_scheduled,
            "elapsed_s": round(time.time() - started, 1),
            "mem_available_mb": amb,
        }
        STATUS.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        log({"phase": "done", **summary})
        if not summary["backlog_remaining"]:
            from memory_hub.managers import hub_wake
            hub_wake.consume()
        db.close()
        return 0
    finally:
        lock_cm.__exit__(None, None, None)


if __name__ == "__main__":
    from memory_hub.managers import hub_coord
    from memory_hub.llm.llm_session import opencode_host
    try:
        with hub_coord.batch_lease("distill"), opencode_host():
            rc = main()
    except hub_coord.LeaseBusy:
        print(json.dumps({"phase": "skip", "reason": "distill lease busy"}), flush=True)
        rc = 0
    sys.exit(rc)
