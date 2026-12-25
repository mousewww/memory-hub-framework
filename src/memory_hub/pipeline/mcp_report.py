#!/usr/bin/env python3
"""Summarize profiles/mcp_calls.jsonl: per-tool calls, latency, zero-hit and error counts."""
import json, statistics, time
from pathlib import Path

from memory_hub import hub_config
SRC = hub_config.PROFILES_DIR / "mcp_calls.jsonl"
OUT = hub_config.PROFILES_DIR / "mcp_report.json"


def main():
    rows = []
    if SRC.exists():
        for line in SRC.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                r = json.loads(line)
                if isinstance(r, dict) and "tool" in r:
                    rows.append(r)
            except Exception:
                continue
    by = {}
    for r in rows:
        t = r.get("tool", "?")
        d = by.setdefault(t, {"calls": 0, "errors": 0, "zero_hits": 0, "feedback_applied": 0, "ms": []})
        d["calls"] += 1
        if not r.get("ok", True):
            d["errors"] += 1
        if r.get("zero") is True:
            d["zero_hits"] += 1
        if r.get("feedback_applied"):
            d["feedback_applied"] += 1
        if isinstance(r.get("ms"), (int, float)):
            d["ms"].append(float(r["ms"]))
    summary = {}
    for t, d in sorted(by.items()):
        ms = sorted(d["ms"])
        p95 = ms[min(len(ms) - 1, int(len(ms) * 0.95))] if ms else None
        summary[t] = {"calls": d["calls"], "errors": d["errors"], "zero_hits": d["zero_hits"],
                      "feedback_applied": d["feedback_applied"],
                      "median_ms": round(statistics.median(ms), 1) if ms else None,
                      "p95_ms": round(p95, 1) if p95 is not None else None,
                      "max_ms": round(max(ms), 1) if ms else None}
    out = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "total_calls": len(rows), "tools": summary}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "tools"} | {"tool_names": list(summary)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
