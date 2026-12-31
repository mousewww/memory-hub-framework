#!/usr/bin/env python3
"""Resumable L2 re-distillation loop using configured LLM models.

Marks every non-manual L2 digest stale once (`--mark-stale`) as required by the
V2.1 plan, then processes batches until no stale rows remain. Failures stay
stale with attempt counting in l2_distill_attempts (max 3 per run).
Use --limit for a pilot (e.g. --limit 20) and omit for the full queue.
"""
import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR

from memory_hub.llm import hub_llm  # noqa: E402
from memory_hub.core import hub_facade as memory_hub  # noqa: E402

DEFAULT_MODELS = hub_config.MODEL_PRIMARY
DEFAULT_FALLBACK_MODELS = hub_config.MODEL_FALLBACK


def ensure_backup_table(db: sqlite3.Connection) -> None:
    db.execute("create table if not exists l2_digests_v21_backup as select * from l2_digests where 0")
    have = db.execute("select count(*) from l2_digests_v21_backup").fetchone()[0]
    if have == 0:
        db.execute("insert into l2_digests_v21_backup select * from l2_digests")
        print("[v21-l2] copied l2_digests -> l2_digests_v21_backup", file=sys.stderr, flush=True)
    db.commit()


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=hub_config.DB_PATH)
    ap.add_argument("--models", default=DEFAULT_MODELS)
    ap.add_argument("--fallback-models", default=DEFAULT_FALLBACK_MODELS)
    ap.add_argument("--tier-low-models", default=",".join(x for x in (hub_config.MODEL_LOW, hub_config.MODEL_FALLBACK_LOW) if x),
                    help="low-reasoning models used for short/simple conversations (empty disables tiering)")
    ap.add_argument("--tier-short-chars", type=int, default=3000)
    ap.add_argument("--tier-short-msgs", type=int, default=12)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0, help="total conversations to process in this invocation (0=until stale empty)")
    ap.add_argument("--batch", type=int, default=20)
    ap.add_argument("--sleep", type=float, default=5.0)
    ap.add_argument("--mark-stale", action="store_true", help="backup l2_digests then mark every non-manual digest stale")
    ap.add_argument("--cids-file", type=Path, default=None, help="optional JSON list of conversation ids (pilot subset)")
    ap.add_argument("--order", choices=("recent", "short"), default="recent", help="short = shortest conversations first")
    return ap


def _build_llm(a: argparse.Namespace, models: list[str], fallbacks: list[str], tier_low: list[str]) -> dict:
    llm = hub_llm.pipeline_llm(models[0], fallbacks)
    llm.update({"models": models, "tier_low_models": tier_low,
                "tier_short_chars": a.tier_short_chars, "tier_short_msgs": a.tier_short_msgs})
    return llm


def run(argv: list[str] | None = None, *, timeout_s: float | None = None, llm: dict | None = None) -> dict:
    """Run one L2 work unit in-process without acquiring the global lease.

    The thin CLI entry owns the lease; schedulers already holding it call this.
    """
    a = _parser().parse_args(argv)
    models = [m.strip() for m in a.models.split(",") if m.strip()]
    fallbacks = [m.strip() for m in a.fallback_models.split(",") if m.strip()]
    only_cids = json.loads(a.cids_file.read_text(encoding="utf-8")) if a.cids_file else None
    tier_low = [m.strip() for m in a.tier_low_models.split(",") if m.strip()]
    if llm is None:
        if not models:
            raise RuntimeError("no distillation model configured")
        llm = _build_llm(a, models, fallbacks, tier_low)
    else:
        llm = dict(llm)
        if models:
            llm.setdefault("models", models)
    print(json.dumps({"models": models, "fallback_models": fallbacks, "tier_low_models": tier_low,
                      "workers": a.workers}, ensure_ascii=False), flush=True)
    db = memory_hub.open_db(a.db)
    try:
        if a.mark_stale:
            cols = {r[1] for r in db.execute("pragma table_info(l2_digests)")}
            if "quotes" not in cols:
                db.execute("alter table l2_digests add column quotes TEXT DEFAULT '[]'")
                db.commit()
            ensure_backup_table(db)
            n = db.execute(
                "update l2_digests set distill_mode='stale' "
                "where coalesce(model,'') <> 'manual' and coalesce(distill_mode,'') <> 'stale'"
            ).rowcount
            db.commit()
            print(json.dumps({"marked_stale": n, "manual_preserved": db.execute(
                "select count(*) from l2_digests where model='manual'").fetchone()[0]}), flush=True)
        processed_total = failed_total = 0
        batches = 0
        fail_streak = 0
        rc: int | None = None
        status: str | None = None
        deadline = time.monotonic() + timeout_s if timeout_s else None
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                rc, status = 124, "timeout"
                break
            remaining_budget = a.limit - processed_total if a.limit > 0 else a.batch
            if a.limit > 0 and remaining_budget <= 0:
                break
            n = min(a.batch, remaining_budget) if a.limit > 0 else a.batch
            res = hub_llm.distill_l2(db, limit=n, workers=a.workers, only_missing=True, llm=llm, models=models,
                                     only_cids=only_cids, order=a.order)
            batches += 1
            processed_total += res.get("processed", 0)
            failed_total += res.get("failed", 0)
            stale_left = db.execute("select count(*) from l2_digests where distill_mode='stale'").fetchone()[0]
            line = {"batch": batches, "res": res, "stale_left": stale_left, "time": time.strftime("%H:%M:%S")}
            print(json.dumps(line, ensure_ascii=False), flush=True)
            succeeded = res.get("processed", 0) > 0
            if succeeded:
                fail_streak = 0
            else:
                fail_streak += 1
            if res.get("total_queued", 0) == 0 or stale_left == 0:
                break
            if fail_streak >= 3:
                print("[v21-l2] PAUSE: 3 batches produced no success; check failures/model availability",
                      file=sys.stderr, flush=True)
                rc, status = 3, "failed"
                break
            if deadline is not None and time.monotonic() >= deadline:
                rc, status = 124, "timeout"
                break
            time.sleep(a.sleep)
        stale_left = db.execute("select count(*) from l2_digests where distill_mode='stale'").fetchone()[0]
        if status is None:
            if processed_total > 0:
                rc, status = 0, ("success" if stale_left == 0 else "partial")
            elif stale_left == 0:
                rc, status = 0, "success"
            elif failed_total > 0:
                rc, status = 0, "failed"
            else:
                rc, status = 0, "no_progress"
        final = {"done_processed": processed_total, "processed": processed_total,
                 "failed": failed_total, "batches": batches, "stale_left": stale_left,
                 "status": status, "rc": rc}
        print(json.dumps(final, ensure_ascii=False), flush=True)
        final["tail"] = json.dumps(final, ensure_ascii=False)
        return final
    finally:
        db.close()


def main(argv: list[str] | None = None, *, timeout_s: float | None = None, llm: dict | None = None) -> int:
    return int(run(argv, timeout_s=timeout_s, llm=llm)["rc"])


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
