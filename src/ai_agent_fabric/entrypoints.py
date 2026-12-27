from __future__ import annotations

import json
import hashlib
import shutil
import sqlite3
import stat
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .harness import flush_guard_traces, resume_snapshot
from .memory import (
    activate_task_lifecycle, archive_completed_lifecycle, database_path, get_project_root_chat, initialize,
    observe_task_memory, prepare_socrates_chat, record, require_current_schema, restore as restore_memory,
    record_project_root_chat,
)
from .identifiers import require_task_id, slugify
from .task_specs import (
    apply_missing_task_metadata, archive_task as archive_task_package, archived_package_path,
    create_task, new_product_context, package_path, preview_missing_task_metadata, task_root, workflow_steps,
)


ROOT_CHAT_CLIENTS = {"codex", "copilot", "claude"}
ROOT_CHAT_HOST_CLIENTS = {"codex"}
ROOT_CHAT_ACTIONS = {"find-root", "create-root", "deliver-task"}


def prepare_project_root_route(project_root: Path, task_id: str, task_title: str, client: str) -> dict[str, object]:
    """Prepare an external host request without claiming runtime access to chat APIs."""
    root = project_root.resolve()
    stable_id = require_task_id(task_id)
    if not isinstance(client, str) or client not in ROOT_CHAT_CLIENTS:
        return {
            "status": "unsupported",
            "reason": "No project Root host adapter is declared for this client",
            "client": client,
            "task_id": stable_id,
            "project_ref": str(root),
        }
    if client not in ROOT_CHAT_HOST_CLIENTS:
        return {
            "status": "unsupported",
            "reason": f"No verified project-scoped Root host adapter is available for {client} in this session",
            "client": client,
            "task_id": stable_id,
            "project_ref": str(root),
        }
    if not isinstance(task_title, str) or not task_title.strip():
        raise ValueError("A task title is required to prepare Root delivery")
    if not database_path(root).is_file():
        return {
            "status": "unsupported",
            "reason": "Project-local memory is unavailable, so no durable Root identity can be checked",
            "client": client,
            "task_id": stable_id,
            "project_ref": str(root),
        }
    saved = get_project_root_chat(root, client)
    marker = _project_root_marker(root, client)
    request: dict[str, object] = {
        "schema_version": 1,
        "request_id": uuid.uuid4().hex,
        "action": "find-root",
        "project_ref": str(root),
        "client": client,
        "task_id": stable_id,
        "task_title": task_title.strip(),
        "root_marker": marker,
        "identity_rule": "Match the exact marker in a thread that is verified as belonging to this exact project and client. Never select by title or recency.",
        "host_operations": ["list_threads_by_exact_project", "read_thread_for_root_marker", "create_thread_with_root_marker", "send_task_to_thread", "read_thread_receipt"],
        "delivery_payload": {"task_id": stable_id, "title": task_title.strip()},
        "host_boundary": "The pinned Fabric runtime cannot invoke host chat APIs. The current host must perform list/read/create/send and return a structured result.",
    }
    if saved is not None:
        request["expected_thread_id"] = saved["thread_id"]
        request["previous_verification_ref"] = saved["verification_ref"]
    return {"status": "host-request-required", "host_request": request}


def process_project_root_host_result(
    project_root: Path,
    host_request: dict[str, object],
    host_result: dict[str, object],
) -> dict[str, object]:
    """Validate exact host identity and receipt evidence, then request the next action or persist Root."""
    root = project_root.resolve()
    if not isinstance(host_request, dict) or not isinstance(host_result, dict):
        raise ValueError("Root host request and result must be JSON objects")
    if host_request.get("schema_version") != 1 or host_request.get("action") not in ROOT_CHAT_ACTIONS:
        raise ValueError("Unsupported Root host request shape")
    client = host_request.get("client")
    task_id = host_request.get("task_id")
    if (
        host_request.get("project_ref") != str(root)
        or not isinstance(client, str)
        or client not in ROOT_CHAT_CLIENTS
        or not isinstance(task_id, str)
        or not isinstance(host_request.get("request_id"), str)
        or not isinstance(host_request.get("task_title"), str)
        or not host_request.get("task_title", "").strip()
        or not isinstance(host_request.get("root_marker"), str)
        or host_request.get("root_marker") != _project_root_marker(root, client)
    ):
        raise ValueError("Root host request does not match this exact project, client, or task")
    task_id = require_task_id(task_id)
    action = host_request["action"]
    expected = {
        "request_id": host_request["request_id"],
        "action": action,
        "project_ref": str(root),
        "client": client,
        "task_id": task_id,
    }
    if any(host_result.get(key) != value for key, value in expected.items()):
        raise ValueError("Root host result does not match the exact request, project, client, and task")
    outcome = host_result.get("outcome")
    if outcome == "unsupported":
        reason = host_result.get("reason")
        return {"status": "unsupported", "reason": reason if isinstance(reason, str) else "Host adapter unavailable", "host_result": host_result}
    if outcome == "ambiguous":
        return {"status": "ambiguous", "reason": "Host identity candidates are ambiguous; do not create a replacement", "host_result": host_result}

    if action == "find-root":
        if outcome == "not-found":
            candidates = host_result.get("candidate_thread_ids")
            discovery_ref = host_result.get("verification_ref")
            if host_request.get("expected_thread_id") is not None:
                return {"status": "ambiguous", "reason": "Previously recorded Root could not be verified; do not create a replacement", "host_result": host_result}
            if (not _verified_root_inventory(host_result) or candidates != []
                    or host_result.get("project_verified") is not True or host_result.get("client_verified") is not True
                    or not _valid_host_reference(discovery_ref)):
                return {"status": "ambiguous", "reason": "Root search did not classify every existing project thread, so absence is unproven", "host_result": host_result}
            next_request = _root_host_request(root, host_request, "create-root")
            next_request["discovery_ref"] = discovery_ref
            next_request["prior_action"] = "find-root"
            next_request["prior_outcome"] = "not-found"
            next_request["discovery_complete"] = True
            next_request["prior_project_thread_ids"] = host_result["project_thread_ids"]
            next_request["prior_unverified_thread_ids"] = host_result["unverified_thread_ids"]
            next_request["prior_candidate_thread_ids"] = host_result["candidate_thread_ids"]
            return {"status": "host-request-required", "host_request": next_request}
        if outcome != "found":
            raise ValueError("find-root result must be found, not-found, ambiguous, or unsupported")
        thread_id = host_result.get("thread_id")
        candidates = host_result.get("candidate_thread_ids")
        verification_ref = host_result.get("verification_ref")
        if (not _verified_root_inventory(host_result) or not _valid_host_reference(thread_id) or candidates != [thread_id]
                or host_result.get("project_verified") is not True or host_result.get("client_verified") is not True
                or host_result.get("identity_verified") is not True
                or host_result.get("matched_root_marker") != host_request["root_marker"]
                or not _valid_host_reference(verification_ref)):
            return {"status": "ambiguous", "reason": "Host did not verify exactly one Root thread identity", "host_result": host_result}
        expected_thread = host_request.get("expected_thread_id")
        if expected_thread is not None and thread_id != expected_thread:
            return {"status": "ambiguous", "reason": "Saved Root identity differs from host readback", "host_result": host_result}
        next_request = _root_host_request(root, host_request, "deliver-task")
        next_request.update({"expected_thread_id": thread_id, "verification_ref": verification_ref})
        return {"status": "host-request-required", "host_request": next_request}

    if action == "create-root":
        if (outcome != "created" or host_request.get("prior_action") != "find-root"
                or host_request.get("prior_outcome") != "not-found" or host_request.get("discovery_complete") is not True
                or host_request.get("prior_unverified_thread_ids") != []
                or host_request.get("prior_candidate_thread_ids") != []
                or not isinstance(host_request.get("prior_project_thread_ids"), list)
                or not _valid_host_reference(host_request.get("discovery_ref"))):
            raise ValueError("create-root requires a complete not-found search and a verified created thread")
        thread_id = host_result.get("thread_id")
        verification_ref = host_result.get("verification_ref")
        if (not _verified_root_inventory(host_result) or host_result.get("candidate_thread_ids") != [thread_id]
                or not _valid_host_reference(thread_id) or host_result.get("project_verified") is not True
                or host_result.get("client_verified") is not True or host_result.get("identity_verified") is not True
                or host_result.get("matched_root_marker") != host_request["root_marker"]
                or not _valid_host_reference(verification_ref)):
            return {"status": "ambiguous", "reason": "Host did not read back the created Root thread identity", "host_result": host_result}
        next_request = _root_host_request(root, host_request, "deliver-task")
        next_request.update({"expected_thread_id": thread_id, "verification_ref": verification_ref})
        return {"status": "host-request-required", "host_request": next_request}

    if action == "deliver-task":
        thread_id = host_request.get("expected_thread_id")
        verification_ref = host_request.get("verification_ref")
        receipt_ref = host_result.get("receipt_ref")
        if (
            outcome != "delivered"
            or host_result.get("acknowledged") is not True
            or host_result.get("acknowledged_task_id") != task_id
            or host_result.get("project_verified") is not True
            or host_result.get("client_verified") is not True
            or host_result.get("identity_verified") is not True
            or host_result.get("thread_id") != thread_id
            or host_result.get("verification_ref") != verification_ref
            or not _valid_host_reference(receipt_ref)
        ):
            return {"status": "unsupported", "reason": "Host did not verify an acknowledged task receipt in the exact Root thread", "host_result": host_result}
        stored = record_project_root_chat(root, client, str(thread_id), str(verification_ref), task_id, str(receipt_ref))
        return {"status": "delivered", "client": client, "project_ref": str(root), "task_id": task_id,
                "thread_id": stored["thread_id"], "receipt_ref": stored["receipt_ref"]}
    raise ValueError("Unsupported Root host action")


def _root_host_request(root: Path, prior: dict[str, object], action: str) -> dict[str, object]:
    if action not in ROOT_CHAT_ACTIONS:
        raise ValueError("Unsupported Root host action")
    request = {
        "schema_version": 1,
        "request_id": uuid.uuid4().hex,
        "action": action,
        "project_ref": str(root),
        "client": prior["client"],
        "task_id": prior["task_id"],
        "task_title": prior["task_title"],
        "root_marker": prior["root_marker"],
        "host_operations": prior["host_operations"],
        "delivery_payload": prior["delivery_payload"],
        "host_boundary": prior.get("host_boundary", "The pinned Fabric runtime cannot invoke host chat APIs; use the actual selected-client host adapter."),
    }
    return request


def _project_root_marker(root: Path, client: str) -> str:
    digest = hashlib.sha256(f"{root}\0{client}".encode("utf-8")).hexdigest()
    return f"ai-agent-fabric-root:v1:{digest}"


def _valid_host_reference(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 512 and not any(ord(character) < 32 for character in value)


def _verified_root_inventory(result: dict[str, object]) -> bool:
    project_threads = result.get("project_thread_ids")
    candidates = result.get("candidate_thread_ids")
    unverified = result.get("unverified_thread_ids")
    if result.get("root_identity_scan_complete") is not True:
        return False
    for values in (project_threads, candidates, unverified):
        if not isinstance(values, list) or any(not _valid_host_reference(item) for item in values) or len(set(values)) != len(values):
            return False
    return set(candidates).issubset(project_threads) and set(unverified).issubset(project_threads) and not unverified


def work_router(project_root: Path, selector: str | None = None) -> dict[str, Any]:
    """Choose one local Fabric path without creating state or executing project commands."""
    root = project_root.resolve()
    tasks, diagnostics = _active_tasks(root)
    result: dict[str, Any]
    if selector:
        selected_id = slugify(selector)
        if any(task["id"] == selected_id for task in tasks):
            result = {"route": "restore", "task_id": selected_id, "next_command": "restore"}
        else:
            damaged = next((item for item in diagnostics if item["task_id"] == selected_id), None)
            if damaged is not None:
                result = {"route": "incomplete-task", "task_id": selected_id, "diagnostic": damaged}
            else:
                result = {"route": "start", "requested_id": selected_id, "next_command": "start"}
    elif len(tasks) == 1:
        result = {"route": "restore", "task_id": tasks[0]["id"], "next_command": "restore"}
    elif tasks:
        result = {
            "route": "select-task",
            "tasks": tasks,
            "next_command": "restore <task-id>",
        }
    elif diagnostics:
        result = {"route": "incomplete-tasks"}
    else:
        result = {"route": "start", "next_command": "start"}
    if diagnostics:
        result["diagnostics"] = diagnostics
    return result


def start_preview(project_root: Path, title: str, work_class: str, task_id: str | None = None, *, new_product: bool = False) -> dict[str, str]:
    """Показать пакет; opt-in из CLI допустим только внутри обычного planned workflow."""
    if new_product and work_class != "planned":
        raise ValueError("New Product requires planned work")
    stable_id = require_task_id(task_id) if task_id is not None else slugify(title)
    package = package_path(project_root, stable_id)
    if package.exists():
        raise FileExistsError(f"Task package already exists: {package}")
    preview = {
        "task_id": stable_id,
        "work_class": work_class,
        "package": str(package),
        "action": "create-project-local-task-package-and-request-separate-socrates-chat",
    }
    if new_product:
        preview["mode"] = "new-product"
    return preview


def start_task(project_root: Path, title: str, work_class: str, task_id: str | None = None, *,
               new_product: bool = False, client_selection: dict[str, str] | None = None) -> dict[str, Any]:
    """После подтверждения start сохранить opt-in в пакете до передачи отдельному Socrates."""
    start_preview(project_root, title, work_class, task_id, new_product=new_product)
    root = project_root.resolve()
    stable_id = require_task_id(task_id) if task_id is not None else slugify(title)
    _ensure_memory(root)
    package = create_task(root, title, work_class, stable_id, new_product=new_product)
    try:
        lifecycle = activate_task_lifecycle(
            root, stable_id, title, str(package.relative_to(root)).replace("\\", "/"), workflow_steps(work_class), "start",
            {"task_package": str(package.relative_to(root)).replace("\\", "/")},
        )
        prepare_socrates_chat(root, stable_id)
    except BaseException:
        # Package publication is compensated on lifecycle failure; never strand a new orphan.
        shutil.rmtree(package, ignore_errors=True)
        raise
    flush_guard_traces(root)
    result: dict[str, Any] = {"package": str(package), "task_id": stable_id,
                              "socrates_chat_request": _socrates_chat_request(stable_id, title, client_selection)}
    if new_product:
        result["mode"] = "new-product"
        result["socrates_chat_request"].update(new_product_context(root, stable_id))
    return result


def recover_unicode_package(project_root: Path, source_name: str, task_id: str | None = None, *, apply: bool = False) -> dict[str, str]:
    """Preview or migrate one legacy Unicode active package without direct SQLite edits."""
    root = project_root.resolve()
    source = task_root(root) / "active" / source_name
    if not source.is_dir() or source.name != source_name:
        raise ValueError("recovery source must name one existing active package directory")
    metadata_path = source / "task.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if not isinstance(metadata, dict) or not isinstance(metadata.get("title"), str) or not isinstance(metadata.get("work_class"), str):
        raise ValueError("legacy package task.json is invalid")
    stable_id = require_task_id(task_id) if task_id is not None else slugify(metadata["title"])
    destination = package_path(root, stable_id)
    if destination.exists() and destination != source:
        raise FileExistsError(f"Task package already exists: {destination}")
    result = {"source": str(source), "task_id": stable_id, "package": str(destination), "action": "rename-package-update-task-json-and-start-socrates"}
    if not apply:
        return result
    if database_path(root).is_file():
        require_current_schema(root)
    else:
        initialize(root)
    metadata["id"] = stable_id
    temporary = metadata_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(metadata_path)
    source.replace(destination)
    try:
        activate_task_lifecycle(root, stable_id, metadata["title"], str(destination.relative_to(root)).replace("\\", "/"), workflow_steps(metadata["work_class"]), "start")
        prepare_socrates_chat(root, stable_id)
        record(root, stable_id, "task-recovered", "orchestrator", "unicode-package-recovered", {"task_package": str(destination.relative_to(root)).replace("\\", "/")})
    except BaseException:
        destination.replace(source)
        raise
    return result


def restore_task(project_root: Path, task_id: str, *, client_selection: dict[str, str] | None = None) -> dict[str, Any]:
    """Return task context without letting Root resume or impersonate Socrates."""
    root = project_root.resolve()
    package = package_path(root, task_id)
    if not package.is_dir():
        raise FileNotFoundError(f"Task package does not exist: {package}")
    metadata_path = package / "task.json"
    try:
        if not stat.S_ISREG(metadata_path.stat().st_mode):
            raise ValueError(_format_task_diagnostic(package, "Expected regular task metadata"))
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError(_format_task_diagnostic(package, "Missing task.json")) from error
    except OSError as error:
        reason = error.strerror or str(error)
        raise ValueError(_format_task_diagnostic(package, f"Unable to read task.json: {reason}")) from error
    except json.JSONDecodeError as error:
        raise ValueError(_format_task_diagnostic(package, f"task.json is not valid JSON: {error.msg}")) from error
    if not isinstance(metadata, dict) or not isinstance(metadata.get("id"), str) or not isinstance(metadata.get("title"), str):
        raise ValueError(_format_task_diagnostic(package, "Invalid task metadata"))
    # Restore must never manufacture a blank lifecycle for an existing package:
    # absence is a recovery problem, not a new-task signal.
    if not database_path(root).is_file():
        raise FileNotFoundError("Task memory is missing; restore requires the original project-local memory.db")
    require_current_schema(root)
    snapshot = resume_snapshot(root, metadata["id"])
    saved = (snapshot.get("memory") or {}).get("socrates_chat")
    request = _socrates_chat_request(metadata["id"], metadata["title"], client_selection, saved)
    snapshot["socrates_chat_request"] = request
    context = new_product_context(root, metadata["id"])
    if context:
        snapshot["mode"] = context["mode"]
        snapshot["socrates_chat_request"].update(context)
        if request.get("selected_client", "codex") != "codex":
            request["action"] = "capability-blocked-new-product-requires-codex"
    return snapshot


def recover_task_metadata(
    project_root: Path,
    task_id: str,
    *,
    owner_values: dict[str, object] | None = None,
    apply: bool = False,
    reviewed_preview_sha256: str | None = None,
) -> dict[str, object]:
    """Preview or explicitly apply recovery of one absent manifest without changing task memory."""
    root = project_root.resolve()
    memory_evidence = _task_metadata_memory_evidence(root, task_id)
    if not apply:
        if reviewed_preview_sha256 is not None:
            raise ValueError("--reviewed-preview-sha256 requires --apply")
        return preview_missing_task_metadata(root, task_id, memory_evidence=memory_evidence, owner_values=owner_values)
    if reviewed_preview_sha256 is None:
        raise ValueError("--apply requires the reviewed preview SHA-256")
    # Re-read task-specific memory before the final apply check. This remains
    # read-only and ensures the reviewed digest is compared to current evidence.
    memory_evidence = _task_metadata_memory_evidence(root, task_id)
    return apply_missing_task_metadata(
        root, task_id, reviewed_preview_sha256,
        memory_evidence=memory_evidence, owner_values=owner_values,
    )


def _task_metadata_memory_evidence(project_root: Path, task_id: str) -> dict[str, object]:
    path = database_path(project_root)
    if not path.is_file():
        return {"status": "missing"}
    try:
        require_current_schema(project_root)
        snapshot = restore_memory(project_root, task_id)
    except KeyError:
        return {"status": "task-session-not-found"}
    except (OSError, ValueError, sqlite3.Error):
        return {"status": "unavailable"}
    session = snapshot.get("session")
    steps = snapshot.get("steps")
    safe: dict[str, object] = {"status": "available"}
    if isinstance(session, dict) and isinstance(session.get("title"), str):
        safe["title"] = session["title"]
    if isinstance(steps, list):
        safe["step_ids"] = [item["step_id"] for item in steps if isinstance(item, dict) and isinstance(item.get("step_id"), str)]
    return safe


def observe_tasks(project_root: Path, task_ids: list[str]) -> dict[str, Any]:
    """Read independent task snapshots; never claim that a client is being watched."""
    if not task_ids:
        raise ValueError("At least one task id is required")
    results: list[dict[str, Any]] = []
    for task_id in task_ids:
        try:
            require_task_id(task_id)
            active = package_path(project_root, task_id)
            archived = archived_package_path(project_root, task_id)
            is_archived = archived.exists()
            if active.exists() and is_archived:
                raise ValueError("Task exists in both active and archived packages")
            metadata_path = (archived if is_archived else active) / "task.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if is_archived:
                if not isinstance(metadata, dict) or metadata.get("status") != "archived":
                    raise ValueError("Archived task metadata is invalid")
            elif not isinstance(metadata, dict) or not all(
                isinstance(metadata.get(field), str) for field in ("id", "title", "status", "work_class")
            ):
                raise ValueError(f"Task metadata is invalid: {metadata_path}")
            if metadata["id"] != task_id:
                raise ValueError("Task metadata id does not match the requested task")
            if not database_path(project_root).is_file():
                if is_archived:
                    raise FileNotFoundError("Task memory is missing")
                raise FileNotFoundError("Task memory is missing; restore requires the original project-local memory.db")
            try:
                lifecycle, chat, observation = observe_task_memory(project_root, task_id)
            except KeyError:
                if is_archived:
                    raise
                raise ValueError("Task lifecycle is missing from project memory") from None
            if is_archived and (
                lifecycle is None or lifecycle["status"] != "completed" or lifecycle["next_action"] != "archived"
            ):
                raise ValueError("Archived package and task lifecycle disagree")
            if lifecycle is None:
                raise ValueError("Task lifecycle is missing from project memory")
            chat = chat or {}
            thread_id = chat.get("thread_id") if chat.get("status") == "claimed" else None
            if not isinstance(thread_id, str) or not thread_id.strip():
                thread_id = None
            results.append({"task_id": task_id, "status": "ok", "thread_id": thread_id,
                            "client": chat.get("client") if thread_id else None,
                            "binding_status": "claimed" if thread_id else "unavailable",
                            "lifecycle": lifecycle, "delivery_observation": observation.pop("delivery"),
                            "continuation_observation": observation})
        except RecursionError:
            results.append({"task_id": task_id, "status": "error", "error": "Task JSON nesting is too deep"})
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            results.append({"task_id": task_id, "status": "error", "error": str(error)})
    bindings: dict[str, set[str]] = {}
    for item in results:
        if item.get("thread_id"):
            bindings.setdefault(item["thread_id"], set()).add(item["task_id"])
    for item in results:
        if item.get("thread_id") and len(bindings[item["thread_id"]]) > 1:
            item["binding_status"] = "conflict"
            item["delivery_observation"].update(
                status="stale", reason="conflicting-chat-binding", next_action="verify-current-claim",
            )
            observation = item["continuation_observation"]
            if observation["comparison_key"] is not None:
                observation.update(comparison_key=None, status="inconsistent", reason="conflicting-chat-binding")
    return {"observer": "inactive", "client_status": "unknown", "tasks": results}


def follow_observations(project_root: Path, task_ids: list[str], *, polls: int = 12,
                        interval: float = 0.5, seconds: float = 30) -> Iterator[dict]:
    """Bounded Root-side snapshots, never a chat observer, sender or receipt."""
    if type(polls) is not int or not 1 <= polls <= 60 or not 0 <= interval <= 5 or not 0 < seconds <= 120:
        raise ValueError("Invalid Root observation budget")
    deadline = time.monotonic() + seconds
    seen: dict[str, tuple] = {}
    for index in range(polls):
        if time.monotonic() >= deadline:
            break
        snapshot = observe_tasks(project_root, task_ids)
        changed = []
        for item in snapshot["tasks"]:
            delivery = item.get("delivery_observation", {})
            report = delivery.get("report") or {}
            key = (report.get("report_id"), delivery.get("status"), delivery.get("reason"),
                   delivery.get("next_action"), item.get("error"), delivery.get("driver", {}).get("stop"))
            if seen.get(item["task_id"]) != key:
                changed.append(item)
                seen[item["task_id"]] = key
        if changed:
            yield {**snapshot, "tasks": changed, "event": "snapshot"}
        if all(item["status"] == "error" for item in snapshot["tasks"]):
            yield {"event": "observation-unavailable", "root_receipt": "unconfirmed"}
            return
        if all(item.get("delivery_observation", {}).get("next_action") == "root-read-and-report"
               for item in snapshot["tasks"]):
            yield {"event": "final-worker-report-observed", "root_receipt": "unconfirmed"}
            return
        if index + 1 < polls:
            time.sleep(min(interval * 2 ** min(index, 4), 5, max(0, deadline - time.monotonic())))
    yield {"event": "observation-budget-exhausted", "root_receipt": "unconfirmed"}


def archive_completed_task(
    project_root: Path, task_id: str, reason: str, *, thread_id: str | None = None,
) -> dict[str, str]:
    """Move a completed package to the recoverable archive and record that transition."""
    root = project_root.resolve()

    def move_package() -> Path:
        active_package = package_path(root, task_id)
        archived_package = archived_package_path(root, task_id)
        if active_package.is_dir():
            return archive_task_package(root, task_id, reason)
        if archived_package.is_dir():
            return archived_package
        raise FileNotFoundError(f"Task package does not exist: {active_package}")

    return archive_completed_lifecycle(root, task_id, reason, thread_id=thread_id, move_package=move_package)


def root_client_selection(clients: list[str], request_client: str | None, override: str | None) -> dict[str, str]:
    """Check binding membership, not host identity; Root attests the actual request client."""
    result = {}
    for client in (request_client, override):
        if client is not None and client not in clients:
            raise ValueError(f"Client is not bound to this project: {client}")
    if request_client is not None:
        result["request_client"] = request_client
    selected = override if override is not None else request_client
    if selected is not None:
        result["selected_client"] = selected
    return result


def _socrates_chat_request(task_id: str, title: str, selection: dict[str, str] | None = None,
                           saved: dict | None = None) -> dict[str, Any]:
    """Describe the client route without claiming that chat capabilities exist."""
    request = {
        "owner": "root",
        "task_id": task_id,
        "title": title,
        "action": "create-separate-socrates-chat",
        "chat_title": f"Socrates — {title}",
        "root_limit": "Root observes the separate Socrates chat and communicates with the owner; it must not claim, plan, delegate to specialists, implement, or mutate this task.",
        "socrates_activation": f"socrates claim <project-root> --session {task_id} --thread-id <created-chat-thread-id> --json",
    }
    if selection:
        request.update(selection)
        request["socrates_activation"] += f" --client {selection['selected_client']}"
    if saved and saved.get("thread_id"):
        request.pop("socrates_activation", None)
        request["saved_owner"] = {"client": saved.get("client"), "thread_id": saved["thread_id"]}
        selected_client = request.get("selected_client")
        if selected_client is None:
            request["action"] = "verify-request-client-before-reopen"
        elif selected_client == saved.get("client"):
            request["action"] = "reopen-exact-socrates-chat"
        else:
            request["action"] = ("offer-explicit-transfer" if selected_client in {"codex", "copilot"}
                                 and saved.get("client") in {"codex", "copilot"}
                                 else "capability-blocked-transfer-unsupported")
    return request


def restore_picker(project_root: Path, selection: str | None = None) -> dict[str, Any]:
    """Resolve a human-friendly task selection before any restore mutation occurs."""
    tasks, diagnostics = _active_tasks(project_root.resolve())
    choices = [{"number": index, **task} for index, task in enumerate(tasks, start=1)]
    if selection is None:
        route = "select-task" if choices else "incomplete-tasks" if diagnostics else "start"
        result = {
            "route": route,
            "tasks": choices,
            "selection_help": "Choose a number, exact title, or task id; restore has not run yet.",
        }
        if diagnostics:
            result["diagnostics"] = diagnostics
        return result
    selected = next((task for task in tasks if task["id"] == selection), None)
    if selected is None and selection.isdecimal():
        position = int(selection)
        if 1 <= position <= len(tasks):
            selected = tasks[position - 1]
    if selected is None:
        selected = next((task for task in tasks if task["title"].casefold() == selection.casefold()), None)
    if selected is None:
        damaged = next((item for item in diagnostics if item["task_id"] == selection), None)
        if damaged is not None:
            raise ValueError(_format_task_diagnostic(Path(damaged["package"]), damaged["reason"]))
        raise ValueError("Task selection does not match an active task; run restore without a selection to view the list")
    result = {"route": "restore", "task_id": selected["id"], "selected": selected}
    if diagnostics:
        result["diagnostics"] = diagnostics
    return result


def _ensure_memory(project_root: Path) -> None:
    """Initialize only absent task memory; existing schemas require explicit migration."""
    if database_path(project_root).is_file():
        require_current_schema(project_root)
    else:
        initialize(project_root)


def _active_tasks(project_root: Path) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    root = task_root(project_root)
    active_root = root / "active"
    try:
        active_root.lstat()
    except FileNotFoundError:
        return [], []
    tasks: list[dict[str, str]] = []
    diagnostics: list[dict[str, str]] = []
    for package in sorted(active_root.iterdir()):
        try:
            package_stat = package.stat()
        except OSError as error:
            diagnostics.append(_task_diagnostic(package, f"Unable to inspect active task package: {error.strerror or error}"))
            continue
        if not stat.S_ISDIR(package_stat.st_mode):
            continue
        metadata_path = package / "task.json"
        try:
            if not stat.S_ISREG(metadata_path.stat().st_mode):
                raise ValueError("Expected regular task metadata")
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not (isinstance(metadata, dict) and metadata.get("status") == "active"
                    and metadata.get("id") == package.name
                    and all(isinstance(metadata.get(key), str) and metadata[key].strip()
                            for key in ("id", "title", "work_class"))):
                raise ValueError("Invalid active task metadata")
        except FileNotFoundError:
            diagnostics.append(_task_diagnostic(package, "Missing task.json"))
            continue
        except json.JSONDecodeError as error:
            diagnostics.append(_task_diagnostic(package, f"task.json is not valid JSON: {error.msg}"))
            continue
        except (OSError, ValueError) as error:
            diagnostics.append(_task_diagnostic(package, str(error)))
            continue
        tasks.append({key: metadata[key] for key in ("id", "title", "work_class")})
    return tasks, diagnostics


def _task_diagnostic(package: Path, reason: str) -> dict[str, str]:
    metadata_path = package / "task.json"
    guidance = (
        "Use `spec recover-metadata` to inspect provenance, unknowns, and conflicts. "
        "Apply only a reviewed ready preview. Recovery writes task.json only and does not create a claim."
        if reason == "Missing task.json"
        else "Preserve the package for owner-directed review. Fabric will not repair metadata or create a claim."
    )
    return {
        "task_id": package.name,
        "package": str(package),
        "path": str(metadata_path),
        "reason": reason,
        "guidance": guidance,
    }


def _format_task_diagnostic(package: Path, reason: str) -> str:
    diagnostic = _task_diagnostic(package, reason)
    return f"Active task package is incomplete: {diagnostic['path']} ({reason}). {diagnostic['guidance']}"
