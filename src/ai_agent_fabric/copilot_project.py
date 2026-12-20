"""Render the pinned Fabric roles for project-local Copilot CLI discovery."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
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
            "Stay within the project scope and Fabric gates. Tools do not grant permissions. "
            "Stop and report conflicting instructions or unsupported capabilities.",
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
            instructions.append(
                "Only Socrates invokes the pinned Fabric launcher for task coordination. After "
                "verifying the claim, load `project agent-context <project-root> --client copilot "
                "--role orchestrator --json` before task work. Before delegating, use the same "
                "command with the specialist's canonical role. Pass the verified project and "
                "role, applicable instructions, and the request's objective, scope, inputs, "
                "constraints and expected output in the handoff. Receive and verify the result "
                "and record it in Fabric memory yourself."
            )
            instructions.append(
                "For approved report-driven delivery, stay in this active claimed turn and use "
                "`socrates phase <project> coordinate --session <task> --client copilot "
                "--thread-id <actual-id> --data <json> --json`. Start with `{\"action\":\"next\"}` "
                "and use the phase preflight and finish shapes from the pinned workflow. "
                "On `invoke-specialist`, invoke the exact returned role/request once via "
                "the existing synchronous task tool, verify and acknowledge the result, then "
                "finish and continue in this turn. On `fresh_review`, prepare a new Athena "
                "request for the full merge-base-to-tip diff using the driver's exact "
                "`comparison`, even when the patch digest is unchanged. Do not fetch or move "
                "local main separately. After transfer, use `next` to reverify completed push "
                "or PR evidence and use the returned `after` cursor without re-reporting, "
                "reassigning or replaying the completed effect. "
                "On `invoke-local`, only surface the final "
                "worker report visibly. The driver owns Git/GitHub effects; never execute "
                "them separately. `reconcile-only` never authorizes resend. The persisted "
                "24-call / 120-second driver budget does not reset between turns. Surface "
                "the recorded stop, reason and next action. No chat wake, polling "
                "journals, callback bridge or owner relay."
            )
        else:
            instructions.append(
                "Only accept Fabric task work from its claimed Socrates session. Use the project "
                "and role context supplied in its handoff. If required inputs are missing or "
                "conflict with Fabric gates, report that to Socrates. Do not invoke the Fabric "
                "launcher, claim tasks, or access Fabric memory directly. Return results to "
                "Socrates for verification and recording."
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


RECEIPT = ".agent-fabric/copilot-project-installation.json"
BINDING = ".agent-fabric/fabric-binding.json"
DESTINATION = ".github/agents"


def agent_paths() -> dict[str, str]:
    return {
        f"{DESTINATION}/{persona}.agent.md": f"{AGENT_DIRECTORY}/{persona}.agent.md"
        for persona in sorted(PERSONAS.values())
    }


def installation_record(version: str, hashes: dict[str, str]) -> dict[str, Any]:
    if any(origin not in hashes for origin in agent_paths().values()):
        raise ValueError("Release does not contain the complete Copilot agent inventory")
    return {"schema_version": 1, "release": version, "files": {
        destination: hashes[origin] for destination, origin in agent_paths().items()
    }}


def _plan(target: str | Path) -> tuple[dict[str, Any], bytes, bytes, dict[str, bytes]]:
    from . import distribution
    from .project_install import (
        _check_case_alias, _check_path, _digest, _json_bytes, _managed_agent_conflict,
        checked_directory, load_project_installation,
    )

    project = checked_directory(target, owned=True)
    receipt = load_project_installation(project)
    version = receipt["fabric_release"]
    release = Path(receipt["fabric_home"]) / "releases" / version
    manifest = distribution._validate_installed_release(Path(receipt["fabric_home"]), version)
    path = project / BINDING
    binding_bytes = path.read_bytes()
    binding = json.loads(binding_bytes)
    distribution.validate_project_binding(binding)
    clients = distribution.binding_clients(binding)
    desired_binding = binding_bytes
    if "copilot" not in clients:
        clients = (*clients, "copilot")
        binding.update(schema_version=2, clients=list(clients))
        distribution.validate_project_binding(binding)
        desired_binding = _json_bytes(binding)
    receipt_path = project / RECEIPT
    _check_case_alias(receipt_path)
    previous = None
    if os.path.lexists(receipt_path):
        if not stat.S_ISREG(_check_path(receipt_path, owned=True).st_mode):
            raise ValueError("Copilot adapter receipt must be an ordinary file")
        previous = json.loads(receipt_path.read_bytes())
    for directory in (project / ".github", project / DESTINATION):
        _check_case_alias(directory)
        if os.path.lexists(directory) and not stat.S_ISDIR(_check_path(directory, owned=True).st_mode):
            raise ValueError(f"Copilot adapter directory is not ordinary: {directory.name}")
    files = {}
    expected = installation_record(version, manifest["files"])
    digests = expected["files"]
    for destination, origin in agent_paths().items():
        data = (release / origin).read_bytes()
        if digests[destination] != hashlib.sha256(data).hexdigest():
            raise ValueError(f"Copilot definition differs from pinned manifest: {origin}")
        files[destination] = data
    if previous is not None and previous != expected:
        raise ValueError("Copilot adapter receipt differs from the pinned release; reconcile before changing it")
    changes = {}
    for relative, data in files.items():
        destination = project / relative
        _check_case_alias(destination)
        if previous is None and os.path.lexists(destination):
            raise FileExistsError(f"Will not overwrite an existing Copilot agent: {relative}")
        if previous is not None and (
            not os.path.lexists(destination)
            or not stat.S_ISREG(_check_path(destination, owned=True).st_mode)
            or destination.read_bytes() != data
        ):
            changes[relative] = str(release / agent_paths()[relative])
    if changes:
        raise _managed_agent_conflict("Copilot", changes, version)
    plan = {
        "status": "installed" if previous else "ready-to-install", "project_root": str(project),
        "fabric_release": version, "clients": list(clients),
        "binding_before_sha256": hashlib.sha256(binding_bytes).hexdigest(),
        "binding_after_sha256": hashlib.sha256(desired_binding).hexdigest(),
        "files": digests, "client_discovery": "unverified",
    }
    plan["preview_sha256"] = _digest(plan)
    return plan, binding_bytes, desired_binding, files


def copilot_project_preview(target: str | Path) -> dict[str, Any]:
    return _plan(target)[0]


def install_copilot_project(
    target: str | Path, *, expected_preview_sha256: str,
) -> dict[str, Any]:
    from .project_install import _check_path, _json_bytes, _write_new, checked_directory
    from .project_update import _exclusive_update_lock, _replace_owned, UPDATE_JOURNAL

    project = checked_directory(target, owned=True)
    with _exclusive_update_lock(project):
        if os.path.lexists(project / UPDATE_JOURNAL):
            raise ValueError("Recover the pending runtime update before installing the Copilot adapter")
        plan, before, after, files = _plan(project)
        if plan["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Copilot adapter preview is stale; inspect a fresh preview")
        if plan["status"] == "installed" and before == after:
            return plan
        binding = project / BINDING
        temporary = binding.with_name(binding.name + ".copilot-install.tmp")
        if os.path.lexists(temporary):
            raise ValueError("Interrupted Copilot binding update requires inspection")
        if plan["status"] != "installed":
            for directory in (project / ".github", project / DESTINATION):
                directory.mkdir(exist_ok=True)
                _check_path(directory, owned=True)
            created = {}
            try:
                for name, content in files.items():
                    _write_new(project, name, content)
                    created[name] = content
                _write_new(project, RECEIPT, _json_bytes({
                    "schema_version": 1, "release": plan["fabric_release"], "files": plan["files"],
                }))
            except (OSError, ValueError):
                for name, content in created.items():
                    path = project / name
                    if stat.S_ISREG(_check_path(path, owned=True).st_mode) and path.read_bytes() == content:
                        path.unlink()
                raise
        if before != after:
            _replace_owned(binding, before, after, temporary)
        installed = copilot_project_preview(project)
        return installed
