#!/usr/bin/env python3
"""Personal Memory Hub: 4-layer (L0/L1/L2/L3) memory center.

The implementation lives in the hub_* modules; this file re-exports the public
API and keeps the command-line interface:

  sync / distill / recall / export-hot / stats
"""
import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

# Public re-exports kept for existing importers (mcp_server, memory_tree,
# distill_worker, sync_cloud, cloud_server, tests, ...).
from memory_hub.core.hub_core import (  # noqa: F401
    BASE_DIR,
    DEFAULT_CONFIG,
    DEFAULT_DB,
    DEFAULT_HOT_DB,
    LOCAL_TZ,
    SCHEMA,
    clean_text,
    fmt_ts,
    hash_messages,
    norm_ts,
    open_db,
)
from memory_hub.core.hub_export import export_hot_db, get_stats  # noqa: F401
from memory_hub.llm.hub_llm import (  # noqa: F401
    build_rule_digest,
    call_llm,
    distill_l1_l0,
    distill_l2,
    extract_json_obj,
    load_llm_env,
)
from memory_hub.core.hub_recall import (  # noqa: F401
    current_state_profile,
    fts_escape,
    get_states,
    query_terms,
    recall_memory,
)
from memory_hub.core.hub_sources import (  # noqa: F401
    ingest_chatgpt,
    ingest_cloud_main,
    ingest_legacy_l0,
    ingest_omnihist,
    upsert_conversation,
)


def main():
    from memory_hub import hub_config
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Personal Memory Hub CLI")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Incremental ingest from all local & pulled cloud sources")
    p_sync.add_argument("--chatgpt-db", type=Path, default=hub_config.CHATGPT_DB)
    p_sync.add_argument("--omnihist-db", type=Path, default=hub_config.OMNIHIST_DB)
    p_sync.add_argument("--cloud-dir", type=Path, default=hub_config.INBOX_DIR)

    p_dist = sub.add_parser("distill", help="Distill L2 digests and L1/L0 via LLM")
    p_dist.add_argument("--limit", type=int, default=0, help="Max L2 conversations to distill (0=all pending)")
    p_dist.add_argument("--workers", type=int, default=4)
    p_dist.add_argument("--skip-l1", action="store_true")
    p_dist.add_argument("--only-l1", action="store_true")
    p_dist.add_argument("--backend", choices=("api", "opencode"), default="api")
    p_dist.add_argument("--model", help="opencode model; comma-separate multiple models to alternate them")

    p_rec = sub.add_parser("recall", help="Layered low-token recall")
    p_rec.add_argument("query")
    p_rec.add_argument("--layers", default="L0,L1,L2")
    p_rec.add_argument("--max-chars", type=int, default=1500)
    p_rec.add_argument("--source", default=None)
    p_rec.add_argument("--raw", action="store_true")

    p_exp = sub.add_parser("export-hot", help="Export compact hot DB for cloud container")
    p_exp.add_argument("--out", type=Path, default=DEFAULT_HOT_DB)
    p_exp.add_argument("--max-raw-convs", type=int, default=120)

    sub.add_parser("stats", help="Show memory hub statistics")

    args = parser.parse_args()
    with closing(open_db(args.db)) as db:
        if args.cmd == "sync":
            res = []
            res.append(ingest_chatgpt(db, args.chatgpt_db))
            res.append(ingest_omnihist(db, args.omnihist_db))
            res.append(ingest_cloud_main(db, args.cloud_dir / "cloud-main-state.db"))
            res.append(ingest_legacy_l0(db, args.cloud_dir))
            rule_cnt = build_rule_digest(db)
            db.commit()
            print(json.dumps({"ingest": res, "rule_digests_updated": rule_cnt, "stats": get_stats(db, args.db)}, ensure_ascii=False, indent=2))
        elif args.cmd == "distill":
            out = {}
            if not args.only_l1:
                if args.backend == "opencode":
                    if not args.model:
                        raise SystemExit("--backend opencode needs --model")
                    models = [m.strip() for m in args.model.split(",") if m.strip()]
                    llm = {"backend": "opencode", "model": models[0], "models": models, "key": "opencode-cli"}
                else:
                    llm = load_llm_env()
                out["l2"] = distill_l2(db, limit=args.limit, workers=args.workers, llm=llm)
            if not args.skip_l1:
                out["l1_l0"] = distill_l1_l0(db)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif args.cmd == "recall":
            print(recall_memory(db, args.query, layers=args.layers, max_chars=args.max_chars, source=args.source, include_raw=args.raw))
        elif args.cmd == "export-hot":
            print(json.dumps(export_hot_db(db, args.out, max_raw_convs=args.max_raw_convs), ensure_ascii=False, indent=2))
        elif args.cmd == "stats":
            print(json.dumps(get_stats(db, args.db), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
