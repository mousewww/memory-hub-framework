#!/usr/bin/env python3
"""Quota-aware periodic distillation worker for Memory Hub.

LLM config is read from hub_config (environment or optional llm.env). It probes
once and exits 0 on quota failure rather than hammering the API.
"""
import json
import sys
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
DB = hub_config.DB_PATH
sys.path.insert(0, str(BASE))
from memory_hub.core import hub_facade as memory_hub  # noqa: E402


def probe(llm: dict) -> str:
    payload = {
        "model": llm["model"],
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
    }
    req = urllib.request.Request(
        llm["base"] + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {llm['key']}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read(200)
        return "ok"
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return "quota_limited"
        return f"http_{e.code}"
    except Exception as e:
        return f"network_{type(e).__name__}"


def main() -> int:
    llm = memory_hub.load_llm_env()
    if not llm["key"]:
        print(json.dumps({"status": "no_key", "model": llm["model"]}, ensure_ascii=False))
        return 1
    status = probe(llm)
    if status != "ok":
        print(json.dumps({"status": status, "model": llm["model"]}, ensure_ascii=False))
        return 0 if status == "quota_limited" else 1
    with closing(memory_hub.open_db(DB)) as db:
        l2 = memory_hub.distill_l2(db, limit=20, workers=2)
        tree = None
        if l2.get("processed", 0) > 0:
            # L1/L0 synthesis is intentionally not automatic here: the previous
            # attempt used only the latest 100 L2 digests and lost long-term
            # profile facts.  Tree summaries reuse the refreshed L2 digests and
            # remain safe to rebuild incrementally.
            from memory_hub.core import memory_tree
            tree = memory_tree.build(db)
            db.commit()
    print(json.dumps({"status": "ok", "model": llm["model"], "l2": l2, "tree": tree}, ensure_ascii=False))
    return 0 if not l2.get("failed") else 1


if __name__ == "__main__":
    sys.exit(main())
