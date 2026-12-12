"""A bounded, read-only snapshot for future project-local consumers.

Each source is independently labelled: this is not an atomic snapshot and does
not establish that a client or an agent is currently running.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any

from .distribution import project_context, project_status
from .harness import retrospective_input, signal_path
from .identifiers import require_task_id
from .task_specs import TASK_METADATA_FIELDS, WORK_CLASSES, task_root, validate_task


_SOURCE_NAMES = ("project", "tasks", "lifecycle", "guards", "roles", "health", "harness")
_CONTRACT = "schemas/project-data-v1.schema.json"


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _source(status: str, data: Any = None, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "observed_at": _timestamp(), "data": data, "reason": reason}


def _object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def _tasks(root: Path) -> list[dict[str, str]]:
    base = task_root(root)
    active = base / "active"
    if not os.path.lexists(active):
        return []
    if not active.resolve().is_relative_to(base) or not active.is_dir():
        raise ValueError("unsafe active task root")
    tasks: list[dict[str, str]] = []
    for package in sorted(active.iterdir()):
        if package.is_symlink() and not package.exists():
            raise ValueError("task package link is unresolved")
        if not package.is_dir():
            continue
        resolved = package.resolve(strict=True)
        if not resolved.is_relative_to(active.resolve()):
            raise ValueError("task package escapes active root")
        metadata_path = package / "task.json"
        if not metadata_path.resolve(strict=True).is_relative_to(resolved):
            raise ValueError("task metadata escapes package")
        metadata = _object(metadata_path)
        if set(metadata) != TASK_METADATA_FIELDS or type(metadata.get("schema_version")) is not int or metadata["schema_version"] != 1:
            raise ValueError("invalid task metadata shape or version")
        identifier = require_task_id(metadata.get("id"))
        if identifier != package.name or metadata.get("status") not in {"active", "archived"}:
            raise ValueError("invalid task metadata")
        title, work_class = metadata.get("title"), metadata.get("work_class")
        if not isinstance(title, str) or not title.strip() or work_class not in WORK_CLASSES:
            raise ValueError("invalid task metadata")
        tracker = metadata.get("tracker")
        if (not isinstance(tracker, dict) or set(tracker) != {"provider", "reference", "url"}
                or not isinstance(tracker.get("provider"), str) or not tracker["provider"].strip()
                or any(tracker.get(field) is not None and not isinstance(tracker[field], str)
                       for field in ("reference", "url"))):
            raise ValueError("invalid tracker")
        workflow = metadata.get("workflow")
        if (not isinstance(workflow, dict) or set(workflow) != {"schema_version", "spec_revision", "plan_revision"}
                or type(workflow.get("schema_version")) is not int or workflow["schema_version"] != 1
                or any(type(workflow.get(field)) is not int or workflow[field] < 1
                       for field in ("spec_revision", "plan_revision"))):
            raise ValueError("invalid workflow")
        # The canonical read-only validator checks every required artifact with
        # strict resolution and package containment. Never expose its paths/errors.
        if validate_task(root, identifier):
            raise ValueError("invalid task package")
        if metadata["status"] == "active":
            tasks.append({"id": identifier, "title": title, "work_class": work_class})
    return tasks


def _roles(path: Path) -> list[dict[str, Any]]:
    profiles = _object(path)
    if profiles.get("schema_version") != 1 or not isinstance(profiles.get("profiles"), list):
        raise ValueError("unsupported profile version")
    result = []
    seen: set[str] = set()
    for item in profiles["profiles"]:
        if not isinstance(item, dict):
            raise ValueError("invalid profile")
        fields = {key: item.get(key) for key in ("id", "persona", "purpose", "activation", "capabilities")}
        if (any(not isinstance(fields[key], str) or not fields[key] for key in ("id", "persona", "purpose", "activation"))
                or not isinstance(fields["capabilities"], list)
                or any(not isinstance(cap, str) for cap in fields["capabilities"])
                or fields["id"] in seen):
            raise ValueError("invalid profile")
        seen.add(fields["id"])
        result.append(fields)
    return result


def project_data(project_root: Path, fabric_home: Path | None = None) -> dict[str, Any]:
    """Return schema-v1 data with no writes or implicit repair.

    Lifecycle and Guard records are read only from a prior explicit export;
    refresh never opens SQLite or creates export state.
    """
    root = project_root.resolve()
    output: dict[str, Any] = {"schema_version": 1, "captured_at": _timestamp(), "sources": {}}
    sources = output["sources"]
    for name in _SOURCE_NAMES:
        sources[name] = _source("unavailable", reason="project_unavailable")
    try:
        status = project_status(root, fabric_home)
        if status.get("status") != "bound":
            sources["project"] = _source("unavailable", reason="project_not_bound")
            return output
        context = project_context(root, fabric_home)
        release = Path(context["release_root"])
        contract = release / _CONTRACT
        if not contract.is_file() or not contract.resolve().is_relative_to(release.resolve()):
            for name in _SOURCE_NAMES:
                sources[name] = _source("unsupported", reason="pinned_release_unsupported")
            return output
        profile = _object(Path(context["project_contracts"]["profile"]))
        sources["project"] = _source("available", {
            "name": profile["project_name"], "binding_status": "bound",
            "client": context["client"], "release": context["release"],
            "update_available": context["update_available"],
        })
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        sources["project"] = _source("error", reason="project_invalid")
        return output

    try:
        sources["tasks"] = _source("available", _tasks(root))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        sources["tasks"] = _source("error", reason="tasks_invalid")

    try:
        role_path = Path(context["shared_contracts"]["agent_profiles"])
        if not role_path.resolve(strict=True).is_relative_to(release.resolve()):
            raise ValueError("role source escapes release")
        sources["roles"] = _source("available", _roles(role_path))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        sources["roles"] = _source("error", reason="roles_invalid")

    for name in ("lifecycle", "guards", "health"):
        sources[name] = _source("unsupported", reason="safe_memory_read_unavailable")

    if os.name == 'nt' and sources['tasks']['status'] == 'available':
        try:
            from .task_export_adapter import parse_export
            from .windows_export_store import project_state_handle, read_store
            with project_state_handle(root) as state:
                stored = read_store(state)
            if stored is None:
                for name in ('lifecycle', 'guards'):
                    sources[name] = _source('unavailable', reason='export_missing')
            else:
                binding, raw = stored
                exported = parse_export(raw, binding, datetime.now(timezone.utc))
                for name in ('lifecycle', 'guards'):
                    sources[name] = _source('available', exported[name])
                    sources[name]['observed_at'] = exported['collection_completed_at']
        except ValueError as error:
            unsupported = str(error).startswith('unsupported')
            for name in ('lifecycle', 'guards'):
                sources[name] = _source('unsupported' if unsupported else 'error',
                                        reason='export_platform_unsupported' if unsupported else 'export_invalid')
        except (OSError, TypeError, UnicodeError):
            for name in ('lifecycle', 'guards'):
                sources[name] = _source('error', reason='export_unavailable')

    try:
        # The helper only reads project-local validated state and signal files.
        signals = signal_path(root)
        if not signals.exists():
            sources["harness"] = _source("unavailable", reason="harness_signals_missing")
            return output
        if not signals.is_file():
            raise ValueError("signal source is not a regular file")
        snapshot = retrospective_input(root)
        if not signals.is_file():
            sources["harness"] = _source("unavailable", reason="harness_signals_missing")
            return output
        window = snapshot["snapshot"]
        sources["harness"] = _source("available", {
            "snapshot_start": window["start_offset"], "snapshot_end": window["end_offset"],
            "snapshot_sha256": window["sha256"], "generated_at": snapshot["generated_at"],
            "signals": snapshot["signals"][:100], "signal_count": len(snapshot["signals"]),
        })
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        sources["harness"] = _source("error", reason="harness_invalid")
    return output
