#!/usr/bin/env python3
"""5-minute offline Quickstart — no API keys, no real data, no network.

    python examples/quickstart.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

with tempfile.TemporaryDirectory() as td:
    os.environ["MEMORY_HUB_DATA"] = td
    os.environ["MEMORY_HUB_DB"] = str(Path(td) / "demo.db")
    os.environ["MEMORY_HUB_TOOL_PLUGINS"] = ""
    os.environ["MEMORY_HUB_FINANCE_BRIDGE"] = "0"
    os.environ["MEMORY_HUB_FINANCE_WRITE"] = "0"
    os.environ["MEMORY_HUB_PROFILES"] = str(Path(td) / "profiles")

    from memory_hub import hub_config, hub_schema
    from memory_hub.core import hub_core, hub_ingest
    from memory_hub.managers import hub_profile
    from memory_hub.server import mcp_server

    hub_config.ensure_dirs()
    db_path = hub_config.DB_PATH
    with closing(hub_core.open_db(db_path)) as db:
        hub_schema.ensure_schema(db)
        # 1. Ingest a synthetic conversation (two messages)
        stats = __import__("collections").Counter()
        hub_ingest.merge(
            db, "codex", "demo-1", "Quickstart demo", 1700000000, 1700000100,
            [("u1", 0, "user", 1700000000, "我今天开始学习Python编程。"),
             ("a1", 1, "assistant", 1700000005, "建议从基础语法入手。")],
            "quickstart", stats,
        )
        db.commit()
        print("1. ingested:", dict(stats))

        # 2. Grade impact: daily trivia never changes the profile
        print("2. impact:", hub_profile.classify_event("今天打车花了11元"))
        print("   impact:", hub_profile.classify_event("最近在研究投资"))

        # 3. Call MCP tools the same way an Agent does
        for name, args in (
            ("memory_profile", {}),
            ("memory_recall", {"query": "Python", "layers": "L0,L1,L2,L3"}),
            ("memory_review", {"action": "list"}),
            ("memory_finance_snapshot", {}),
        ):
            res = mcp_server.handle_tool(db_path, name, args)
            print(f"3. {name}:", res["content"][0]["text"][:220])
