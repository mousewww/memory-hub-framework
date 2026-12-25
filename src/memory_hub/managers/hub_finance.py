#!/usr/bin/env python3
"""Read-only, aggregate-level bridge to an external ledger (e.g. an external ledger).

Design constraints:
  - Disabled by default (MEMORY_HUB_FINANCE_BRIDGE=1 to enable).
  - Never writes to the ledger; no ledger credentials inside the memory MCP.
  - Consumes a read-only aggregate snapshot (JSON file or GET endpoint) with
    its own token, and labels output with source/version/timestamp so it is
    never confused with stale conversational财务快照.
  - May derive at most one time-windowed recent_focus item; never edits
    core_profile or event_index.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path

from memory_hub import hub_config


def _load_raw() -> dict:
    if hub_config.FINANCE_SNAPSHOT_FILE:
        p = Path(hub_config.FINANCE_SNAPSHOT_FILE)
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        return {}
    if hub_config.FINANCE_SNAPSHOT_URL:
        headers = {"Accept": "application/json"}
        if hub_config.FINANCE_TOKEN:
            headers["Authorization"] = "Bearer " + hub_config.FINANCE_TOKEN
        req = urllib.request.Request(hub_config.FINANCE_SNAPSHOT_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8"))
            return data if isinstance(data, dict) else {}
    return {}


def snapshot() -> dict:
    """Return a normalized aggregate snapshot, or disabled/empty."""
    if not hub_config.FINANCE_BRIDGE_ENABLED:
        return {"enabled": False, "source": "external-ledger"}
    try:
        raw = _load_raw()
    except Exception as exc:
        return {"enabled": True, "available": False, "error": type(exc).__name__}
    if not raw:
        return {"enabled": True, "available": False, "error": "no_snapshot"}

    def _num(x):
        try:
            return round(float(x), 2)
        except (TypeError, ValueError):
            return None

    accounts = raw.get("accounts") or []
    total_assets = _num(raw.get("total_assets"))
    total_debt = _num(raw.get("total_debt"))
    net = _num(raw.get("net"))
    if total_assets is None and total_debt is not None:
        total_assets = 0.0
    if net is None and total_assets is not None and total_debt is not None:
        net = round(total_assets - total_debt, 2)
    return {
        "enabled": True,
        "available": True,
        "source": str(raw.get("source") or "external-ledger"),
        "version": raw.get("version"),
        "at": raw.get("at"),
        "account_count": len(accounts) if isinstance(accounts, list) else raw.get("account_count"),
        "total_assets": total_assets,
        "total_debt": total_debt,
        "net": net,
        "recent_changes": (raw.get("recent_changes") or [])[:5],
    }


def render() -> str:
    s = snapshot()
    if not s.get("enabled"):
        return ""
    if not s.get("available"):
        return f"[财务快照 | {s.get('error','unavailable')}；以对话记录为准，未接入权威账本]"
    parts = [f"[当前财务快照 | 权威来源 {s['source']} v{s.get('version','?')} | {s.get('at','?')}（非对话旧快照）]"]
    if s.get("account_count") is not None:
        parts.append(f"账户数：{s['account_count']}")
    if s.get("total_assets") is not None:
        parts.append(f"总资产：¥{s['total_assets']}")
    if s.get("total_debt") is not None:
        parts.append(f"总负债：¥{s['total_debt']}")
    if s.get("net") is not None:
        parts.append(f"净资产：¥{s['net']}")
    if s.get("recent_changes"):
        parts.append("近期变更（摘要）：" + "；".join(str(x)[:80] for x in s["recent_changes"]))
    return " | ".join(parts)


def _api_get(path: str, token: str) -> dict:
    req = urllib.request.Request(
        hub_config.FINANCE_API_URL.rstrip("/") + path,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))


def _api_post(path: str, token: str, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        hub_config.FINANCE_API_URL.rstrip("/") + path,
        data=data,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _resolve_account(book: dict, account) -> str:
    accounts = book.get("accounts") or []
    if isinstance(account, str) and account.strip():
        want = account.strip()
        for a in accounts:
            if a.get("id") == want or a.get("name") == want:
                return a["id"]
    raise ValueError("unknown_account")


def _cents(amount_yuan) -> int:
    try:
        val = round(float(amount_yuan) * 100)
    except (TypeError, ValueError):
        raise ValueError("bad_amount") from None
    if val <= 0 or val != float(amount_yuan) * 100:
        raise ValueError("bad_amount")
    return int(val)


def record_entry(payload: dict) -> dict:
    """Structured, idempotent write via the ledger's own /api/v1/entries.

    Gated by MEMORY_HUB_FINANCE_WRITE=1 with its own Agent token. GPT/Agent only
    supplies structured fields; a stable requestId makes repeats return
    replayed=true instead of creating duplicates. No shell or arbitrary API calls.
    """
    if not hub_config.FINANCE_WRITE_ENABLED:
        return {"ok": False, "disabled": True, "error": "finance_write_disabled"}
    token = hub_config.FINANCE_AGENT_TOKEN
    if not (hub_config.FINANCE_API_URL and token):
        return {"ok": False, "error": "missing_finance_credentials"}
    try:
        book = _api_get("/api/v1/book", token)
        account_id = _resolve_account(book, payload.get("account"))
        cents = _cents(payload.get("amount_yuan"))
        etype = str(payload.get("type") or "支出")
        if etype not in ("支出", "收入", "转账", "借款", "还款", "退款"):
            return {"ok": False, "error": "bad_type"}
        category = str(payload.get("category") or "").strip()
        if not category or len(category) > 40:
            return {"ok": False, "error": "bad_category"}
        today = str(book.get("today") or "")
        date = str(payload.get("date") or today)
        if not __import__("re").fullmatch(r"\d{4}-\d{2}-\d{2}", date) or (today and date > today):
            return {"ok": False, "error": "bad_date"}
        entry = {
            "type": etype,
            "amount": cents,
            "accountId": account_id,
            "category": category,
            "date": date,
        }
        note = str(payload.get("note") or "").strip()
        if note:
            entry["note"] = note[:200]
        # Deterministic idempotency key: same expense re-sent -> replayed=true
        raw = json.dumps(entry, ensure_ascii=False, sort_keys=True)
        request_id = str(payload.get("requestId") or "").strip() or (
            "mh-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        )
        if not 1 <= len(request_id) <= 100 or not __import__("re").fullmatch(r"[\w.-]+", request_id):
            return {"ok": False, "error": "bad_requestId"}
        res = _api_post("/api/v1/entries", token,
                        {"requestId": request_id, "entry": entry})
        return {"ok": True, "replayed": bool(res.get("replayed")),
                "requestId": request_id, "version": res.get("version"),
                "ids": res.get("ids"), "source": "external-ledger"}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "http": exc.code, "error": exc.read().decode("utf-8", "replace")[:200]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:150]}"}


def sync_focus(db) -> list[str]:
    """Optionally derive a time-windowed recent_focus from a major ledger change."""
    if not hub_config.FINANCE_BRIDGE_ENABLED:
        return []
    s = snapshot()
    if not s.get("available"):
        return []
    from memory_hub.managers import hub_profile

    out = []
    for ch in s.get("recent_changes") or []:
        if not isinstance(ch, dict):
            continue
        topic = str(ch.get("topic") or "").strip()
        if topic and ch.get("major"):
            rid = hub_profile.upsert_focus(db, topic[:120], "finance",
                                           evidence={"source": s["source"], "version": s.get("version"),
                                                     "quote": str(ch.get("summary") or "")[:200]})
            if rid:
                out.append(topic[:120])
    return out
