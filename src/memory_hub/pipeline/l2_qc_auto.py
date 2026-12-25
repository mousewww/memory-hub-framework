#!/usr/bin/env python3
"""Periodic deterministic QC sample of fresh LLM L2 digests.

Checks stored quotes against raw messages, summary bounds, and heuristic
attribution flags (user-subject claims without any user-role quote; AI wording
inside the user section). Writes profiles/l2_qc_latest.json; exits 1 on hard
failures (empty summary / invalid quote / summary still at cap).
"""
import argparse, datetime, json, random, re, sqlite3, sys, time
from pathlib import Path

from memory_hub import hub_config
OUT = hub_config.PROFILES_DIR / "l2_qc_latest.json"
CAP = 12000
_CLAIM = re.compile(r"用户(?:决定|认为|计划|选择|打算|要求|希望|同意|拒绝|表示)")
_AIWORD = re.compile(r"(?:AI|助手)(?:建议|认为|推荐|判断)")


def norm(s):
    return re.sub(r"\s+", "", s or "").lower()


def run(db_path, sample=10, seed=None):
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = db.execute(
        f"select * from l2_digests where distill_mode='llm' and {hub_config.model_family_sql()} order by conversation_id"
    ).fetchall()
    week = datetime.date.today().strftime("%G-W%V")
    seed = int(seed if seed is not None else datetime.date.today().strftime("%Y%m%d"))
    random.Random(seed).shuffle(rows)
    picked = rows[:sample]
    records, flagged = [], []
    total_q = total_bad = 0
    for r in picked:
        cid = r["conversation_id"]
        msgs = db.execute("select seq,role,body from messages where conversation_id=? order by seq", (cid,)).fetchall()
        nm = [(m[0], m[1], norm(m[2])) for m in msgs]
        try:
            quotes = json.loads(r["quotes"] or "[]")
        except Exception:
            quotes = []
        q_bad = 0
        for q in quotes:
            qn = norm(q.get("quote"))
            if not any((not q.get("role") or m[1] == q.get("role")) and qn and qn in m[2] for m in nm):
                q_bad += 1
        total_q += len(quotes)
        total_bad += q_bad
        summary = r["summary"] or ""
        user_part = summary.split("[AI分析（非用户事实）]")[0]
        user_quotes = sum(1 for q in quotes if q.get("role") == "user")
        has_claim = bool(_CLAIM.search(user_part))
        flags = []
        if not summary.strip():
            flags.append("empty_summary")
        if q_bad:
            flags.append("invalid_quotes")
        if len(summary) >= CAP:
            flags.append("summary_at_cap")
        if has_claim and not user_quotes and len(summary) > 120:
            flags.append("user_claim_without_user_quote")
        if _AIWORD.search(user_part):
            flags.append("ai_wording_in_user_part")
        rec = {"conversation_id": cid, "title": (r["title"] or "")[:40], "summary_chars": len(summary),
               "quotes": len(quotes), "user_quotes": user_quotes, "invalid_quotes": q_bad,
               "has_user_claim": has_claim, "flags": flags, "prompt_version": r["prompt_version"] or ""}
        records.append(rec)
        if flags:
            flagged.append(rec)
    db.close()
    hard = [x for x in flagged if any(f in ("empty_summary", "invalid_quotes", "summary_at_cap") for f in x["flags"])]
    out = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "week": week, "seed": seed,
           "total_fresh": len(rows), "sampled": len(picked), "quotes_total": total_q,
           "quotes_invalid": total_bad, "flagged": len(flagged), "hard_failures": len(hard),
           "flag_counts": {k: sum(1 for x in records if k in x["flags"])
                           for k in ("empty_summary", "invalid_quotes", "summary_at_cap",
                                     "user_claim_without_user_quote", "ai_wording_in_user_part")},
           "samples": records, "hard_failure_samples": hard[:5]}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k not in ("samples", "hard_failure_samples")}, ensure_ascii=False))
    return 1 if hard else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(hub_config.DB_PATH))
    ap.add_argument("--sample", type=int, default=10)
    ap.add_argument("--seed", type=int, default=None)
    a = ap.parse_args()
    return run(a.db, a.sample, a.seed)


if __name__ == "__main__":
    sys.exit(main())
