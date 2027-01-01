"""Differential tests: Python reference vs Rust `hub-rs` on the same fixtures."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_schema  # noqa: E402
from memory_hub.pipeline import secret_scan  # noqa: E402


def _rust_bin():
    exe = "hub-rs.exe" if os.name == "nt" else "hub-rs"
    for profile in ("debug", "release"):
        cand = BASE / "rust" / "target" / profile / exe
        if cand.is_file():
            return cand
    return None


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(_rust_bin(), "hub-rs binary not built (cargo build --manifest-path rust/Cargo.toml)")
class RustCliParityTest(unittest.TestCase):
    def test_secret_scan_matches_python(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "parity.db"
            db = sqlite3.connect(db_path)
            db.row_factory = sqlite3.Row
            hub_schema.ensure_schema(db)
            db.execute("insert into conversations(id,source,external_id,title) values('codex:a','codex','a','t')")
            db.execute("insert into conversations(id,source,external_id,title) values('chatgpt:b','chatgpt','b','t')")
            rows = [
                ("codex:a", "m1", "user", "key sk-" + "A" * 24),
                ("codex:a", "m2", "assistant", "aws AKIA" + "B" * 16),
                ("chatgpt:b", "m3", "user", "nothing here"),
                ("chatgpt:b", "m4", "user", "Bearer " + "x" * 32),
                ("chatgpt:b", "m5", "user", "api_key=" + "Z" * 24),
            ]
            for i, (cid, mid, role, body) in enumerate(rows):
                db.execute(
                    "insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
                    (cid, mid, i, role, 1700000000.0 + i, body),
                )
            db.commit()
            db.close()

            expected = secret_scan.scan(db_path)
            proc = subprocess.run(
                [str(_rust_bin()), "secret-scan", "--db", str(db_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), expected)

    def _health_env(self, root: Path, port: int) -> dict:
        env = os.environ.copy()
        for key in ("MEMORY_HUB_ALERT_WEBHOOK", "MEMORY_HUB_UNITS", "MEMORY_HUB_MODEL_FAMILY",
                    "MEMORY_HUB_DATA", "MEMORY_HUB_DB", "MEMORY_HUB_BACKUPS", "MEMORY_HUB_PROFILES",
                    "MEMORY_HUB_ALERT_LOG", "MEMORY_HUB_ENV"):
            env.pop(key, None)
        env.update({
            "MEMORY_HUB_DATA": str(root / "data"),
            "MEMORY_HUB_DB": str(root / "data" / "hot.db"),
            "MEMORY_HUB_BACKUPS": str(root / "backups"),
            "MEMORY_HUB_PROFILES": str(root / "profiles"),
            "MEMORY_HUB_ALERT_LOG": str(root / "data" / "alerts.log"),
            "MEMORY_HUB_PORT": str(port),
            "MEMORY_HUB_TOKEN": "parity-token",
        })
        return env

    def _run_python_health(self, env: dict) -> subprocess.CompletedProcess:
        code = (
            "import sys; sys.path.insert(0, r'%s'); "
            "from memory_hub.pipeline import health_check; sys.exit(health_check.main())"
        ) % str(BASE / "src")
        return subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-c", code], env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )

    def test_health_ok_and_failure_match_python(self):
        server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / "data").mkdir(parents=True, exist_ok=True)
                daily = root / "backups" / "daily"
                daily.mkdir(parents=True)
                (daily / "2026-12-31.db").write_bytes(b"")
                env = self._health_env(root, port)

                py_ok = self._run_python_health(env)
                rs_ok = subprocess.run(
                    [str(_rust_bin()), "health"], env=env,
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                )
                self.assertEqual(py_ok.returncode, 0, py_ok.stderr)
                self.assertEqual(rs_ok.returncode, 0, rs_ok.stderr)
                self.assertTrue(json.loads(py_ok.stdout)["ok"])
                self.assertTrue(json.loads(rs_ok.stdout)["ok"])

                empty = root / "empty-backups"
                empty.mkdir()
                env_fail = dict(env)
                env_fail["MEMORY_HUB_BACKUPS"] = str(empty)
                py_fail = self._run_python_health(env_fail)
                rs_fail = subprocess.run(
                    [str(_rust_bin()), "health"], env=env_fail,
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                )
                self.assertEqual(py_fail.returncode, 1)
                self.assertEqual(rs_fail.returncode, 1)
                self.assertEqual(json.loads(rs_fail.stdout), json.loads(py_fail.stdout))
                self.assertIn("Memory Hub 异常", (root / "data" / "alerts.log").read_text("utf-8"))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
