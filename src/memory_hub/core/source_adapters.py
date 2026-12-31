"""Pluggable memory-source adapter registry.

Adding a source means registering a ``SourceAdapter`` here (or from an external
plugin via ``register``) instead of editing the source allowlist by hand. This
module stays import-light so ``hub_config`` can derive the default allowlist.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
_LOADED: dict[str, Any] = {}


@dataclass(frozen=True)
class SourceAdapter:
    name: str
    description: str
    handler: str = "origin"      # "sqlite" | "jsonl" | "origin"
    config_attr: str = ""        # hub_config attribute holding the input path
    experimental: bool = False
    module: str = ""             # optional module exposing run(db=...) for jsonl handlers

    def path(self) -> Any:
        if not self.config_attr:
            return None
        from memory_hub import hub_config

        return getattr(hub_config, self.config_attr, None)


ADAPTERS: dict[str, SourceAdapter] = {}


def register(adapter: SourceAdapter) -> SourceAdapter:
    if not adapter.name or adapter.name in ADAPTERS:
        raise ValueError(f"invalid or duplicate source adapter: {adapter.name!r}")
    ADAPTERS[adapter.name] = adapter
    return adapter


def get(name: str) -> SourceAdapter | None:
    return ADAPTERS.get(name)


def adapter_names() -> tuple[str, ...]:
    return tuple(ADAPTERS)


def load_module(ref: str):
    """Import an adapter module from a repo-relative ``.py`` path or a dotted name."""
    if not ref:
        raise ImportError("adapter has no module")
    if ref in _LOADED:
        return _LOADED[ref]
    if ref.endswith(".py"):
        path = (ROOT / ref).resolve()
        if not path.is_file():
            raise ImportError(f"adapter module not found: {ref}")
        name = "memory_hub_adapter_" + path.stem
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load adapter module: {ref}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    else:
        mod = importlib.import_module(ref)
    _LOADED[ref] = mod
    return mod


register(SourceAdapter("chatgpt", "ChatGPT export snapshot (SQLite)", "sqlite", "CHATGPT_DB"))
register(SourceAdapter("omnihist", "OmniHist snapshot; message origins declared below",
                       "sqlite", "OMNIHIST_DB"))
register(SourceAdapter("cloud-main", "Cloud memory app snapshot (SQLite)", "sqlite", "CLOUD_STATE_DB"))
for _origin in ("codex", "workbuddy", "dsh", "qoder", "opencode"):
    register(SourceAdapter(_origin, f"OmniHist origin tag: {_origin}"))
register(SourceAdapter(
    "claude-code",
    "Claude Code local session JSONL (experimental; upstream private format may change)",
    "jsonl", experimental=True, module="examples/adapters/claude_code/cc_sync.py",
))
