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
low the run is skipped cleanly. The batch owns the coordinator lease once and
runs L2/event work in-process so child work units never re-acquire it.
"""
import argparse
import json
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
from memory_hub.pipeline import l2_run, reextract, state_maint  # noqa: E402
from memory_hub.pipeline.pipeline_common import event_backlog_cids, l2_backlog, mark_l2_pending_stale, other_runners  # noqa: E402
from memory_hub.core import hub_errors  # noqa: E402

DB = hub_config.DB_PATH
LOCK = hub_config.V21_AUTO_LOCK
STATUS = hub_config.PROFILES_DIR / "v21_auto_ops_state.json"
ALERTS = hub_config.ALERT_LOG
PY = sys.executable
MODEL = hub_config.MODEL_PRIMARY
FALLBACK = hub_config.MODEL_FALLBACK
_DEFAULT_DB = DB
_DEFAULT_LOCK = LOCK
_DEFAULT_STATUS = STATUS
_DEFAULT_ALERTS = ALERTS
STATUS_NAME = "v21_auto_ops_state.json"


def _paths() -> dict[str, Path]:
    db = Path(DB) if Path(DB) != Path(_DEFAULT_DB) else hub_config.DB_PATH
    lock = Path(LOCK) if Path(LOCK) != Path(_DEFAULT_LOCK) else hub_config.V21_AUTO_LOCK
    status = Path(STATUS) if Path(STATUS) != Path(_DEFAULT_STATUS) else hub_config.PROFILES_DIR / STATUS_NAME
    alerts = Path(ALERTS) if Path(ALERTS) != Path(_DEFAULT_ALERTS) else hub_config.ALERT_LOG
    return {"db": Path(db), "lock": Path(lock), "status": Path(status), "alerts": Path(alerts)}


def _primary_model() -> str:
    return MODEL or hub_config.MODEL_PRIMARY


def _fallback_model() -> str:
    return FALLBACK or hub_config.MODEL_FALLBACK


def _subprocess_env() -> dict[str, str]:
    env = hub_config.subprocess_env()
    paths = _paths()
    env["MEMORY_HUB_DB"] = str(paths["db"])
    env["MEMORY_HUB_DATA"] = str(hub_config.DATA_DIR)
    env["MEMORY_HUB_PROFILES"] = str(hub_config.PROFILES_DIR)
    env["MEMORY_HUB_ALERT_LOG"] = str(paths["alerts"])
    env["MEMORY_HUB_BACKUPS"] = str(hub_config.BACKUPS_DIR)
    env["MEMORY_HUB_INBOX"] = str(hub_config.INBOX_DIR)
    env["MEMORY_HUB_COORD_LOCK"] = str(hub_config.COORD_LOCK)
    env["MEMORY_HUB_COORD_OWNER"] = str(hub_config.COORD_OWNER)
    env["MEMORY_HUB_V21_LOCK"] = str(paths["lock"])
    env["MEMORY_HUB_INGEST_TRIGGER"] = str(hub_config.INGEST_TRIGGER)
    return env


def log(obj: dict) -> dict:
    rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), **obj}
    print(json.dumps(rec, ensure_ascii=False), flush=True)
    return rec


def alert(msg: str) -> None:
    path = _paths()["alerts"]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} Memory Hub 异常: {msg}\n")
    except OSError as exc:
        hub_errors.warn("auto_ops.alert", exc)


def mem_available_mb() -> int:
    return hub_config.mem_available_mb()


def _failed_result(marked: int, exc: Exception) -> dict:
    return {"rc": 1, "status": "failed", "processed": 0, "failed": 0, "marked": marked,
            "tail": f"{type(exc).__name__}: {str(exc)[:400]}"}


def _l2_work(db: sqlite3.Connection, a: argparse.Namespace, timeout: float = 900) -> dict:
    try:
        marked = mark_l2_pending_stale(db)
        argv = ["--limit", str(a.l2_limit), "--batch", str(min(4, a.l2_limit)),
                "--workers", str(a.workers), "--sleep", "2", "--order", "short",
                "--models", _primary_model(), "--fallback-models", _fallback_model(),
                "--db", str(_paths()["db"])]
        res = l2_run.run(argv, timeout_s=timeout)
    except Exception as exc:
        hub_errors.alert("auto_ops.l2_work", exc)
        alert(f"v21 auto-ops L2 runner error: {type(exc).__name__}: {str(exc)[:200]}")
        return _failed_result(locals().get("marked", 0), exc)
    rc = int(res.get("rc") or 0)
    status = str(res.get("status") or ("success" if rc == 0 else "failed"))
    tail = str(res.get("tail") or json.dumps(res, ensure_ascii=False))[-700:]
    if rc != 0 or status in ("failed", "timeout"):
        alert(f"v21 auto-ops L2 runner rc={rc} status={status}: {tail[-200:]}")
    return {**res, "rc": rc, "status": status, "tail": tail, "marked": marked,
            "processed": int(res.get("processed") or 0), "failed": int(res.get("failed") or 0)}


def run_l2_round(db: sqlite3.Connection, a: argparse.Namespace, timeout: float = 900) -> tuple[int, str, int]:
    res = _l2_work(db, a, timeout)
    return res["rc"], res["tail"], res["marked"]


def _event_work(db: sqlite3.Connection, a: argparse.Namespace, targets: list[str], timeout: float = 900) -> dict:
    try:
        cf = hub_config.PROFILES_DIR / "v21_auto_event_cids.json"
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text(json.dumps(targets, ensure_ascii=False), encoding="utf-8")
        argv = ["--model", _primary_model(), "--fallback-models", _fallback_model(),
                "--cids-file", str(cf), "--force", "--db", str(_paths()["db"])]
        res = reextract.run(argv, timeout_s=timeout)
    except Exception as exc:
        hub_errors.alert("auto_ops.event_work", exc)
        alert(f"v21 auto-ops event runner error: {type(exc).__name__}: {str(exc)[:200]}")
        return _failed_result(0, exc)
    rc = int(res.get("rc") or 0)
    status = str(res.get("status") or ("success" if rc == 0 else "failed"))
    tail = str(res.get("tail") or json.dumps(res, ensure_ascii=False))[-700:]
    if rc != 0 or status in ("failed", "timeout"):
        alert(f"v21 auto-ops event runner rc={rc} status={status}: {tail[-200:]}")
    return {**res, "rc": rc, "status": status, "tail": tail,
            "processed": int(res.get("processed") or 0), "failed": int(res.get("failed") or 0)}


def run_event_round(db: sqlite3.Connection, a: argparse.Namespace, targets: list[str], timeout: float = 900) -> tuple[int, str]:
    res = _event_work(db, a, targets, timeout)
    return res["rc"], res["tail"]


def daily_checks(db: sqlite3.Connection) -> dict:
    """Once per day: verify the latest backup restores cleanly and refresh the
    credential-pattern scan summary (pattern names/counts only, no secrets)."""
    today = time.strftime("%Y-%m-%d")
    env = _subprocess_env()
    out = {}
    if state_maint.get_marker(db, "last_restore_check") != today:
        try:
            p = subprocess.run([PY, "-m", "memory_hub.pipeline.backup_restore_check"],
                               cwd=str(hub_config.BASE_DIR), env=env, capture_output=True, text=True, timeout=240)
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
            p = subprocess.run([PY, "-m", "memory_hub.pipeline.secret_scan"],
                               cwd=str(hub_config.BASE_DIR), env=env, capture_output=True, text=True, timeout=240)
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
                               cwd=str(hub_config.BASE_DIR), env=env,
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
                               cwd=str(hub_config.BASE_DIR), env=env,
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


def _previous_zero_progress(status_path: Path) -> int:
    try:
        data = json.loads(status_path.read_text(encoding="utf-8"))
        return max(0, int(data.get("consecutive_zero_progress") or 0))
    except (OSError, ValueError, TypeError):
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--l2-limit", type=int, default=12)
    ap.add_argument("--event-limit", type=int, default=8)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--time-budget", type=int, default=2400)
    ap.add_argument("--skip-llm", action="store_true", help="maintenance/audit only")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = parse_args(argv)
    started = time.time()
    paths = _paths()
    from memory_hub.managers import hub_wake
    trigger = hub_wake.pending()

    try:
        lock_cm = hub_config.file_lock(paths["lock"], blocking=False)
        lock_cm.__enter__()
    except BlockingIOError:
        log({"phase": "skip", "status": "skipped", "reason": "auto-ops lock busy"})
        return 0
    try:
        runners = other_runners()
        if runners:
            log({"phase": "skip", "status": "skipped", "reason": "manual V2.1 runner active", "runners": runners[:3]})
            return 0
        amb = mem_available_mb()
        if amb < 150:
            log({"phase": "skip", "status": "skipped", "reason": "low memory", "mem_available_mb": amb})
            alert(f"v21 auto-ops skipped: low memory ({amb} MB available)")
            return 0

        db = hub_ingest.connect(paths["db"])
        try:
            ensure_l0_history(db)
            state_maint.ensure_ops_schema(db)
            event_build.ensure_event_schema(db)
            db.commit()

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
            db.commit()

            l2_before = l2_backlog(db)
            ev_before = len(event_backlog_cids(db, 1000))
            log({"phase": "start", "l2_pending_before": l2_before, "event_pending_before": ev_before})

            rounds = []
            had_failure = False
            had_timeout = False
            if not a.skip_llm and (l2_before or ev_before):
                for rnd in range(1, max(1, a.rounds) + 1):
                    if time.time() - started > a.time_budget:
                        break
                    l2_now = l2_backlog(db)
                    ev_targets = event_backlog_cids(db, a.event_limit)
                    ev_now = len(event_backlog_cids(db, 1000))
                    if not l2_now and not ev_now:
                        break
                    rec_r = {"round": rnd, "l2_before": l2_now, "events_before": ev_now,
                             "events_targeted": len(ev_targets)}
                    if l2_now:
                        work = _l2_work(db, a)
                        rc = work["rc"]
                        rec_r.update({"l2_rc": rc, "l2_status": work["status"],
                                      "l2_processed": work.get("processed", 0),
                                      "l2_failed": work.get("failed", 0),
                                      "stale_marked": work.get("marked", 0)})
                        if rc == 124 or work["status"] == "timeout":
                            had_timeout = True
                        elif rc != 0 or work["status"] == "failed":
                            had_failure = True
                        log({"phase": "l2_round_done", "round": rnd, "rc": rc, "status": work["status"],
                             "tail": work["tail"][-300:]})
                    if time.time() - started < a.time_budget:
                        ev_targets = event_backlog_cids(db, a.event_limit)
                        if ev_targets:
                            work = _event_work(db, a, ev_targets)
                            rc = work["rc"]
                            rec_r.update({"event_rc": rc, "event_status": work["status"],
                                          "events_attempted": len(ev_targets),
                                          "event_processed": work.get("processed", 0),
                                          "event_failed": work.get("failed", 0)})
                            if rc == 124 or work["status"] == "timeout":
                                had_timeout = True
                            elif rc != 0 or work["status"] == "failed":
                                had_failure = True
                            log({"phase": "event_round_done", "round": rnd, "rc": rc,
                                 "status": work["status"], "targets": len(ev_targets),
                                 "tail": work["tail"][-300:]})
                    rec_r["l2_after"] = l2_backlog(db)
                    rec_r["events_after"] = len(event_backlog_cids(db, 1000))
                    rounds.append(rec_r)
                    if (rec_r["l2_after"] >= rec_r["l2_before"]
                            and rec_r["events_after"] >= rec_r["events_before"]):
                        break

            try:
                maint = state_maint.maintain(db)
            except Exception as exc:
                db.rollback()
                maint = {"error": f"{type(exc).__name__}: {exc}"[:300]}
                alert(f"v21 auto-ops state maintenance failed: {exc}")
            log({"phase": "state_maintenance",
                 "changes": len(maint.get("state_changes") or []) if isinstance(maint, dict) else 0,
                 "l0": (maint.get("l0_current_status") or {}) if isinstance(maint, dict) else None,
                 "error": maint.get("error") if isinstance(maint, dict) else None})

            daily = daily_checks(db)
            if daily:
                log({"phase": "daily_checks", **daily})

            state_changed = bool(isinstance(maint, dict) and (
                maint.get("state_changes") or (maint.get("l0_current_status") or {}).get("changed")))
            did_work = bool(l2_before or ev_before or rounds or state_changed)
            embed_rc = None
            audit_tail = ""
            if did_work:
                try:
                    p = subprocess.run([PY, "-m", "memory_hub.core.embed_index"],
                                       cwd=str(hub_config.BASE_DIR), env=_subprocess_env(),
                                       capture_output=True, text=True, timeout=300)
                    embed_rc = p.returncode
                except subprocess.TimeoutExpired:
                    embed_rc = 124
                try:
                    p = subprocess.run([PY, "-m", "memory_hub.pipeline.audit"],
                                       cwd=str(hub_config.BASE_DIR), env=_subprocess_env(),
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
                db.commit()
                out = hub_config.PROFILES_DIR / "review_latest.md"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(hub_review.digest(db), encoding="utf-8")
            except Exception as e:
                try:
                    db.rollback()
                except sqlite3.Error as rb_exc:
                    hub_errors.warn("auto_ops.rollback", rb_exc)
                maint_error = f"{type(e).__name__}: {str(e)[:200]}"
                hub_errors.alert("auto_ops.manager_maintenance", e)
                alert(f"v21 auto-ops manager maintenance failed: {maint_error}")

            l2_after = l2_backlog(db)
            ev_after = len(event_backlog_cids(db, 1000))
            made_progress = (l2_after < l2_before) or (ev_after < ev_before)
            backlog_remaining = bool(l2_after or ev_after)
            zero_progress = bool(backlog_remaining and not made_progress)
            prev_streak = _previous_zero_progress(paths["status"])
            if zero_progress and not a.skip_llm:
                consecutive_zero_progress = prev_streak + 1
            elif not backlog_remaining:
                consecutive_zero_progress = 0
            elif a.skip_llm:
                consecutive_zero_progress = prev_streak
            else:
                consecutive_zero_progress = 0
            maintenance_error = maint.get("error") or maint_error
            if maintenance_error:
                had_failure = True
                status = "failed"
            elif a.skip_llm:
                status = "skipped"
            elif had_timeout:
                status = "timeout"
            elif had_failure:
                status = "failed"
            elif backlog_remaining and not made_progress:
                status = "no_progress"
            elif backlog_remaining:
                status = "partial"
            else:
                status = "success"
            retry_scheduled = False
            if backlog_remaining and not a.skip_llm:
                retry_cmd = hub_config.cli_cmd(
                    "auto", "--l2-limit", str(a.l2_limit), "--event-limit", str(a.event_limit),
                    "--workers", str(a.workers), "--rounds", "1", "--time-budget", "1200")
                retry_scheduled = hub_config.schedule_retry(retry_cmd, minutes=20)
                alert(f"v21 auto-ops backlog remains ({status}) after {len(rounds)} round(s): "
                      f"l2={l2_after}, events={ev_after}; zero_progress_streak={consecutive_zero_progress}; "
                      f"retry_scheduled={retry_scheduled}")
            summary = {
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "status": status,
                "progress": made_progress,
                "zero_progress": zero_progress,
                "consecutive_zero_progress": consecutive_zero_progress,
                "zero_progress_streak": consecutive_zero_progress,
                "had_failure": had_failure,
                "had_timeout": had_timeout,
                "l2_pending_before": l2_before, "l2_pending_after": l2_after,
                "event_pending_before": ev_before, "event_pending_after": ev_after,
                "rounds": rounds,
                "embed_rc": embed_rc,
                "state_changes": len(maint.get("state_changes") or []) if isinstance(maint, dict) else 0,
                "l0_changed": bool((maint.get("l0_current_status") or {}).get("changed"))
                if isinstance(maint, dict) else False,
                "l0_version": (maint.get("l0_current_status") or {}).get("version")
                if isinstance(maint, dict) else None,
                "daily_checks": daily,
                "maintenance_error": maintenance_error,
                "backlog_remaining": backlog_remaining,
                "retry_scheduled": retry_scheduled,
                "elapsed_s": round(time.time() - started, 1),
                "mem_available_mb": amb,
            }
            paths["status"].parent.mkdir(parents=True, exist_ok=True)
            paths["status"].write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            log({"phase": "done", **summary})
            if trigger and not backlog_remaining and status == "success":
                hub_wake.consume(expected=trigger)
            return 124 if status == "timeout" else int(status in ("failed", "no_progress"))
        finally:
            db.close()
    finally:
        lock_cm.__exit__(None, None, None)


def cli(argv: list[str] | None = None) -> int:
    from memory_hub.managers import hub_coord
    from memory_hub.llm.llm_session import opencode_host
    try:
        with hub_coord.batch_lease("distill"), opencode_host():
            return main(argv)
    except hub_coord.LeaseBusy:
        print(json.dumps({"phase": "skip", "status": "skipped", "reason": "distill lease busy"}), flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(cli())
