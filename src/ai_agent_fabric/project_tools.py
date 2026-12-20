"""Client-neutral discovery for Fabric's pinned project tools."""

from pathlib import Path
from typing import Any

from .distribution import project_context
from .installer import load_project_profile


def project_tool_catalog(target: Path, home: Path | None = None) -> dict[str, Any]:
    context = project_context(target, home)
    commands = load_project_profile(Path(context["project_root"]))["commands"]
    tools = [
        {
            "id": "fabric.project.context",
            "purpose": "Locate the pinned release and shared and project-owned contracts.",
            "inputs": {"target": "bound project path", "client": "optional bound client"},
            "output": {"format": "json", "fields": ["project_root", "client", "clients", "release",
                                                     "shared_contracts", "project_contracts"]},
            "errors": {"2": "Invalid arguments, project, binding, or selected client."},
            "example": "project context <target> --json",
        },
        {
            "id": "fabric.project.command-preview",
            "purpose": "Resolve one project-declared command and check whether the host supports it.",
            "inputs": {"target": "bound project path", "name": "exact declared command name"},
            "output": {"format": "json", "fields": ["name", "family", "command", "host"]},
            "errors": {"1": ["invalid_project", "undeclared_command", "unavailable_command"], "2": "Invalid arguments."},
            "example": "project command-preview <target> <name> --json",
        },
    ]
    return {
        "schema_version": 1,
        "release": context["release"],
        "tools": [
            {
                **tool, "version": 1, "owner": "AI Agent Fabric", "scope": "bound-project",
                "requirements": ["intact project binding", "pinned launcher"],
                "permissions": ["read project contracts"],
                "side_effects": [], "idempotent": True,
            }
            for tool in tools
        ],
        "project_commands": [
            {
                "name": name, "family": entry["family"], "owner": "project", "scope": "project-profile",
                "resolve_with": "fabric.project.command-preview",
            }
            for name, entry in sorted(commands.items())
        ],
    }
