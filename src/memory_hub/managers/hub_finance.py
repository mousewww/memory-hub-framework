#!/usr/bin/env python3
"""Read aggregate snapshots and optionally post explicit, idempotent operations.

The read and write credentials are independent. Replay, ingestion and profile
maintenance never call record_entry. Only the direct tool can request a write.
"""
from __future__ import annotations

import datetime
import hashlib
import math
import re
from decimal import Decimal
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
            num = float(x)
            return round(num, 2) if math.isfinite(num) and not isinstance(x, bool) else None
        except (TypeError, ValueError):
            return None

    accounts = raw.get("accounts") or []
    total_assets = _num(raw.get("total_assets"))
    total_debt = _num(raw.get("total_debt"))
    net = _num(raw.get("net"))
    if total_assets is None and total_debt is None and net is None:
        return {"enabled": True, "available": False, "error": "invalid_snapshot"}
    if net is None and total_assets is not None and total_debt is not None:
        net = round(total_assets - total_debt, 2)
    return {
        "enabled": True,
        "available": True,
        "source": str(raw.get("source") or "external-ledger"),
        "version": raw.get("version"),
        "at": raw.get("at"),
        "account_count": len(accounts) if isinstance(raw.get("accounts"), list) else raw.get("account_count"),
        "total_assets": total_assets,
        "total_debt": total_debt,
        "net": net,
        "recent_changes": raw["recent_changes"][:5] if isinstance(raw.get("recent_changes"), list) else [],
    }


NO_CURRENT = "未取得授权账本的有效快照，当前金额未知。请核对账本，不可用历史对话代替。"


def render(data: dict | None = None) -> str:
    s = snapshot() if data is None else data
    if not s.get("enabled"):
        return ""
    if not s.get("available"):
        return NO_CURRENT
    parts = [f"[财务快照（仅代表标注时点）| 权威来源 {s['source']} v{s.get('version','?')} | {s.get('at','?')}（非对话旧快照）]"]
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


def _resolve_account(book: dict, account: str) -> str:
    if not isinstance(account, str) or not account.strip():
        raise ValueError("unknown_account")
    want = account.strip()
    ids = {a["id"] for a in book.get("accounts", []) if want in (a.get("id"), a.get("name"))}
    if len(ids) != 1:
        raise ValueError("ambiguous_account" if ids else "unknown_account")
    return ids.pop()


def _cents(amount_yuan: object, *, allow_zero: bool = False) -> int:
    value = str(amount_yuan).strip()
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", value):
        raise ValueError("bad_amount")
    cents = int(Decimal(value) * 100)
    if cents < (0 if allow_zero else 1) or cents > 999999999999:
        raise ValueError("bad_amount")
    return cents


def _entry(book: dict, p: dict) -> dict:
    kind = p.get("type", "支出")
    if kind not in ("支出", "收入", "转账", "借款", "还款", "退款"):
        raise ValueError("bad_type")
    today = book.get("today") or datetime.date.today().isoformat()
    date = p.get("date", today)
    if not isinstance(date, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
        raise ValueError("bad_date")
    if date < "1900-01-01" or (today and date > today):
        raise ValueError("bad_date")
    try:
        datetime.date.fromisoformat(date)
    except ValueError:
        raise ValueError("bad_date") from None
    aid = _resolve_account(book, p.get("account"))
    amount = _cents(p.get("amount_yuan"))
    if amount > hub_config.FINANCE_MAX_YUAN * 100:
        raise ValueError("amount_over_limit")
    entry = {"accountId": aid, "type": kind, "date": date, "amount": amount}
    accounts = {a["id"]: a for a in book["accounts"]}
    if date < (accounts[aid].get("date") or ""):
        raise ValueError("account_not_active")
    if kind in ("支出", "收入"):
        category = p.get("category")
        options = (book.get("categories") or {}).get(kind)
        if not isinstance(category, str) or not 1 <= len(category.strip()) <= 40 or (options is not None and category.strip() not in options):
            raise ValueError("bad_category")
        entry["category"] = category.strip()
    if kind in ("转账", "借款", "还款"):
        dest = _resolve_account(book, p.get("toId"))
        if dest == aid or date < (accounts[dest].get("date") or ""):
            raise ValueError("bad_destination")
        debt = {"信用卡", "花呗", "白条", "先用后付", "借款", "分期"}
        left, right = accounts[aid].get("kind"), accounts[dest].get("kind")
        if left and right and (left in debt, right in debt) != (kind == "借款", kind == "还款"):
            raise ValueError("bad_direction")
        entry["toId"] = dest
    elif "toId" in p:
        raise ValueError("unexpected_destination")
    if "fee_yuan" in p or "fee" in p:
        if kind != "还款" or ("fee" in p and "fee_yuan" in p):
            raise ValueError("bad_fee")
        value = p["fee"] if "fee" in p else _cents(p["fee_yuan"], allow_zero=True)
        if type(value) is not int or not 0 <= value <= 999999999999:
            raise ValueError("bad_fee")
        entry["fee"] = value
    if kind == "退款":
        original = p.get("originalId")
        if not isinstance(original, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", original):
            raise ValueError("bad_originalId")
        # The ledger verifies the original purchase, date and cumulative refund inside the write.
        entry["originalId"] = original
    elif "originalId" in p:
        raise ValueError("unexpected_originalId")
    note = p.get("note", "")
    if not isinstance(note, str) or len(note.strip()) > 200:
        raise ValueError("bad_note")
    if note.strip():
        entry["note"] = note.strip()
    return entry


def record_entry(payload: dict, *, require_operation: bool = False) -> dict:
    """MCP requires a per-operation ID. Only legacy direct Python calls may omit it."""
    if not hub_config.FINANCE_WRITE_ENABLED:
        return {"ok": False, "disabled": True, "error": "finance_write_disabled"}
    token = hub_config.FINANCE_AGENT_TOKEN
    if not (hub_config.FINANCE_API_URL and token):
        return {"ok": False, "error": "missing_finance_credentials"}
    request_id = payload.get("requestId")
    if require_operation or "requestId" in payload:
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", request_id):
            return {"ok": False, "error": "bad_requestId"}
    if require_operation and ("type" not in payload or "date" not in payload):
        return {"ok": False, "error": "type_and_date_required"}
    if require_operation and set(payload) - {"type", "account", "amount_yuan", "date", "note", "requestId",
                                            "toId", "originalId", "category", "fee_yuan", "fee"}:
        return {"ok": False, "error": "unknown_entry_fields"}
    try:
        book = _api_get("/api/v1/book", token)
        entry = _entry(book, payload)
        legacy = request_id is None
        if legacy:
            raw = json.dumps(entry, ensure_ascii=False, sort_keys=True)
            request_id = "mh-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        res = _api_post("/api/v1/entries", token, {"requestId": request_id, "entry": entry})
        return {"ok": True, "replayed": bool(res.get("replayed")), "legacy_content_key": legacy,
                "requestId": request_id, "version": res.get("version"),
                "ids": res.get("ids"), "source": "external-ledger"}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "http": exc.code, "error": "ledger_rejected", "requestId": request_id}
    except ValueError as exc:
        reason = str(exc)
        return {"ok": False, "error": reason if re.fullmatch("[a-zA-Z_]{1,40}", reason) else "invalid_response",
                "requestId": request_id}
    except (OSError, TypeError, KeyError, AttributeError) as exc:
        return {"ok": False, "error": type(exc).__name__, "requestId": request_id}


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
