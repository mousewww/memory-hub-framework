#!/usr/bin/env python3
"""Role registry: one source of truth for role prompts, versions and agent files."""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

ROLES = {
    "l2_distiller": {"version": "1.0", "prompt": "l2_distiller.md", "alias": "distill"},
    "event_extractor": {"version": "1.0", "prompt": "event_extractor.md"},
    "profile_synthesizer": {"version": "1.0", "prompt": "profile_synthesizer.md"},
    "critic": {
        "version": "0.2",
        "prompt": "critic.md",
        "tools": [
            "memory_search_exact", "memory_drilldown", "memory_recall",
            "memory_timeline", "memory_events", "memory_read_original", "memory_state",
        ],
    },
}


def system_prompt(role: str) -> str:
    spec = ROLES.get(role)
    if not spec:
        raise KeyError(role)
    p = PROMPTS_DIR / spec["prompt"]
    if not p.is_file():
        return ""
    return _strip_frontmatter(p.read_text(encoding="utf-8")).strip()


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            return parts[2].lstrip("\n")
    return text


def agent_markdown(role: str) -> str:
    """Generate opencode agent file with least-privilege permissions."""
    spec = ROLES[role]
    tools = spec.get("tools") or []
    lines = [
        "---",
        f"description: Memory Hub {role} role (v{spec['version']})",
        "mode: primary",
        "permissions:",
    ]
    if tools:
        for t in tools:
            lines.append(f'  - action: "{t}"')
            lines.append('    resource: "*"')
            lines.append('    effect: allow')
        lines.append('  - action: "*"')
        lines.append('    resource: "*"')
        lines.append('    effect: deny')
    else:
        lines.append('  - action: "*"')
        lines.append('    resource: "*"')
        lines.append('    effect: deny')
    lines += ["---", "", system_prompt(role), ""]
    return "\n".join(lines)


def install_agents(dst_dir: Path) -> list[Path]:
    dst_dir = Path(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for role in ROLES:
        p = PROMPTS_DIR / ROLES[role]["prompt"]
        if not p.is_file():
            continue
        out = dst_dir / f"{role}.md"
        out.write_text(agent_markdown(role), encoding="utf-8", newline="\n")
        written.append(out)
    return written
