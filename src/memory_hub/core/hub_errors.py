"""Centralised error reporting so failures are never silently swallowed."""
from __future__ import annotations

import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

from memory_hub import hub_config


def _line(tag: str, exc: BaseException) -> str:
    return f"[{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}] " \
           f"[memory-hub:{tag}] {type(exc).__name__}: {str(exc)[:300]}"


def warn(tag: str, exc: BaseException) -> None:
    """Best-effort path: emit a short diagnostic to stderr (captured by systemd/journal)."""
    try:
        sys.stderr.write(_line(tag, exc) + "\n")
    except Exception:
        pass


def alert(tag: str, exc: BaseException) -> None:
    """Critical path: write a durable alert in addition to stderr, so failures are visible."""
    warn(tag, exc)
    try:
        path: Path = hub_config.ALERT_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(_line(tag, exc) + "\n")
            fh.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__, limit=6)))
        path.chmod(0o600)
    except Exception:
        pass
