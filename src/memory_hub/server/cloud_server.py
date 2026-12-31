#!/usr/bin/env python3
"""Ultra-lightweight Cloud Memory Container Server (<25 MB RAM, pure stdlib).

Exposes:
  - GET  /health
  - GET  /api/profile?key=core_profile
  - GET  /api/recall?q=...&layers=L0,L1,L2&max_chars=1500
  - GET  /api/timeline?limit=12&source=...
  - GET  /api/drilldown?id=...&seq=...&window=2
  - POST /api/save   {"layer":"L1","title":"...","content":"...","tags":"..."}
  - POST /mcp        Streamable/JSON-RPC 2.0 MCP endpoint (17 MCP tools)
All endpoints except /health require: Authorization: Bearer <MEMORY_HUB_TOKEN>
"""

import json
import hmac
import os
import sys
import traceback
import urllib.parse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from memory_hub.server.mcp_server import handle_tool
from memory_hub.server.tools_catalog import available_tools
from memory_hub.core.fast_read import reader
from memory_hub.core.hub_facade import DEFAULT_HOT_DB, get_stats, open_db

from memory_hub import __version__ as SERVER_VERSION, hub_config

SERVER_NAME = "memory-hub"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
CORS_ORIGIN = hub_config.env("MEMORY_HUB_CORS_ORIGIN", "")


def negotiate_protocol(client_version: str) -> str:
    """MCP version negotiation: never answer with a version the client doesn't support."""
    if client_version in SUPPORTED_PROTOCOLS:
        return client_version
    return SUPPORTED_PROTOCOLS[0]


def safe_error(exc: Exception) -> str:
    """Log diagnostic detail server-side, never leak SQL/paths/content to clients."""
    sys.stderr.write(f"[memory-hub] {type(exc).__name__}: {str(exc)[:300]}\n")
    return "request failed"

DB_PATH = hub_config.DB_PATH
API_TOKEN = hub_config.TOKEN
HOST = hub_config.HOST
PORT = hub_config.PORT


REQUEST_TIMEOUT_S = 30


class Handler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT_S

    def log_message(self, fmt, *args):
        # Never log query-string credentials or search phrases.
        sys.stderr.write(f"[memory-hub] {self.client_address[0]} {self.command} {urllib.parse.urlsplit(self.path).path}\n")

    def _send_json(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if CORS_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", CORS_ORIGIN)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _authenticated(self) -> bool:
        if not API_TOKEN:
            return False
        auth = self.headers.get("Authorization", "")
        if hmac.compare_digest(auth.encode(), f"Bearer {API_TOKEN}".encode()):
            return True
        return False

    def _check_auth(self) -> bool:
        if self._authenticated():
            return True
        self._send_json(401, {"error": "Unauthorized"})
        return False

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Cache-Control", "no-store")
        if CORS_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", CORS_ORIGIN)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            try:
                with closing(reader(DB_PATH)) as db:
                    result = {"ok": True}
                    if self._authenticated(): result["stats"] = get_stats(db, DB_PATH)
                return self._send_json(200, result)
            except Exception as e:
                return self._send_json(503, {"ok": False, "error": type(e).__name__})
        if not self._check_auth():
            return
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        try:
            if parsed.path == "/api/search":
                res = handle_tool(DB_PATH, "memory_search_exact", {**qs, "query": qs.get("q", qs.get("query", ""))})
            elif parsed.path == "/api/original":
                res = handle_tool(DB_PATH,"memory_read_original",qs)
            elif parsed.path == "/api/status":
                res = handle_tool(DB_PATH,"memory_sync_status",{})
            elif parsed.path == "/api/profile":
                res = handle_tool(DB_PATH, "memory_profile", {"key": qs.get("key", "core_profile")})
            elif parsed.path == "/api/state":
                res = handle_tool(DB_PATH, "memory_state", {
                    "domain": qs.get("domain"),
                    "key": qs.get("key"),
                    "include_history": qs.get("history", "").lower() in ("1", "true"),
                })
            elif parsed.path == "/api/recall":
                res = handle_tool(
                    DB_PATH,
                    "memory_recall",
                    {
                        "query": qs.get("q", ""),
                        "layers": qs.get("layers", "L0,L1,L2"),
                        "max_chars": int(qs.get("max_chars", "1500")),
                        "source": qs.get("source"),
                        "include_raw": qs.get("raw", "").lower() in ("1", "true"),
                    },
                )
            elif parsed.path == "/api/timeline":
                res = handle_tool(
                    DB_PATH,
                    "memory_timeline",
                    {
                        "from_date": qs.get("from_date"),
                        "to_date": qs.get("to_date"),
                        "source": qs.get("source"),
                        "limit": int(qs.get("limit", "12")),
                    },
                )
            elif parsed.path == "/api/drilldown":
                res = handle_tool(
                    DB_PATH,
                    "memory_drilldown",
                    {
                        "conversation_id": qs.get("id", ""),
                        "around_seq": int(qs["seq"]) if "seq" in qs else None,
                        "window": int(qs.get("window", "2")),
                        "max_chars": int(qs.get("max_chars", "2500")),
                    },
                )
            else:
                return self._send_json(404, {"error": "Not found"})
            self._send_json(200, {"text": res["content"][0]["text"]})
        except (ValueError, KeyError, TypeError) as e:
            self._send_json(400, {"error": safe_error(e)})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._send_json(500, {"error": "internal error"})

    def do_POST(self):
        if not self._check_auth():
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send_json(400, {"error":"Invalid content length"})
        if length < 0 or length > 1024 * 1024:
            return self._send_json(413, {"error":"Payload too large"})
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return self._send_json(400, {"error": "Invalid JSON"})

        parsed = urllib.parse.urlparse(self.path)
        if not isinstance(body,dict):
            return self._send_json(400,{"error":"expected object"})
        if parsed.path == "/api/save":
            try:
                res = handle_tool(DB_PATH, "memory_save", body)
                return self._send_json(200, {"ok": True, "text": res["content"][0]["text"]})
            except Exception as e:
                return self._send_json(400, {"error": safe_error(e)})

        if parsed.path == "/mcp":
            req_id = body.get("id")
            method = body.get("method")
            try:
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return
                if method == "initialize":
                    res = {
                        "protocolVersion": negotiate_protocol((body.get("params") or {}).get("protocolVersion") or ""),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    }
                elif method == "ping":
                    res = {}
                elif method == "tools/list":
                    res = {"tools": available_tools()}
                elif method == "tools/call":
                    p = body.get("params") or {}
                    res = handle_tool(DB_PATH, p.get("name", ""), p.get("arguments") or {})
                else:
                    raise ValueError(f"Unknown method: {method}")
                return self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": res})
            except Exception as e:
                return self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": safe_error(e)}})

        self._send_json(404, {"error": "Not found"})


def main():
    reader(DB_PATH).close()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    sys.stderr.write(f"[memory-hub-cloud] listening on {HOST}:{PORT} db={DB_PATH}\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()
