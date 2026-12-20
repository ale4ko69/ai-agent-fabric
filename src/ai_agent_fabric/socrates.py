"""The single write boundary for one task-local Socrates lifecycle.

Specialists return artifacts to Socrates; they never select Guard policy, mutate a
checklist, or write durable Fabric state themselves.  Client adapters invoke these
operations only while executing the task's Socrates instruction.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .guards import guard_definition
from .memory import _persist_guard_failure, advance_task_step, record_guard_retry_success, resolve_guard_failure, restore, socrates_write_scope


def record_guard_failure(
    project_root: Path,
    session_id: str,
    idempotency_key: str,
    incident_id: str,
    guard_id: str,
    evidence_artifact: str,
    fabric_home: Path | None = None,
    *, thread_id: str | None = None,
) -> dict[str, Any]:
    """Apply the bound release's immutable Guard definition to a real failure."""
    definition = guard_definition(project_root, guard_id, fabric_home)
    return _persist_guard_failure(
        project_root,
        session_id,
        idempotency_key,
        incident_id,
        definition["taxonomy"],
        definition["id"],
        evidence_artifact,
        definition["policy"],
        thread_id=thread_id,
    )


def transition_step(
    project_root: Path, session_id: str, step_id: str, status: str,
    closure_artifact: str | None = None, closure_reason: str | None = None,
    *, thread_id: str | None = None,
) -> dict[str, Any]:
    """Advance the Socrates-owned durable checklist in declared workflow order."""
    return advance_task_step(
        project_root, session_id, step_id, status, closure_artifact, closure_reason, thread_id=thread_id,
    )


def resolve_guard(
    project_root: Path, session_id: str, failure_key: str, evidence_artifact: str, owner_direction: str,
    *, thread_id: str | None = None,
) -> dict[str, Any]:
    """Persist an owner direction after a terminal Guard cause has been addressed."""
    return resolve_guard_failure(
        project_root, session_id, failure_key, evidence_artifact, owner_direction, thread_id=thread_id,
    )


def record_harness_signal(
    project_root: Path, category: str, task_id: str | None = None, artifact: str | None = None,
    *, thread_id: str | None = None,
) -> dict[str, str | None]:
    """Socrates-only entry point for behavioural retrospective signals."""
    from .harness import _record_signal

    with socrates_write_scope(project_root, task_id, thread_id):
        return _record_signal(project_root, category, task_id, artifact)


def diagnose(project_root: Path, session_id: str) -> dict[str, Any]:
    """Describe durable task state and next action without attempting recovery."""
    snapshot = restore(project_root, session_id)
    lifecycle = snapshot.get("lifecycle")
    if lifecycle is None:
        return {"status": "unknown", "reason": "lifecycle-missing", "recommended_action": "inspect-task-state", "observed": {"session_id": session_id}}
    continuation = lifecycle["continuation"]
    kind = continuation["kind"]
    return {
        "status": lifecycle["status"],
        "reason": continuation.get("reason", "workflow-running"),
        "recommended_action": continuation.get("recommended_action", "continue-current-step"),
        "observed": {
            "session_id": session_id,
            "next_action": lifecycle["next_action"],
            "continuation": kind,
            "guard_failures": snapshot["guard_failures"],
            "guard_outcomes": snapshot["guard_outcomes"],
            "guard_resolutions": snapshot["guard_resolutions"],
        },
    }
