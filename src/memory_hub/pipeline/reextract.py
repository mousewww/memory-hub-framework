#!/usr/bin/env python3
"""Resumable T7 re-extraction runner for the V2.1 target conversation set.

    python3 reextract.py --model "$MEMORY_HUB_MODEL" --shard-index 0 --shard-count 2

Progress lives in table event_reextract_v21 so restarting skips completed ids.
Failures are appended to profiles/v21_reextract_failures.jsonl and leave the id
eligible for a later retry. Three consecutive failures stop the worker (exit 3)
so an unavailable/quota-limited model can be reported instead of silently
switching models.
"""
import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR

from memory_hub.events import event_build  # noqa: E402
from memory_hub.llm import hub_llm  # noqa: E402
from memory_hub.core.hub_ingest import connect  # noqa: E402

STATE_SQL = """create table if not exists event_reextract_v21(
    cid text primary key, at real, status text, kept integer, dropped integer, model text, note text)"""

FAIL_LOG = hub_config.PROFILES_DIR / "v21_reextract_failures.jsonl"
_DEFAULT_FAIL_LOG = FAIL_LOG


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=hub_config.DB_PATH)
    ap.add_argument("--targets-file", type=Path, default=hub_config.PROFILES_DIR / "v21_reextract_targets.json")
    ap.add_argument("--model", default=hub_config.MODEL_PRIMARY)
    ap.add_argument("--fallback-models", default=hub_config.MODEL_FALLBACK)
    ap.add_argument("--shard-index", type=int, default=0)
    ap.add_argument("--shard-count", type=int, default=1)
    ap.add_argument("--limit", type=int, default=0, help="process at most N remaining ids from this shard (0=all)")
    ap.add_argument("--cids-file", type=Path, default=None, help="optional JSON list of conversation ids to process")
    ap.add_argument("--force", action="store_true", help="also re-extract ids already marked done")
    return ap


def _fail_log_path(fail_log: Path | None) -> Path:
    if fail_log is not None:
        return Path(fail_log)
    if Path(FAIL_LOG) != Path(_DEFAULT_FAIL_LOG):
        return Path(FAIL_LOG)
    return hub_config.PROFILES_DIR / "v21_reextract_failures.jsonl"


def run(argv: list[str] | None = None, *, timeout_s: float | None = None,
        llm: dict | None = None, fail_log: Path | None = None) -> dict:
    """Run one re-extraction work unit in-process without acquiring the global lease."""
    a = _parser().parse_args(argv)
    data: dict = {}
    if a.cids_file is not None:
        all_ids = json.loads(a.cids_file.read_text(encoding="utf-8"))
    else:
        data = json.loads(a.targets_file.read_text(encoding="utf-8"))
        all_ids = data["all"]
    if not isinstance(all_ids, list):
        raise ValueError("cids/targets must be a JSON list")
    pilot = set(data.get("pilot") or []) if data else set()
    db = connect(a.db)
    try:
        db.execute(STATE_SQL)
        db.commit()
        done = {r[0] for r in db.execute("select cid from event_reextract_v21 where status='done'")}
        picked = []
        for i, cid in enumerate(all_ids):
            if i % a.shard_count != a.shard_index:
                continue
            if cid in done and not a.force:
                continue
            picked.append(cid)
        if a.limit > 0:
            picked = picked[:a.limit]
        print(f"[v21-reextract] model={a.model} shard={a.shard_index}/{a.shard_count} "
              f"picked={len(picked)} done_total={len(done)}", file=sys.stderr, flush=True)
        fallbacks = [m.strip() for m in a.fallback_models.split(",") if m.strip()]
        if llm is None:
            llm = hub_llm.pipeline_llm(a.model, fallbacks)
        deadline = time.monotonic() + timeout_s if timeout_s else None
        flog = _fail_log_path(fail_log)
        consec_fail = 0
        processed = failed = 0
        rc = 0
        status: str | None = None
        for n, cid in enumerate(picked, 1):
            if deadline is not None and time.monotonic() >= deadline:
                rc, status = 124, "timeout"
                break
            row = db.execute("select title from conversations where id=?", (cid,)).fetchone()
            title = row[0] if row else cid
            stats = None
            err = None
            for attempt in range(3):
                try:
                    hub_llm.reset_models_used()
                    stats = event_build.build(db, [(cid, title)], llm, force=True)
                    break
                except sqlite3.OperationalError as exc:
                    err = str(exc)
                    if "locked" in err.lower() or "busy" in err.lower():
                        time.sleep(5)
                        continue
                    break
                except Exception as exc:  # never abort the whole batch on one conversation
                    err = repr(exc)[:300]
                    break
            ok = stats is not None and stats.get("conversations") == 1
            if ok:
                processed += 1
                consec_fail = 0
                kept, dropped = stats.get("events", 0), stats.get("dropped", 0)
                used_models = hub_llm.models_used()
                used_model = "+".join(used_models) if used_models else a.model
                db.execute(
                    "insert into event_reextract_v21(cid,at,status,kept,dropped,model,note) values(?,?,?,?,?,?,?) "
                    "on conflict(cid) do update set at=excluded.at,status=excluded.status,kept=excluded.kept,"
                    "dropped=excluded.dropped,model=excluded.model,note=excluded.note",
                    (cid, time.time(), "done", kept, dropped, used_model, "pilot" if cid in pilot else ""),
                )
                db.commit()
                print(f"[v21-reextract] {n}/{len(picked)} {cid} kept={kept} dropped={dropped} "
                      f"model={used_model}", file=sys.stderr, flush=True)
            else:
                failed += 1
                consec_fail += 1
                if stats is not None and stats.get("failed"):
                    err = json.dumps(stats["failed"], ensure_ascii=False)[:400]
                err = err or "unknown failure"
                flog.parent.mkdir(parents=True, exist_ok=True)
                with flog.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "cid": cid,
                                         "model": a.model, "error": err}, ensure_ascii=False) + "\n")
                db.execute(
                    "insert into event_reextract_v21(cid,at,status,kept,dropped,model,note) values(?,?,?,?,?,?,?) "
                    "on conflict(cid) do update set at=excluded.at,status=excluded.status,note=excluded.note",
                    (cid, time.time(), "failed", 0, 0, a.model, err[:300]),
                )
                db.commit()
                print(f"[v21-reextract] FAIL {cid}: {err[:200]}", file=sys.stderr, flush=True)
                if consec_fail >= 3:
                    print(f"[v21-reextract] PAUSE: {consec_fail} consecutive failures with model={a.model}; "
                          "stopping for inspection", file=sys.stderr, flush=True)
                    rc, status = 3, "failed"
                    break
        if status is None:
            if not picked:
                rc, status = 0, "skipped"
            elif processed > 0 and failed == 0:
                rc, status = 0, "success"
            elif processed > 0:
                rc, status = 0, "partial"
            else:
                rc, status = 0, "failed"
        summary = {"picked": len(picked), "processed": processed, "failed": failed,
                   "status": status, "rc": rc, "done_total": len(done)}
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        summary["tail"] = json.dumps(summary, ensure_ascii=False)
        return summary
    finally:
        db.close()


def main(argv: list[str] | None = None, *, timeout_s: float | None = None,
         llm: dict | None = None, fail_log: Path | None = None) -> int:
    return int(run(argv, timeout_s=timeout_s, llm=llm, fail_log=fail_log)["rc"])


if __name__ == "__main__":
    from memory_hub.managers import hub_coord
    from memory_hub.llm.llm_session import opencode_host
    try:
        with hub_coord.batch_lease("distill"), opencode_host():
            rc = main()
    except hub_coord.LeaseBusy:
        print(json.dumps({"phase": "skip", "status": "skipped", "reason": "distill lease busy"}), flush=True)
        rc = 0
    sys.exit(rc)
