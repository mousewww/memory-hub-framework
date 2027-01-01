#!/usr/bin/env python3
"""Portable configuration, path resolution and OS adapters for Memory Hub.

This is the single portability boundary: all machine-specific values come from
environment variables or ``.env`` at the project root, and OS-specific services
(file locks, scheduler hooks, systemd probes) are isolated here.

No user content, tokens, or absolute machine paths are hardcoded.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
BASE_DIR = SRC_DIR.parent.parent
DEFAULT_CONFIG = BASE_DIR / "config.json"


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE lines without overriding already-set environment variables."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k and k not in os.environ:
            os.environ[k] = v.strip().strip('"').strip("'")


_load_dotenv(BASE_DIR / ".env")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def env_set(name: str, default: str) -> set[str]:
    raw = env(name, default)
    return {x.strip() for x in raw.split(",") if x.strip()}


def env_list(name: str, default: str) -> list[str]:
    raw = env(name, default)
    return [x.strip() for x in raw.split(",") if x.strip()]


# ---------------------------------------------------------------------------
# Paths (all derived from BASE_DIR or explicit env overrides)
# ---------------------------------------------------------------------------
DATA_DIR = Path(env("MEMORY_HUB_DATA", str(BASE_DIR / "data"))).expanduser()
DB_PATH = Path(env("MEMORY_HUB_DB", str(DATA_DIR / "hot-memory.db"))).expanduser()
INBOX_DIR = Path(env("MEMORY_HUB_INBOX", str(DATA_DIR / "inbox"))).expanduser()
BACKUPS_DIR = Path(env("MEMORY_HUB_BACKUPS", str(DATA_DIR / "backups"))).expanduser()
BACKUP_DAILY_DIR = BACKUPS_DIR / "daily"
PROFILES_DIR = Path(env("MEMORY_HUB_PROFILES", str(DATA_DIR / "profiles"))).expanduser()
LOCK_PATH = Path(env("MEMORY_HUB_LOCK", str(DATA_DIR / ".sync.lock"))).expanduser()
V21_AUTO_LOCK = Path(env("MEMORY_HUB_V21_LOCK", str(DATA_DIR / ".v21-auto.lock"))).expanduser()
ALERT_LOG = Path(env("MEMORY_HUB_ALERT_LOG", str(DATA_DIR / "alerts.log"))).expanduser()
INGEST_TRIGGER = Path(env("MEMORY_HUB_INGEST_TRIGGER", str(DATA_DIR / ".ingest.trigger"))).expanduser()
COORD_LOCK = Path(env("MEMORY_HUB_COORD_LOCK", str(DATA_DIR / ".coord.lock"))).expanduser()
COORD_OWNER = Path(env("MEMORY_HUB_COORD_OWNER", str(DATA_DIR / ".coord.owner"))).expanduser()

ENV_FILE = Path(env("MEMORY_HUB_ENV", str(BASE_DIR / ".env"))).expanduser()
EMBED_ENV = Path(env("MEMORY_HUB_EMBED_ENV", str(BASE_DIR / "embed.env"))).expanduser()
LLM_ENV = Path(env("MEMORY_LLM_ENV", str(BASE_DIR / "llm.env"))).expanduser()
CLOUD_STATE_DB = Path(env("MEMORY_HUB_CLOUD_STATE_DB", str(DATA_DIR / "cloud-main-state.db"))).expanduser()

# Source adapters read snapshots from INBOX_DIR by default.
CHATGPT_DB = Path(env("MEMORY_HUB_CHATGPT_DB", str(INBOX_DIR / "chat-history.sqlite3"))).expanduser()
OMNIHIST_DB = Path(env("MEMORY_HUB_OMNIHIST_DB", str(INBOX_DIR / "omnihist.db"))).expanduser()

# HTTP / MCP server
HOST = env("MEMORY_HUB_HOST", "127.0.0.1")
PORT = env_int("MEMORY_HUB_PORT", 8765)
TOKEN = env("MEMORY_HUB_TOKEN", "")
TZ_OFFSET_HOURS = env_int("MEMORY_HUB_TZ_OFFSET", 8)

# Ingest allowlist
from memory_hub.core.source_adapters import adapter_names  # noqa: E402

ALLOWED_SOURCES = env_set("MEMORY_HUB_ALLOWED_SOURCES", ",".join(adapter_names()))

# ---------------------------------------------------------------------------
# LLM / embedding configuration (vendor neutral; set in .env)
# ---------------------------------------------------------------------------
LLM_BACKEND = env("MEMORY_HUB_LLM_BACKEND", "api").strip().lower()
LLM_BASE = env("MEMORY_LLM_BASE") or env("OPC_LLM_BASE", "")
LLM_KEY = env("MEMORY_LLM_KEY") or env("OPC_LLM_KEY", "")
LLM_MODEL = env("MEMORY_LLM_MODEL") or env("OPC_LLM_MODEL", "")
LLM_SESSION_ID = env("OPENCODE_SESSION_ID") or env("MEMORY_HUB_LLM_SESSION_ID", "")

MODEL_PRIMARY = env("MEMORY_HUB_MODEL", "")
MODEL_FALLBACK = env("MEMORY_HUB_FALLBACK_MODEL", "")
MODEL_LOW = env("MEMORY_HUB_MODEL_LOW", "")
MODEL_FALLBACK_LOW = env("MEMORY_HUB_FALLBACK_MODEL_LOW", "")

# Models matching these substrings are considered "fresh" LLM digests.
# Defaults accept any opencode provider prefix; override for your model chain.
# Leave blank unless you want to restrict "fresh" digests to a specific model family.
MODEL_FAMILY = env_list("MEMORY_HUB_MODEL_FAMILY", "")
# Optional prefix marking a free-tier model for quota-cooldown handling.
FREE_TIER_PREFIX = env("MEMORY_HUB_FREE_PREFIX", "")
FREE_LIMIT_COOLDOWN_S = env_int("MEMORY_HUB_FREE_COOLDOWN", 600)
DISTILL_AGENT = env("MEMORY_HUB_DISTILL_AGENT", "distill")
DISTILL_ARCHIVED = env("MEMORY_HUB_DISTILL_ARCHIVED", "1") != "0"

# On-demand opencode host: batch (temporary serve per batch), standalone (per call),
# or daemon (legacy machine-wide background service).
LLM_HOST_MODE = env("MEMORY_HUB_LLM_HOST_MODE", "batch").strip().lower()
LLM_IDLE_TIMEOUT_S = env_int("MEMORY_HUB_LLM_IDLE_TIMEOUT", 180)
LLM_SERVER_START_TIMEOUT_S = env_int("MEMORY_HUB_LLM_SERVER_START_TIMEOUT", 30)

# Profile layering & critic escalation
FOCUS_WINDOW_DAYS = env_int("MEMORY_HUB_FOCUS_WINDOW_DAYS", 90)
try:
    CRITIC_HIGH_CONFIDENCE = float(env("MEMORY_HUB_CRITIC_HIGH_CONFIDENCE", "0.8"))
except ValueError:
    CRITIC_HIGH_CONFIDENCE = 0.8
CRITIC_MAX_REVIEWS = env_int("MEMORY_HUB_CRITIC_MAX_REVIEWS", 3)
CRITIC_AGENT_ENABLED = env("MEMORY_HUB_CRITIC_AGENT", "0") not in ("", "0", "false", "no")
CRITIC_AGENT_MODEL = env("MEMORY_HUB_CRITIC_AGENT_MODEL", "")
CRITIC_AGENT_TIMEOUT_S = env_int("MEMORY_HUB_CRITIC_AGENT_TIMEOUT", 90)
CRITIC_AGENT_MAX_ROUNDS = env_int("MEMORY_HUB_CRITIC_AGENT_MAX_ROUNDS", 6)

# Zero-effort growth layer
OBS_ENABLED = env("MEMORY_HUB_OBS_ENABLED", "1") not in ("0", "false", "no")
GROWTH_ENABLED = env("MEMORY_HUB_GROWTH_ENABLED", "1") not in ("0", "false", "no")
GROWTH_WINDOW_MINUTES = env_int("MEMORY_HUB_GROWTH_WINDOW_MINUTES", 1440)
REVIEW_TTL_DAYS = env_int("MEMORY_HUB_REVIEW_TTL_DAYS", 14)

# Optional read-only aggregate bridge to an external ledger (never writes)
FINANCE_BRIDGE_ENABLED = env("MEMORY_HUB_FINANCE_BRIDGE", "0") not in ("0", "false", "no")
FINANCE_SNAPSHOT_FILE = env("MEMORY_HUB_FINANCE_SNAPSHOT", "")
FINANCE_SNAPSHOT_URL = env("MEMORY_HUB_FINANCE_URL", "")
FINANCE_TOKEN = env("MEMORY_HUB_FINANCE_TOKEN", "")
# Structured write bridge (own ledger Agent token, separate from memory MCP token)
FINANCE_WRITE_ENABLED = env("MEMORY_HUB_FINANCE_WRITE", "0") not in ("0", "false", "no")
# Human confirmation decisions stay CLI-only unless this explicit opt-in is set.
MCP_REVIEW_DECISIONS = env("MEMORY_HUB_MCP_REVIEW_DECISIONS", "0") not in ("0", "false", "no")
FINANCE_MAX_YUAN = env_int("MEMORY_HUB_FINANCE_MAX_YUAN", 10000)
FINANCE_API_URL = env("MEMORY_HUB_FINANCE_API", "")
FINANCE_AGENT_TOKEN = env("MEMORY_HUB_FINANCE_AGENT_TOKEN", "")


EMBED_BASE = env("EMBED_BASE", "")
EMBED_KEY = env("EMBED_KEY", "")
EMBED_MODEL = env("EMBED_MODEL", "")

ALERT_WEBHOOK = env("MEMORY_HUB_ALERT_WEBHOOK", "")
ALLOWED_RELAY_TOOLS = env_list(
    "MEMORY_HUB_RELAY_TOOLS",
    "memory_profile,memory_recall,memory_timeline,memory_drilldown,"
    "memory_search_exact,memory_read_original,memory_sync_status,"
    "memory_state,memory_tree,memory_save",
)
# Optional private extension modules (comma-separated dotted modules or .py
# paths) that register extra MCP tools via tools_catalog.register_tool.
# Empty by default so the public core exposes only its built-in tools.
TOOL_PLUGINS = env_list("MEMORY_HUB_TOOL_PLUGINS", "")
SYSTEMD_UNITS = env_list("MEMORY_HUB_UNITS", "")


def model_family_sql(column: str = "model") -> str:
    """Return a safe SQL predicate matching configured fresh model families."""
    safe = [(column if column.isidentifier() else "model"), ]
    col = safe[0]
    if not MODEL_FAMILY:
        return "1=1"
    parts = []
    for token in MODEL_FAMILY:
        parts.append(f"{col} like '%{token.replace(chr(39), chr(39)*2)}%'")
    return "(" + " or ".join(parts) + ")"


def ensure_dirs() -> None:
    for d in (DATA_DIR, INBOX_DIR, BACKUP_DAILY_DIR, PROFILES_DIR):
        d.mkdir(parents=True, exist_ok=True)


def module_cmd(module: str, *args: str) -> list[str]:
    """Command to invoke an internal module regardless of file layout."""
    import sys

    return [sys.executable, "-m", module, *args]


def cli_cmd(job: str, *args: str) -> list[str]:
    """Official ``mh.py`` entry command that bootstraps src/ without external PYTHONPATH."""
    import sys

    cmd = [sys.executable, str(BASE_DIR / "mh.py"), job]
    if args:
        cmd.extend(["--", *args])
    return cmd


def subprocess_env() -> dict:
    """Environment with src/ on PYTHONPATH for submodules invoked as scripts."""
    env = os.environ.copy()
    src = str(SRC_DIR.parent)
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def is_windows() -> bool:
    return os.name == "nt"


def has_systemd() -> bool:
    return shutil.which("systemctl") is not None and Path("/run/systemd/system").is_dir()


@contextlib.contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True):
    """Cross-platform advisory exclusive file lock (fcntl / msvcrt)."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        if is_windows():
            import msvcrt

            fh.seek(0)
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(fh.fileno(), mode, 1)
            except OSError as exc:
                raise BlockingIOError(f"lock busy: {lock_path}") from exc
            try:
                yield fh
            finally:
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            mode = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), mode)
            try:
                yield fh
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def mem_available_mb() -> int:
    """Best-effort available memory in MB; returns 9999 when undetectable."""
    if not is_windows():
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
        except (OSError, ValueError, IndexError):
            pass
        return 9999
    try:
        import ctypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = _MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(st)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        return int(st.ullAvailPhys // (1024 * 1024))
    except Exception:
        return 9999


def other_runners(names: tuple[str, ...] = ("memory_hub.pipeline.l2_run",
                                             "memory_hub.pipeline.reextract",
                                             "memory_hub.pipeline.l2_orchestrator")) -> list[str]:
    """Detect sibling batch runners; POSIX via /proc, Windows via WMI/PowerShell."""
    if not is_windows():
        found = []
        proc = Path("/proc")
        if not proc.is_dir():
            return found
        mine = os.getpid()
        for p in proc.iterdir():
            if not p.name.isdigit() or int(p.name) == mine:
                continue
            try:
                raw = (p / "cmdline").read_bytes().decode("utf-8", "ignore")
            except OSError:
                continue
            parts = [x for x in raw.split("\x00") if x]
            if not parts or "python" not in Path(parts[0]).name.lower():
                continue
            if any(Path(x).name in names for x in parts[1:]):
                found.append(f"{p.name}:{' '.join(parts)[:80]}")
        return found
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=10,
        )
        import json

        rows = json.loads(out.stdout or "[]")
        if isinstance(rows, dict):
            rows = [rows]
        return [
            f"{r.get('ProcessId')}:{str(r.get('CommandLine'))[:80]}"
            for r in rows
            if r.get("ProcessId") != os.getpid()
            and any(n in str(r.get("CommandLine") or "") for n in names)
        ]
    except Exception:
        return []


def schedule_retry(command: list[str], minutes: int = 20, unit: str = "memory-hub-v21-auto-retry") -> bool:
    """Schedule a one-shot retry via systemd-run (Linux) or schtasks (Windows)."""
    if not is_windows() and shutil.which("systemd-run"):
        try:
            r = subprocess.run(
                ["systemd-run", f"--on-active={minutes}min", f"--unit={unit}", "--collect"] + command,
                capture_output=True, text=True, timeout=20,
            )
            return r.returncode == 0
        except Exception:
            return False
    if is_windows() and shutil.which("schtasks"):
        try:
            import datetime

            when = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
            hhmm = when.strftime("%H:%M")
            cmd = " ".join(f'"{c}"' if " " in c else c for c in command)
            r = subprocess.run(
                ["schtasks", "/Create", "/TN", unit, "/SC", "ONCE", "/ST", hhmm, "/F", "/TR", cmd],
                capture_output=True, text=True, timeout=20,
            )
            return r.returncode == 0
        except Exception:
            return False
    return False
