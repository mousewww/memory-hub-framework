"""Pluggable memory-source adapter registry.

Adding a source means registering a ``SourceAdapter`` here (or from an external
plugin via ``register``) instead of editing the source allowlist by hand. This
module stays import-light so ``hub_config`` can derive the default allowlist.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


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


register(SourceAdapter("chatgpt", "ChatGPT export snapshot (SQLite)", "sqlite", "CHATGPT_DB"))
register(SourceAdapter("omnihist", "OmniHist snapshot; message origins declared below",
                       "sqlite", "OMNIHIST_DB"))
register(SourceAdapter("cloud-main", "Cloud memory app snapshot (SQLite)", "sqlite", "CLOUD_STATE_DB"))
for _origin in ("codex", "workbuddy", "dsh", "qoder", "opencode"):
    register(SourceAdapter(_origin, f"OmniHist origin tag: {_origin}"))
register(SourceAdapter(
    "claude-code",
    "Claude Code local session JSONL (experimental; upstream private format may change)",
    "jsonl", experimental=True, module="memory_hub.pipeline.cc_sync",
))
