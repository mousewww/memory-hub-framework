#!/usr/bin/env python3
"""On-demand opencode host for Memory Hub batches.

The heavy background `opencode serve --service` daemon (hundreds of MB) is not
needed when distillation runs in batches. This module provides a context
manager that opens an opencode host only while a batch is active and closes it
when the batch finishes or goes idle.

Modes (MEMORY_HUB_LLM_HOST_MODE):
  batch       start a temporary `opencode serve` on a free localhost port,
              point `opencode run --server <url>` at it, stop it on exit/idle
  standalone  add `--standalone` to each `opencode run` (private server per call)
  daemon      legacy behavior: connect to the machine-wide background service
"""
from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors


@dataclass
class HostHandle:
    """Arguments and environment that hub_llm.run_opencode should attach."""

    mode: str = "daemon"
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    proc: subprocess.Popen | None = None
    _stop = None
    _last_touch: float = field(default_factory=time.time)

    def touch(self) -> None:
        self._last_touch = time.time()


_ctx = threading.local()


def current_host() -> HostHandle:
    """Return the active host handle; inherit temporary server via env in children."""
    active = getattr(_ctx, "host", None)
    if active is not None:
        return active
    url = os.environ.get("MEMORY_HUB_LLM_SERVER_URL", "")
    if url:
        pw = os.environ.get("MEMORY_HUB_LLM_SERVER_PASSWORD", "")
        env = {"OPENCODE_SERVER_PASSWORD": pw} if pw else {}
        return HostHandle(mode="batch", extra_args=["--server", url], env=env, url=url)
    if hub_config.LLM_HOST_MODE == "standalone":
        return HostHandle(mode="standalone", extra_args=["--standalone"])
    return HostHandle(mode="daemon")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def _terminate(proc: subprocess.Popen) -> None:
    """Stop the process and its children on both POSIX and Windows."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True, timeout=8,
            )
        else:
            os.killpg(proc.pid, 15)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, 9)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception as e:
                hub_errors.warn("llm_host.terminate", e)


def _start_temp_server(port: int, password: str) -> subprocess.Popen:
    env = os.environ.copy()
    env["OPENCODE_SERVER_PASSWORD"] = password
    env.setdefault("PYTHONIOENCODING", "utf-8")
    kwargs = {
        "cwd": str(hub_config.BASE_DIR),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    binary = shutil.which("opencode") or "opencode"
    return subprocess.Popen(
        [binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
        **kwargs,
    )


def _wait_ready(proc: subprocess.Popen, port: int, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if _port_open(port):
            return True
        time.sleep(0.2)
    return False


@contextlib.contextmanager
def opencode_host(mode: str | None = None):
    """Open an opencode host for the duration of a batch, then close it.

    Yields a HostHandle. If the temporary server cannot start, degrades to
    `standalone` so the batch still works without any daemon.
    """
    chosen = (mode or hub_config.LLM_HOST_MODE).strip().lower()
    if chosen not in ("batch", "standalone", "daemon"):
        chosen = "batch"

    # Direct API mode needs no opencode process or local server at all.
    if hub_config.LLM_BACKEND == "api" and hub_config.LLM_KEY:
        yield HostHandle(mode="api")
        return

    if chosen == "standalone":
        handle = HostHandle(mode="standalone", extra_args=["--standalone"])
    elif chosen == "daemon":
        handle = HostHandle(mode="daemon")
    else:
        port = _free_port()
        password = secrets.token_urlsafe(24)
        proc = None
        try:
            proc = _start_temp_server(port, password)
            if not _wait_ready(proc, port, hub_config.LLM_SERVER_START_TIMEOUT_S):
                raise RuntimeError("temporary opencode serve did not become ready")
            handle = HostHandle(
                mode="batch",
                extra_args=["--server", f"http://127.0.0.1:{port}"],
                env={"OPENCODE_SERVER_PASSWORD": password},
                url=f"http://127.0.0.1:{port}",
                proc=proc,
            )
        except Exception:
            if proc is not None:
                _terminate(proc)
            # No daemon dependency: fall back to per-call private server.
            handle = HostHandle(mode="standalone", extra_args=["--standalone"])

    # Idle watchdog: close the temporary server if a batch stalls.
    stop_event = threading.Event()
    watchdog = None

    if handle.proc is not None and hub_config.LLM_IDLE_TIMEOUT_S > 0:
        def _watch():
            while not stop_event.wait(2.0):
                if time.time() - handle._last_touch > hub_config.LLM_IDLE_TIMEOUT_S:
                    _terminate(handle.proc)
                    return

        watchdog = threading.Thread(target=_watch, name="mh-opencode-idle", daemon=True)
        watchdog.start()

    prev = getattr(_ctx, "host", None)
    saved_env = {}
    export = {
        "MEMORY_HUB_LLM_SERVER_URL": handle.url,
        "MEMORY_HUB_LLM_SERVER_PASSWORD": handle.env.get("OPENCODE_SERVER_PASSWORD", ""),
    }
    if handle.mode == "standalone":
        export["MEMORY_HUB_LLM_HOST_MODE"] = "standalone"
    for k, v in export.items():
        if v:
            saved_env[k] = os.environ.get(k)
            os.environ[k] = v
    _ctx.host = handle
    try:
        yield handle
    finally:
        _ctx.host = prev
        for k, old in saved_env.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
        stop_event.set()
        if watchdog is not None:
            watchdog.join(timeout=3)
        if handle.proc is not None:
            _terminate(handle.proc)


def wake_if_needed(mode: str | None = None) -> bool:
    """True if the chosen mode requires an opencode binary at all."""
    return (mode or hub_config.LLM_HOST_MODE) != "daemon" or shutil.which("opencode") is not None
