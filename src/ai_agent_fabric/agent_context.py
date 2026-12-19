"""Read a bound project's common and role-specific overlay instructions."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from .distribution import project_context


_ROLES = frozenset({"orchestrator", "explore", "plan", "opponent", "dev", "review", "validation", "maintenance", "design"})
_BLOCK_BEGIN = "<!-- fabric:agent-instructions begin -->"
_BLOCK_END = "<!-- fabric:agent-instructions end -->"
_ROLE = re.compile(r"<!-- fabric:agent ([a-z-]+) (begin|end) -->")


def agent_context(
    target: Path, role: str, home: Path | None = None, *, client: str | None = None,
) -> dict[str, Any]:
    """Return common text and exactly one role section, without modifying the overlay."""
    if role not in _ROLES:
        raise ValueError("Requested role is not a canonical Fabric technical role")
    context = project_context(target, home, client=client)
    if context["client"] not in {"codex", "copilot"}:
        raise ValueError("Agent overlay context requires a Codex or Copilot project binding")
    registry = json.loads(Path(context["shared_contracts"]["agent_profiles"]).read_text(encoding="utf-8"))
    entries = registry.get("profiles") if isinstance(registry, dict) else None
    if not isinstance(entries, list) or len(entries) != len(_ROLES) or {
        entry.get("id") for entry in entries if isinstance(entry, dict)
    } != _ROLES:
        raise ValueError("Pinned agent registry does not match canonical role identities")
    data = Path(context["project_contracts"]["overlay"]).read_bytes()
    content = data.decode("utf-8")
    common: list[str] = []
    sections: dict[str, list[str]] = {}
    inside = False
    block_seen = False
    current: str | None = None
    for line in content.splitlines(keepends=True):
        marker = line.removesuffix("\n").removesuffix("\r")
        if marker == _BLOCK_BEGIN:
            if inside or block_seen:
                raise ValueError("Repeated or nested agent instruction block")
            inside = block_seen = True
            continue
        if marker == _BLOCK_END:
            if not inside or current is not None:
                raise ValueError("Unbalanced agent instruction block")
            inside = False
            continue
        match = _ROLE.fullmatch(marker)
        if match:
            selected, action = match.groups()
            if not inside or selected not in _ROLES:
                raise ValueError("Unknown or misplaced agent instruction section")
            if action == "begin":
                if current is not None or selected in sections:
                    raise ValueError("Duplicate or nested agent instruction section")
                current = selected
                sections[current] = []
            else:
                if current != selected:
                    raise ValueError("Unbalanced agent instruction section")
                current = None
            continue
        stripped = marker.strip()
        if stripped.startswith("<!-- fabric:agent") and ("-->" not in stripped or stripped.endswith("-->")):
            raise ValueError("Malformed agent instruction delimiter")
        if inside:
            if current is not None:
                sections[current].append(line)
            elif marker.strip():
                raise ValueError("Only role sections are allowed inside the instruction block")
        else:
            common.append(line)
    if inside or current is not None:
        raise ValueError("Unbalanced agent instruction block")
    return {
        "role": role,
        "common_instructions": "".join(common),
        "agent_instructions": "".join(sections.get(role, [])),
        "overlay_sha256": hashlib.sha256(data).hexdigest(),
    }
