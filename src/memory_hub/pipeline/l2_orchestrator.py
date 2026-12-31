#!/usr/bin/env python3
"""Resumable V2.1 T4 orchestrator: run LLM L2 re-distillation until every non-manual
digest is fresh, retry blocked/stale rows once, then refresh vectors and write the
post-T4 verification snapshot. Designed to run under systemd (auto-resumes after
reboots; segment checkpoints live in l2_segment_checkpoints).
"""
import json, sqlite3, subprocess, sys, time
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
DB = hub_config.DB_PATH
PY = sys.executable
MODEL = hub_config.MODEL_PRIMARY
FALLBACK = hub_config.MODEL_FALLBACK
VEC_MODEL = hub_config.MODEL_FALLBACK or hub_config.MODEL_PRIMARY
T4_DONE = hub_config.PROFILES_DIR / "v21_t4_done.json"


def log(obj):
    print(json.dumps({"at": time.strftime("%F %T"), **obj}, ensure_ascii=False), flush=True)


from memory_hub.pipeline.pipeline_common import l2_counts as counts, mark_l2_pending_stale as mark_nonfresh_stale  # noqa: E402


def clear_blocked_attempts():
    db = sqlite3.connect(str(DB), timeout=60)
    n = db.execute("delete from l2_distill_attempts where cid in "
                   "(select conversation_id from l2_digests where distill_mode='stale')").rowcount
    db.commit()
    db.close()
    return n


def _counts():
    db = sqlite3.connect(str(DB), timeout=60)
    try:
        return counts(db)
    finally:
        db.close()


def _mark_nonfresh_stale():
    db = sqlite3.connect(str(DB), timeout=60)
    try:
        return mark_nonfresh_stale(db)
    finally:
        db.close()


def run_runner(workers: int, batch: int) -> int:
    from memory_hub.core import hub_errors
    from memory_hub.pipeline import l2_run

    argv = ["--batch", str(batch), "--workers", str(workers),
            "--sleep", "5", "--limit", "0", "--order", "short",
            "--models", MODEL, "--fallback-models", FALLBACK, "--db", str(DB)]
    try:
        return l2_run.main(argv)
    except Exception as exc:
        hub_errors.warn("l2_orchestrator.runner", exc)
        return 1


def main():
    workers = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    batch = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    clear_rounds = 0
    no_progress = 0
    api_pauses = 0
    while True:
        c = _counts()
        log({"phase": "loop", **c, "clear_rounds": clear_rounds})
        if c["stale"] == 0 and c["pending"] == 0 and c["outdated"] == 0:
            break
        if c["stale"] == 0 and (c["pending"] > 0 or c["outdated"] > 0):
            n = _mark_nonfresh_stale()
            log({"phase": "mark_pending_or_outdated_stale", "rows": n})
            continue
        if c["blocked"] >= c["stale"] and c["blocked"] > 0:
            if clear_rounds >= 2:
                log({"phase": "stop", "reason": "only blocked stale rows remain after retries", **c})
                return 4
            n = clear_blocked_attempts()
            clear_rounds += 1
            log({"phase": "clear_blocked_attempts", "rows": n, "round": clear_rounds})
            continue
        before = c["stale"]
        rc = run_runner(workers, batch)
        after = _counts()
        log({"phase": "runner_exit", "rc": rc, **after})
        if after["stale"] == 0 and after["pending"] == 0 and after["outdated"] == 0:
            break
        if after["stale"] < before:
            no_progress = 0
        else:
            no_progress += 1
        if rc == 3:
            api_pauses += 1
            log({"phase": "api_pause", "sleep": 120, "api_pauses": api_pauses})
            if api_pauses >= 12:
                log({"phase": "stop", "reason": "model/API unavailable repeatedly"})
                return 3
            time.sleep(120)
            continue
        api_pauses = 0
        if no_progress >= 3:
            log({"phase": "stop", "reason": "no progress after 3 runner passes", **after})
            return 5
        time.sleep(5)
    # Finalize: vectors, snapshot, audit, marker, restore daily timer
    rc_vec = subprocess.call([PY, "-m", "memory_hub.core.embed_index"], cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env())
    log({"phase": "embed_index", "rc": rc_vec})
    rc_snap = subprocess.call([PY, "-m", "memory_hub.pipeline.finish_snapshot"], cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env())
    log({"phase": "snapshot", "rc": rc_snap})
    rc_audit = subprocess.call([PY, "-m", "memory_hub.pipeline.audit"], cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env())
    log({"phase": "audit_nonapply", "rc": rc_audit})
    final = _counts()
    T4_DONE.write_text(json.dumps({"at": time.strftime("%F %T"), **final}, ensure_ascii=False, indent=2), encoding="utf-8")
    log({"phase": "DONE", **final})
    return 0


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
