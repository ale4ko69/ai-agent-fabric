"""Coordinate reviewed project-only updates without asserting client control."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable

from .project_update import project_update_preview, update_project_only
from .project_install import checked_directory


def _digest(value: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("utf-8")).hexdigest()


def update_many_preview(targets: list[str | Path], source_root: str | Path) -> dict[str, Any]:
    """Return the complete, reviewable batch, including failures, without writing."""
    if not targets:
        raise ValueError("At least one project target is required")
    source = checked_directory(source_root)
    projects = [checked_directory(target, owned=True) for target in targets]
    for i, project in enumerate(projects):
        for other in projects[:i]:
            if project == other or project in other.parents or other in project.parents:
                raise ValueError("Duplicate or nested project targets are not permitted")
    results = []
    for project in projects:
        try:
            results.append({"target": str(project), "status": "ready",
                            "preview": project_update_preview(project, source)})
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
            results.append({"target": str(project), "status": "blocked", "reason": str(error)})
    batch = {
        "schema_version": 1, "source": str(source), "projects": results,
        "status": "blocked" if any(item["status"] == "blocked" for item in results) else "ready",
        "consumer_control": "unsupported",
        "offline_notice": ("No client shutdown or restart prevention is provided. The operator "
                           "must establish and maintain an offline window for all selected projects "
                           "and affected worktrees throughout update and recovery."),
        "recovery_notice": "On failure, use project recover with the same trusted source after reviewing its preview.",
    }
    batch["preview_sha256"] = _digest(batch)
    return batch


def update_many(targets: list[str | Path], source_root: str | Path, *,
                offline_confirmed: bool, review: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """Review a batch, then update in order, stopping on any uncertainty.

    `review` receives the exact preview and must obtain an explicit decision. It is
    intentionally not a reusable digest flag or a claim of client control.
    """
    batch = update_many_preview(targets, source_root)
    if not offline_confirmed:
        return {"status": "blocked", "reason": "offline window not confirmed", "preview": batch}
    if any(item["status"] != "ready" for item in batch["projects"]):
        return {"status": "blocked", "reason": "one or more project previews are blocked", "preview": batch}
    if not review(batch):
        return {"status": "declined", "preview": batch}
    # Confirm the exact aggregate again before the first write; a digest identifies
    # a reviewed snapshot but is never treated as a review decision by itself.
    if update_many_preview(targets, source_root) != batch:
        return {"status": "blocked", "reason": "batch preview changed; review a fresh preview", "preview": batch}
    results = []
    entries = batch["projects"]
    for index, item in enumerate(entries):
        try:
            current = project_update_preview(item["target"], batch["source"])
            if current != item["preview"]:
                # An earlier update can legitimately affect a later preview. It
                # receives its own explicit, one-use decision before proceeding.
                revised = {"schema_version": 1, "target": item["target"], "preview": current,
                           "offline_notice": batch["offline_notice"]}
                revised["preview_sha256"] = _digest(revised)
                if not review(revised):
                    return {"status": "declined", "results": results,
                            "remaining": [entry["target"] for entry in entries[index:]]}
                if project_update_preview(item["target"], batch["source"]) != current:
                    raise ValueError("project preview changed after review")
            updated = update_project_only(item["target"], batch["source"],
                                          expected_preview_sha256=current["preview_sha256"],
                                          offline_confirmed=True)
            results.append({"target": item["target"], "status": "updated", "result": updated})
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
            results.append({"target": item["target"], "status": "failed", "reason": str(error),
                            "recovery": batch["recovery_notice"]})
            return {"status": "failed", "results": results,
                    "remaining": [entry["target"] for entry in entries[index + 1:]]}
    return {"status": "updated", "results": results, "remaining": []}
