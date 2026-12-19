"""Render the pinned Fabric roles for project-local Copilot CLI discovery."""

from __future__ import annotations

import json
from typing import Any

from .codex_project import PERSONAS


AGENT_DIRECTORY = "adapters/copilot-project/agents"

_TOOLS = {
    "orchestrator": ("read", "search", "shell", "task"),
    "dev": ("read", "search", "edit", "shell"),
}


def render_project_agents(
    profiles: dict[str, Any], documents: dict[str, bytes],
) -> dict[str, bytes]:
    entries = profiles.get("profiles")
    if profiles.get("schema_version") != 1 or not isinstance(entries, list):
        raise ValueError("Copilot project rendering requires the canonical profile registry")
    rendered = {}
    for profile in entries:
        role = profile["id"]
        persona = PERSONAS.get(role)
        if persona is None or persona in rendered or profile["persona"].lower() != persona:
            raise ValueError("Copilot project persona identities do not match the canonical registry")
        fields = {
            "name": profile["persona"],
            "description": profile["purpose"],
            "tools": _TOOLS.get(role, ("read", "search")),
            "strict-tools-list": True,
        }
        instructions = [
            "Use only the pinned Fabric launcher and project scope. Tools do not grant permissions.",
            f"Load `project agent-context <project-root> --client copilot --role {role} --json` "
            "before task work. Apply the project and role instructions only within Fabric gates; "
            "report conflicts or unsupported capabilities and stop before acting.",
            "Codex-specific directions in the companion apply only to Codex.",
        ]
        if role == "orchestrator":
            fields["disable-model-invocation"] = True
            instructions.append(
                "Run as the main agent of a real, visible Copilot CLI session, not as a native "
                "subagent. Before advancing task state, verify that this release supports Copilot "
                "task ownership and this real session has claimed the task. Never substitute "
                "a Copilot session ID for a Codex thread ID. Report progress and decisions here."
            )
        else:
            instructions.append(
                "Only accept Fabric task work from its claimed Socrates session. "
                "Never claim tasks or write durable memory."
            )
        if "bash-read-only" in profile["capabilities"]:
            instructions.append("Do not use shell: this adapter has no scoped read-only Bash tool.")
        if "write-task-artifact" in profile["capabilities"]:
            instructions.append(
                "Return drafts to Socrates until a scoped task-artifact write tool is available; "
                "do not replace it with unrestricted editing."
            )
        header = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items())
        body = "\n\n".join(instructions)
        canonical = json.dumps(profile, ensure_ascii=False, sort_keys=True)
        companion = documents[persona].decode("utf-8").replace("\r\n", "\n").rstrip()
        rendered[persona] = (
            f"---\n{header}\n---\n\n{body}\n\n"
            f"Canonical role: `{role}`.\n\n```json\n{canonical}\n```\n\n{companion}\n"
        ).encode("utf-8")
    if set(rendered) != set(PERSONAS.values()):
        raise ValueError("Copilot project rendering requires every canonical persona")
    return rendered
