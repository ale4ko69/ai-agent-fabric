"""The single write boundary for one task-local Socrates lifecycle.

Specialists return artifacts to Socrates; they never select Guard policy, mutate a
checklist, or write durable Fabric state themselves.  Client adapters invoke these
operations only while executing the task's Socrates instruction.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import shutil
import time
from typing import Any, Protocol
import uuid

from .guards import guard_definition
from .memory import _persist_guard_failure, advance_task_step, record_guard_retry_success, resolve_guard_failure, restore, socrates_write_scope
from .memory import (
    DELIVERY_PHASES, _reject_secret_fields, _safe_identifier, check_delivery_enrollment,
    delivery_authority_event, delivery_binding_digest, delivery_claim, delivery_evidence,
    delivery_guard_active, delivery_intent, delivery_reports, delivery_revision, delivery_write,
    mark_request_dispatched, observe_task_memory, read_delivery_intent,
)
from .task_specs import _valid_chat_reference, implementation_readiness, package_path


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


def _require(condition: Any, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _hex(value: Any, size: int) -> bool:
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


def _read_object(path: Path) -> dict:
    def unique(pairs: list) -> dict:
        value = dict(pairs)
        _require(len(value) == len(pairs), "Duplicate delivery evidence field")
        return value
    value = json.loads(path.read_bytes(), object_pairs_hook=unique)
    _require(isinstance(value, dict), "Delivery evidence must be an object")
    return value


_REMOTE = frozenset({"publish", "pr", "merge"})
_LOCAL = frozenset({"freeze", "sync", "cleanup"})
_READ_MAIN = "read-remote-main"
_OWNER_ACTIONS = _REMOTE | {"freeze", "sync", "cleanup", _READ_MAIN}


class DeliveryUnsupported(ValueError):
    """An approved action has no supported production capability."""


@dataclass(frozen=True)
class ProviderReservation:
    """Invocation receipt slot; its ID alone never attributes a remote outcome."""
    correlation: str
    repository: str
    actor: str
    preexisting_pr: int | None = None


@dataclass(frozen=True)
class ProviderOutcome:
    correlation: str
    facts: dict


class DeliveryProvider(Protocol):
    def current_comparison(self, expected: dict, *, timeout: float) -> str:
        """Read scoped main and make its exact commit available for local review."""

    def prepare(self, phase: str, expected: dict, *, timeout: float) -> ProviderReservation | None:
        """Check real identifiers and gates read-only."""

    def permits_send(self, phase: str, reservation: ProviderReservation, expected: dict, *, timeout: float) -> bool:
        """Reverify the exact action and gates immediately before send."""

    def outcome(self, phase: str, correlation: str, *, timeout: float) -> ProviderOutcome | None:
        """Read the authoritative outcome of this exact native request, not matching resource state."""

    def send(self, phase: str, reservation: ProviderReservation, expected: dict, *, timeout: float) -> dict | None:
        """Perform the normal request once and return only its exact result."""


def _provider(root: Path) -> DeliveryProvider | None:
    from .delivery_github import GitHubDelivery

    return GitHubDelivery(root)


def _digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _target(target: Any) -> bool:
    return (isinstance(target, dict) and target.keys() == {"repository", "remote", "branch", "delivery_actor"}
            and all(_safe_identifier(v) for v in target.values())
            and bool(re.fullmatch(r"[\w.-]+/[\w.-]+", target["repository"])) and target["branch"] != "main")


def _human_revision(root: Path, task: str) -> dict:
    readiness = implementation_readiness(root, task)
    _require(readiness["ready"] and readiness.get("decision_source") == "human",
             "Delivery requires exact current pinned human readiness")
    return delivery_revision(root, task)


def delivery_control(project_root: Path, task: str, client: str, thread: str,
                         operation: str, data: dict, fabric_home: Path | None = None) -> dict:
        """Enroll or attest an exact delivery decision using the claimed-chat trust model."""
        from .distribution import require_bound_project

        root = project_root.resolve()
        _require(isinstance(data, dict), "Delivery control requires an object")
        _reject_secret_fields(data)
        with delivery_write(root, task, client, thread) as (connection, _):
            binding = require_bound_project(root, fabric_home)
            _require(client in binding["clients"], "Socrates client is not bound to this project")
            bound = delivery_binding_digest(root)
            if operation == "authority-revoke":
                current = delivery_authority_event(connection, task)
                _require(data.keys() == {"scope_sha256", "authority_sequence", "owner_chat_reference"}
                         and _valid_chat_reference(data["owner_chat_reference"]) and current is not None
                         and current["scope_sha256"] == data["scope_sha256"], "Revocation must identify the current owner decision")
                if current["status"] == "revoked":
                    _require(data == {key: current[key] for key in data}, "Conflicting revocation replay")
                    return current
                _require(type(data["authority_sequence"]) is int and data["authority_sequence"] == current["sequence"]
                         and data["owner_chat_reference"] != current["owner_chat_reference"],
                         "Revocation must name the exact current authority and a distinct owner message")
                event = {**data, "status": "revoked"}
            else:
                revision = _human_revision(root, task)
                if operation == "enroll":
                    _require(data == {"revision": revision}, "Enrollment requires the exact current human-approved revision")
                    existing = connection.execute("SELECT 1 FROM delivery_enrollments WHERE session_id=?", (task,)).fetchone()
                    if not existing:
                        _require(not connection.execute(
                            "SELECT 1 FROM delegation_requests WHERE session_id=? AND agent IN ('dev','review') AND status='dispatched'",
                            (task,),
                        ).fetchone(), "Enroll before any dev/review dispatch; reconcile earlier work separately")
                        connection.execute("INSERT INTO delivery_enrollments VALUES (?,?,?)",
                                           (task, json.dumps(revision, sort_keys=True), bound))
                    check_delivery_enrollment(connection, task, revision, bound)
                    return {"enrolled": True, "revision": revision}
                check_delivery_enrollment(connection, task, revision, bound)
                target, actions = data.get("target"), data.get("actions")
                _require(_target(target) and isinstance(actions, list) and actions
                         and all(isinstance(a, str) and a in _OWNER_ACTIONS for a in actions)
                         and len(set(actions)) == len(actions), "Specify the exact delivery target and authorized actions")
                scope = {"task_id": task, "revision": revision, "binding_sha256": bound, "project_sha256": _digest({"root": root.as_uri()}),
                         "target": target, "actions": sorted(actions)}
                digest = _digest(scope)
                if operation == "authority-preview":
                    _require(data.keys() == {"target", "actions"}, "Invalid delivery authority preview")
                    return {"scope": scope, "scope_sha256": digest}
                _require(operation == "authority-attest" and data.keys() == {"target", "actions", "scope_sha256", "owner_chat_reference"}
                         and data["scope_sha256"] == digest and _valid_chat_reference(data["owner_chat_reference"]),
                         "Attest the actual owner message for the exact current delivery preview")
                for row in connection.execute("SELECT payload_json FROM delivery_authority_events WHERE session_id=?", (task,)):
                    prior = json.loads(row["payload_json"])
                    if prior["owner_chat_reference"] == data["owner_chat_reference"]:
                        current = delivery_authority_event(connection, task)
                        _require(current is not None and current["status"] == "active" and current["scope_sha256"] == digest
                                 and current["owner_chat_reference"] == data["owner_chat_reference"],
                                 "A historical owner message cannot re-grant or change delivery authority")
                        return current
                event = {"scope": scope, "scope_sha256": digest, "owner_chat_reference": data["owner_chat_reference"],
                         "status": "active", "expires_at": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()}
            connection.execute("INSERT INTO delivery_authority_events(session_id, payload_json) VALUES (?,?)",
                               (task, json.dumps(event, sort_keys=True)))
            return delivery_authority_event(connection, task)


def _current_authority(connection, root: Path, task: str, revision: dict, binding: str, phase: str, target: dict) -> dict:
    event = delivery_authority_event(connection, task)
    _require(event is not None and event["status"] == "active", "Separate owner delivery authority is missing or revoked")
    scope = event["scope"]
    _require(scope["task_id"] == task and scope["revision"] == revision and scope["binding_sha256"] == binding and scope["target"] == target
             and scope["project_sha256"] == _digest({"root": root.as_uri()})
             and phase in scope["actions"] and datetime.fromisoformat(event["expires_at"]) > datetime.now(timezone.utc),
             "Owner delivery authority is stale, expired, or outside exact scope")
    return event


_CANDIDATE_DIFF_ARGS = ("--no-ext-diff", "--no-textconv", "--binary", "--no-renames", "--full-index",
                        "--no-color", "--no-relative", "--ignore-submodules=none", "--submodule=short")
_REVIEW_FIELDS = ("base", "comparison", "merge_base", "head", "diff_sha256")


class _ReviewDrift(ValueError):
    """An exact review no longer describes the current candidate."""


def _actual_candidate(root: Path, task: str, branch: str, base: str, head: str | None = None,
                      *, comparison: str | None = None, merge_base: str | None = None) -> str:
    from .environment import detect_environment
    from .project_git import _git

    _require(_hex(base, 40) and (head is None or _hex(head, 40)), "Invalid candidate Git object")
    environment = detect_environment()
    args = _CANDIDATE_DIFF_ARGS
    def git(*args: str) -> bytes:
        return _git(root, environment, "--no-replace-objects", *args, timeout=5)

    _require(git("rev-parse", "--is-shallow-repository").strip() == b"false"
             and not os.path.lexists(git("rev-parse", "--path-format=absolute", "--git-path", "info/grafts").rstrip(b"\r\n").decode()),
             "Whole-branch review needs complete, ungrafted Git history")
    tip = git("rev-parse", "--verify", "HEAD").strip().decode()
    _require(_hex(tip, 40), "Invalid task branch tip")
    _require(git("symbolic-ref", "--quiet", "HEAD").strip().decode() == f"refs/heads/{branch}",
             "Checkout is not the exact task branch")
    if head is not None and tip != head:
        raise _ReviewDrift("Actual Git HEAD does not match the expected candidate")
    git("merge-base", "--is-ancestor", base, tip)
    if head is not None:
        _require(_hex(comparison, 40) and _hex(merge_base, 40), "Invalid comparison or merge base")
        # The review's comparison is checked against authenticated GitHub main,
        # not the local main ref. Git must still prove the exact comparison's merge base.
        if git("merge-base", "--all", comparison, head).split() != [merge_base.encode()]:
            raise _ReviewDrift("Comparison's unique merge base changed")
        objects = (merge_base, head)
    else:
        bases = git("merge-base", "--all", "refs/heads/main", tip).split()
        _require(len(bases) == 1 and _hex(bases[0].decode(), 40), "No unique implementation comparison merge base")
        objects = (bases[0].decode(),)
    evidence_prefix = ((package_path(root, task) / "evidence").relative_to(root).as_posix() + "/").encode()
    others = git("ls-files", "--others", "--exclude-standard", "-z")
    _require(all(path.startswith(evidence_prefix) for path in others.split(b"\0") if path),
             "Untracked paths outside task evidence are not part of the candidate")
    if head is not None:
        _require(not git("diff", *args, "--cached", head, "--") and not git("diff", *args, "--"),
                 "Index or working changes differ from the frozen candidate")
    patch = git("diff", *args, *objects, "--")
    _require(patch, "The actual candidate diff is empty")
    return hashlib.sha256(patch).hexdigest()


def _verify_candidate(root: Path, task: str, facts: dict) -> None:
    if _actual_candidate(root, task, facts["target"]["branch"], facts["base"], facts.get("head"),
                         comparison=facts.get("comparison"), merge_base=facts.get("merge_base")) != facts["diff_sha256"]:
        raise _ReviewDrift("Actual whole-branch candidate changed")


def _require_main_read(connection, root: Path, task: str, intent: dict, *, reserved: bool) -> int:
    try:
        authority = _current_authority(connection, root, task, intent["revision"], intent["binding_sha256"], _READ_MAIN,
                                       intent["facts"]["target"])
    except ValueError as error:
        raise ValueError(f"Authenticated main read requires {_READ_MAIN}: {error}") from None
    if reserved:
        _require(intent.get("authority_sequence") == authority["sequence"],
                 "Owner remote-main read authority changed after reservation")
    return authority["sequence"]


def _read_review_main(connection, root: Path, task: str, intent: dict, *, reserved: bool = False) -> tuple[str, int]:
    sequence = _require_main_read(connection, root, task, intent, reserved=reserved)
    provider = _provider(root)
    if provider is None or not hasattr(provider, "current_comparison"):
        raise DeliveryUnsupported("Whole-branch review cannot independently verify current remote main")
    return provider.current_comparison(intent["facts"], timeout=_drive_remaining(connection, task)), sequence


def _verify_review_main(connection, root: Path, task: str, intent: dict, *, reserved: bool) -> int:
    comparison, sequence = _read_review_main(connection, root, task, intent, reserved=reserved)
    if comparison != intent["facts"]["comparison"]:
        raise _ReviewDrift("Whole-branch review comparison does not match current remote main")
    return sequence


def _review_step_open(step: str, facts: dict) -> bool:
    return step == "review" or facts.get("fresh_review") is True and step in {"validation", "close-out", "rollout"}


def _rereview_basis(connection, root: Path, task: str, reports: list[dict], review: dict | None,
                    revision: dict, binding: str, release: str) -> None:
    """Verify historical evidence without assigning it to the new claim."""
    completed = {r["attempt"] for r in reports if r["status"] == "completed"}
    verdict = next((r for r in reversed(reports) if r["phase"] == "review"), None)
    _require(review is not None and verdict is not None and verdict["status"] == "completed"
             and verdict["attempt"] == review["attempt"], "Current completed review proof is unavailable")
    for item in (reports[-1], verdict, review):
        _require(item["revision"] == revision and item["binding_sha256"] == binding and item["release"] == release,
                 "Fresh review cannot reuse a different revision or binding")
    for item in {r["phase"]: r for r in reports}.values():
        delivery_evidence(root, task, item["evidence"])
        if "machine_evidence" in item:
            _require(item["machine_evidence"] == {"attempt": item["attempt"], "facts_sha256": _digest(item["facts"])},
                     "Machine evidence changed")
    for row in connection.execute("SELECT action_key, intent_json FROM delivery_attempts WHERE session_id=?", (task,)):
        _require(row["action_key"] in completed, "Fresh review cannot supersede an unresolved action")
        delivery_evidence(root, task, json.loads(row["intent_json"])["evidence"])


def _reviewed_candidate(connection, task: str, previous: dict) -> dict:
    review = delivery_intent(connection, task, "review")
    _require(review is not None and previous["review"]["attempt"] == review["attempt"],
             "Current independent whole-branch review is missing")
    return review["facts"]


def require_specialist_reservation(connection, root: Path, task: str, agent: str, request: str,
                                   thread: str | None, attempt: str | None) -> None:
    phase = "implementation" if agent == "dev" else "review"
    intent = delivery_intent(connection, task, phase)
    claim = delivery_claim(connection, task)
    revision, binding = _human_revision(root, task), delivery_binding_digest(root)
    check_delivery_enrollment(connection, task, revision, binding)
    reports = delivery_reports(connection, task)
    _require(claim is not None and claim["thread_id"] == thread and intent is not None and intent["claim"] == claim
             and intent["attempt"] == attempt and intent["revision"] == revision and intent["binding_sha256"] == binding
             and intent["facts"]["request_id"] == request
             and reports and reports[-1]["report_id"] == intent["report_id"] and not delivery_guard_active(connection, task),
             "Current dev/review handoff requires its unconsumed reservation and matching claim")
    gate = connection.execute("SELECT status, next_action FROM task_lifecycles WHERE session_id=?", (task,)).fetchone()
    _require(gate is not None and gate["status"] == "active"
             and (gate["next_action"] == phase or phase == "review" and _review_step_open(gate["next_action"], intent["facts"])),
             "Specialist lifecycle gate changed before dispatch")
    delivery_evidence(root, task, intent["evidence"])
    if phase == "review":
        facts = intent["facts"]
        frozen = next((r for r in reversed(reports) if r["phase"] == "freeze" and r["status"] == "completed"), None)
        original = delivery_intent(connection, task, "freeze")
        _require(frozen is not None and original is not None, "Verified frozen evidence is unavailable before review dispatch")
        delivery_evidence(root, task, frozen["evidence"])
        delivery_evidence(root, task, original["evidence"])
        _verify_candidate(root.resolve(), task, facts)
        _verify_review_main(connection, root.resolve(), task, intent, reserved=True)
    _drive_remaining(connection, task)


def _specialist_request(connection, root: Path, task: str, phase: str, request_id: Any,
                        previous: dict[str, dict]) -> None:
    _require(_safe_identifier(request_id), "A valid specialist request ID is required")
    role = "dev" if phase == "implementation" else "review"
    request = connection.execute(
        "SELECT payload_json FROM delegation_requests WHERE idempotency_key=? AND session_id=? AND agent=? AND status='pending'",
        (request_id, task, role),
    ).fetchone()
    _require(request is not None, "Reserve a fresh scoped request before specialist dispatch")
    payload = json.loads(request["payload_json"])
    plan = (package_path(root, task) / "plan.md").relative_to(root).as_posix()
    _require(payload["task_id"] == task and payload["scope_artifact"] == plan, "Specialist request scope mismatch")
    if phase == "review":
        original = delivery_intent(connection, task, "freeze")
        _require(original is not None and any(ref["path"] in payload["input_artifacts"]
                 for ref in previous["freeze"]["evidence"] + original["evidence"]),
                 "Review request must include the frozen implementation evidence")


def _specialist_outcome(connection, task: str, phase: str, request_id: str,
                        facts: dict, refs: list[dict], paths: list[Path], candidate: dict) -> None:
    _require(_safe_identifier(facts.get("result_id")), "A valid specialist result ID is required")
    row = connection.execute(
        "SELECT result.payload_json FROM result_outbox AS result JOIN delegation_requests AS request "
        "ON request.idempotency_key=result.request_id WHERE result.session_id=? AND result.idempotency_key=? "
        "AND request.idempotency_key=? AND request.status='dispatched' AND result.status='acknowledged' AND result.agent=?",
        (task, facts.get("result_id"), request_id, "dev" if phase == "implementation" else "review"),
    ).fetchone()
    _require(row is not None, "Completion requires the acknowledged result of the reserved request")
    artifacts = json.loads(row["payload_json"])["artifacts"]
    proof = {"base": candidate["base"], "diff_sha256": candidate["diff_sha256"]}
    if phase == "review":
        proof = {"verdict": "pass", **{key: candidate[key] for key in _REVIEW_FIELDS}}
    else:
        proof.update(status="implemented")
    _require(any(ref in artifacts and path.suffix == ".json" and _read_object(path) == proof
                 for ref, path in zip(refs, paths)), f"{phase} requires a nonempty specialist artifact binding the actual candidate")


def _provider_reservation(root: Path, phase: str, expected: dict, *, timeout: float) -> dict:
    provider = _provider(root)
    reservation = provider.prepare(phase, expected, timeout=timeout) if provider else None
    target = expected["target"]
    if not (isinstance(reservation, ProviderReservation) and _safe_identifier(reservation.correlation)
            and reservation.repository == target["repository"] and reservation.actor == target["delivery_actor"]):
        raise DeliveryUnsupported(f"{phase.capitalize()} unsupported: no trusted provider for the scoped request")
    return dict(vars(reservation))


def _begin_checks(connection, root: Path, task: str, phase: str, data: dict, previous: dict[str, dict]) -> None:
    """Check Socrates observations, with read-only Git/provider corroboration."""
    facts = data["facts"]
    if phase == "implementation":
        from .delivery_github import DeliveryGit

        target = facts.get("target")
        _require(_target(target) and facts.get("from_synced_main") is True and facts.get("clean") is True and _hex(facts.get("base"), 40),
                 "Implementation requires one scoped branch from synchronized main")
        DeliveryGit(root).initial(facts, task)
        _specialist_request(connection, root, task, phase, facts.get("request_id"), previous)
        return
    if phase == "freeze":
        implementation = previous["implementation"]["facts"]
        _require(all(facts.get(k) == implementation[k] for k in ("target", "base", "diff_sha256")),
                 "Changes to be frozen differ from verified implementation")
        _verify_candidate(root, task, facts)
        return
    candidate = _reviewed_candidate(connection, task, previous) if phase != "review" else previous["freeze"]["facts"]
    fields = ("base",) if phase == "review" and facts.get("fresh_review") is True else _REVIEW_FIELDS
    _require(all(facts.get(k) == candidate[k] for k in fields),
             "Candidate or reviewed diff changed")
    target = candidate["target"]
    _require(facts.get("target") == target, "Delivery repository, branch, remote or actor changed")
    if phase in _REMOTE:
        _verify_candidate(root, task, facts)
    if phase == "review":
        _specialist_request(connection, root, task, phase, facts.get("request_id"), previous)
        if facts.get("fresh_review") is True:
            request = connection.execute("SELECT payload_json FROM delegation_requests WHERE idempotency_key=?",
                                         (facts["request_id"],)).fetchone()
            inputs = json.loads(request[0])["input_artifacts"]
            _require(any(ref["path"] in inputs and ref["path"].endswith("-observation.json")
                         for ref in data["evidence"]), "Fresh review request must include the current whole-diff observation")
        return
    if phase == "pr":
        _require(facts.get("upstream") == f'{target["remote"]}/{target["branch"]}'
                 and facts.get("upstream_head") == candidate["head"] == previous["publish"]["facts"]["head"],
                 "Published branch/upstream no longer matches the independently reviewed tip; do not replay publication")
    if phase == "publish":
        _require(facts.get("safe_upstream") is True, "Use only a safe same-name branch and upstream without force")
    if phase == "merge":
        pr = previous["pr"]["facts"]
        _require(facts.get("pr") == pr and facts.get("merge_mode") == "direct"
                 and facts.get("queued") is False and facts.get("auto_merge") is False
                 and facts.get("gates_pass") is True and facts.get("match_head") == candidate["head"]
                 == previous["publish"]["facts"]["head"] == pr["head"],
                 "Merge requires the exact PR/base/head and passing normal direct-merge gates")
    if phase in {"sync", "cleanup", "root-report"}:
        merged = previous["merge"]["facts"]
        _require(facts.get("integration_commit") == merged["integration_commit"], "Integration commit changed")
        if phase == "root-report":
            _require(facts.get("pr") == previous["pr"]["facts"] and facts.get("local_main") == previous["cleanup"]["facts"]["local_main"]
                     and facts.get("clean") is True and facts.get("branch_absent") is True,
                     "Final worker report must bind the PR, integration, clean main and cleanup")
        else:
            if phase == "sync":
                _require(facts.get("clean") is True and facts.get("checkout") in ("main", target["branch"])
                         and facts.get("checkout_safe") is True, "Local checkout is dirty or unsafe")
                _require(facts.get("fast_forward_possible") is True and _hex(facts.get("local_main"), 40)
                         and _hex(facts.get("remote_main"), 40), "Local main diverged or fetched remote main is unknown")
            else:
                _require(facts.get("clean") is True and facts.get("checkout") == "main",
                         "Local main checkout is dirty or unsafe")
                _require(facts.get("integration_in_main") is True and facts.get("safe_branch_delete") is True
                         and facts.get("branch_head") == candidate["head"]
                         and facts.get("local_main") == previous["sync"]["facts"]["local_main"],
                         "Safe cleanup of the reviewed branch cannot be proved")


def _completion_checks(connection, root: Path, task: str, phase: str, data: dict, intent: dict,
                       previous: dict[str, dict], paths: list[Path], *, rechecking_review: bool = False) -> None:
    facts = data["facts"]
    start = intent["facts"]
    _require((paths or "machine_evidence" in data) and facts.get("observed_attempt") == intent["attempt"],
             "Completion needs evidence attributable to the reserved action")
    if phase == "implementation":
        _require(facts.get("base") == start["base"] and facts.get("target") == start["target"]
                 and _hex(facts.get("diff_sha256"), 64) and facts.get("scope_verified") is True,
                 "Implementation did not produce scoped changes on the expected base")
    if phase in {"implementation", "review"}:
        candidate = start if phase == "review" else facts
        _verify_candidate(root, task, candidate)
        _specialist_outcome(connection, task, phase, start["request_id"], facts, data["evidence"], paths, candidate)
        if phase == "review":
            _verify_review_main(connection, root, task, intent, reserved=not rechecking_review)
        return
    if phase in _LOCAL:
        verified = _local_outcome(connection, root, task, phase, intent)
        _require(verified is not None, "No exact local invocation receipt; inspect Git state without repeating the effect")
        _require(verified == {key: value for key, value in facts.items() if key != "observed_attempt"},
                 "Reported local result differs from the exact invocation and Git state")
    if phase == "freeze":
        _require(all(facts.get(k) == start[k] for k in ("target", "base", "diff_sha256"))
                 and _hex(facts.get("head"), 40),
                 "Frozen candidate does not match verified changes")
        _verify_candidate(root, task, facts)
        return
    if phase in _REMOTE:
        provider = _provider(root)
        correlation = intent["provider"]["correlation"]
        outcome = _remote_outcome(connection, root, task, phase, provider, intent, data["claim"], data["release"])
        _require(isinstance(outcome, ProviderOutcome) and outcome.correlation == correlation
                 and outcome.facts == {key: value for key, value in facts.items() if key != "observed_attempt"},
                 "Unresolved remote intent: no provider-authoritative correlation for this exact request")
    candidate = _reviewed_candidate(connection, task, previous)
    target, head = candidate["target"], candidate["head"]
    if phase == "publish":
        _require(facts.get("upstream") == f'{target["remote"]}/{target["branch"]}' and facts.get("head") == head
                 and facts.get("repository") == target["repository"], "Actual publication does not match the reviewed head")
    if phase == "pr":
        _require(type(facts.get("number")) is int and facts["number"] > 0 and facts.get("base") == "main"
                 and facts.get("branch") == target["branch"] and facts.get("repository") == target["repository"]
                 and facts.get("head_repository") == target["repository"] and facts.get("head") == head
                 and facts.get("state") == "open", "Actual PR does not match the reviewed branch and base")
    if phase == "merge":
        _require(facts.get("state") == "merged" and facts.get("queued") is False and facts.get("auto_merge") is False
                 and facts.get("number") == start["pr"]["number"] and facts.get("base") == "main"
                 and facts.get("head") == head and facts.get("repository") == target["repository"]
                 and facts.get("head_repository") == target["repository"] and facts.get("branch") == target["branch"]
                 and facts.get("merged_by") == target["delivery_actor"] and _hex(facts.get("integration_commit"), 40),
                 "Queue, tool response or unmatched merge is not an actual attributable merged PR")
    if phase in {"sync", "cleanup"}:
        _require(facts.get("clean") is True and facts.get("checkout") == "main" and _hex(facts.get("local_main"), 40)
                 and facts.get("integration_commit") == start["integration_commit"]
                 and facts.get("integration_in_main") is True
                 and facts.get("remote") == target["remote"], "Clean synchronized main with the integration commit was not verified")
    if phase == "sync":
        _require(facts.get("fast_forward_only") is True and facts.get("previous_main") == start["local_main"]
                 and facts.get("local_main") == start["remote_main"],
                 "A fast-forward-only update to the verified fetched remote main was not verified")
    if phase == "cleanup":
        _require(facts.get("branch_absent") is True and facts.get("local_main") == previous["sync"]["facts"]["local_main"],
                 "Safe cleanup and unchanged local main were not verified")
    if phase == "root-report":
        from .delivery_github import DeliveryGit

        DeliveryGit(root).local("cleanup", start)
        _require(all(facts.get(key) == value for key, value in start.items()) and facts.get("worker_visible") is True
                 and "root_receipt" not in facts, "Worker handoff is not proof of Root receipt")


def consume_delivery_action(project_root: Path, task: str, client: str, thread: str,
                            data: dict, fabric_home: Path | None = None) -> bool:
    """Recheck the current fencing conditions and consume one non-specialist action."""
    from .distribution import require_bound_project

    root = project_root.resolve()
    _require(isinstance(data, dict) and data.keys() == {"phase", "attempt"}
             and data["phase"] in DELIVERY_PHASES and data["phase"] not in ("implementation", "review")
             and _hex(data["attempt"], 64), "Invalid delivery send request")
    phase = data["phase"]
    with delivery_write(root, task, client, thread) as (connection, claim):
        bound = require_bound_project(root, fabric_home)
        _require(client in bound["clients"], "Socrates client is not bound to this project")
        revision, binding = _human_revision(root, task), delivery_binding_digest(root)
        check_delivery_enrollment(connection, task, revision, binding)
        intent = delivery_intent(connection, task, phase)
        reports = delivery_reports(connection, task)
        _require(intent is not None and intent["attempt"] == data["attempt"] and intent["claim"] == claim
                 and intent["revision"] == revision and intent["binding_sha256"] == binding
                 and reports and reports[-1]["report_id"] == intent["report_id"]
                 and not delivery_guard_active(connection, task), "Current claim, phase or Guard changed before dispatch")
        gate = connection.execute("SELECT status, next_action FROM task_lifecycles WHERE session_id=?", (task,)).fetchone()
        _require(gate is not None and tuple(gate) == ("active", "implementation" if phase == "freeze" else "rollout"),
                 "Lifecycle gate changed before dispatch")
        if connection.execute("SELECT started FROM delivery_attempts WHERE session_id=? AND phase=?", (task, phase)).fetchone()[0]:
            return False
        delivery_evidence(root, task, intent["evidence"])
        facts = intent["facts"]
        if phase in _OWNER_ACTIONS:
            authority = _current_authority(connection, root, task, revision, binding, phase, facts["target"])
            _require(authority["sequence"] == intent["authority_sequence"], "Owner delivery decision changed after reservation")
        if phase in _REMOTE | {"freeze"}:
            _verify_candidate(root, task, facts)
        if phase in _REMOTE:
            _require_main_read(connection, root, task, intent, reserved=True)
            provider = _provider(root)
            _require(provider is not None and provider.permits_send(phase, ProviderReservation(**intent["provider"]), facts, timeout=5),
                     "Unsupported or changed provider constraints before dispatch")
        _drive_remaining(connection, task)
        connection.execute("UPDATE delivery_attempts SET started=1 WHERE session_id=? AND phase=?", (task, phase))
        return True


def _receipt(connection, task: str, phase: str, correlation: str) -> dict | None:
    row = connection.execute("SELECT receipt_json FROM delivery_attempts WHERE session_id=? AND phase=?",
                             (task, phase)).fetchone()
    record = json.loads(row[0]) if row and row[0] is not None else None
    return record["facts"] if record is not None and record["correlation"] == correlation else None


def _remote_outcome(connection, root: Path, task: str, phase: str, provider: DeliveryProvider | None,
                    intent: dict, claim: dict, release: str) -> ProviderOutcome | None:
    if provider is None:
        return None
    correlation = intent["provider"]["correlation"]
    confirm = getattr(provider, "confirm_receipt", None)
    receipt = _receipt(connection, task, phase, correlation) if confirm is not None else None
    if confirm is not None and receipt is None:
        return None
    if phase == "merge":
        # Merge confirmation checks main again. This is a read-only decision:
        # the current owner grant may authorize observation without authorizing
        # a second merge, even after a verified claim transfer.
        revision, binding = _human_revision(root, task), delivery_binding_digest(root)
        check_delivery_enrollment(connection, task, revision, binding)
        reports = delivery_reports(connection, task)
        gate = connection.execute("SELECT status, next_action FROM task_lifecycles WHERE session_id=?", (task,)).fetchone()
        _require(delivery_claim(connection, task) == claim and intent["release"] == release
                 and intent["revision"] == revision and intent["binding_sha256"] == binding
                 and delivery_intent(connection, task, phase) == intent and reports
                 and reports[-1]["phase"] == phase and reports[-1]["attempt"] == intent["attempt"]
                 and gate is not None and tuple(gate) == ("active", "rollout")
                 and not delivery_guard_active(connection, task),
                 "Claim, readiness, lifecycle or Guard changed before merge confirmation")
        delivery_evidence(root, task, intent["evidence"])
        _require_main_read(connection, root, task, intent, reserved=False)
    timeout = _drive_remaining(connection, task)
    if confirm is not None:
        return confirm(phase, correlation, receipt, intent["facts"], timeout=timeout)
    return provider.outcome(phase, correlation, timeout=timeout)


def _reverify_prior_remote(connection, root: Path, task: str, reports: dict, claim: dict,
                           revision: dict, binding: str, release: str) -> None:
    """Confirm completed effects from a prior claim without adopting or repeating them."""
    for phase in ("publish", "pr"):
        item = reports.get(phase)
        if item is None or item["status"] != "completed":
            continue
        intent = delivery_intent(connection, task, phase)
        _require(intent is not None and item["attempt"] == intent["attempt"]
                 and item["revision"] == intent["revision"] == revision
                 and item["binding_sha256"] == intent["binding_sha256"] == binding
                 and item["release"] == intent["release"] == release,
                 "Prior remote effect does not match its reservation, revision or binding")
        if item["claim"] == intent["claim"] == claim:
            continue
        delivery_evidence(root, task, item["evidence"])
        delivery_evidence(root, task, intent["evidence"])
        _require_main_read(connection, root, task, intent, reserved=False)
        observed = _remote_outcome(connection, root, task, phase, _provider(root), intent, claim, release)
        _require(isinstance(observed, ProviderOutcome)
                 and observed.correlation == intent["provider"]["correlation"]
                 and {**observed.facts, "observed_attempt": intent["attempt"]} == item["facts"],
                 f"Completed {phase} could not be independently reverified; do not replay")


def _local_outcome(connection, root: Path, task: str, phase: str, intent: dict) -> dict | None:
    from .delivery_github import DeliveryGit

    row = connection.execute("SELECT receipt_json FROM delivery_attempts "
                             "WHERE session_id=? AND phase=? AND action_key=? AND started=1",
                             (task, phase, intent["attempt"])).fetchone()
    if row is None or row[0] is None:
        return None
    git = DeliveryGit(root, timeout=_drive_remaining(connection, task))
    start = intent["facts"]
    observed = git.freeze({**start, "task_id": task}) if phase == "freeze" else git.local(phase, start)
    _require(json.loads(row[0])["facts"] == observed, "Local Git state differs from the recorded invocation")
    return observed


_DRIVER_CALLS = 24
_DRIVER_SECONDS = 120


def _drive_remaining(connection, task: str) -> float:
    row = connection.execute("SELECT * FROM delivery_drivers WHERE session_id=?", (task,)).fetchone()
    if row is None:
        return 30  # Non-production contract fixtures have no driver admission.
    now = time.time()
    _require(not row["exhausted"] and row["last_at"] <= now < row["expires_at"],
             "Persisted driver time budget exhausted or clock moved backwards")
    return min(30, row["expires_at"] - now)


@contextmanager
def _fenced_effect(root: Path, task: str, client: str, thread: str, intent: dict, fabric_home: Path | None = None):
    from .distribution import require_bound_project

    phase = intent["phase"]
    # The spent bit is already committed. Hold the actual fence through the
    # invocation (including local Git) so cooperating writers cannot change it.
    with delivery_write(root, task, client, thread) as (connection, claim):
        bound = require_bound_project(root, fabric_home)
        _require(client in bound["clients"] and intent["release"] == bound["release"],
                 "Pinned release or client binding changed before effect")
        revision, binding = _human_revision(root, task), delivery_binding_digest(root)
        check_delivery_enrollment(connection, task, revision, binding)
        exact = {k: v for k, v in intent.items() if k != "sequence"}
        attempt = connection.execute("SELECT started, receipt_json FROM delivery_attempts WHERE session_id=? AND phase=?",
                                     (task, phase)).fetchone()
        reports = delivery_reports(connection, task)
        _require(attempt is not None and attempt["started"] and attempt["receipt_json"] is None
                 and intent["claim"] == claim and intent["revision"] == revision and intent["binding_sha256"] == binding
                 and delivery_intent(connection, task, phase) == exact and reports
                 and {k: v for k, v in reports[-1].items() if k != "sequence"} == exact,
                 "Reservation, claim, revision or report cursor changed before effect")
        step = "implementation" if phase == "freeze" else "rollout"
        lifecycle = connection.execute("SELECT status, next_action FROM task_lifecycles WHERE session_id=?", (task,)).fetchone()
        _require(lifecycle is not None and tuple(lifecycle) == ("active", step) and not delivery_guard_active(connection, task),
                 "Lifecycle or unresolved Guard blocks the actual effect")
        previous = {item["phase"]: item for item in reports[:-1]}
        for prior in DELIVERY_PHASES[:DELIVERY_PHASES.index(phase)]:
            item, original = previous.get(prior), delivery_intent(connection, task, prior)
            _require(item is not None and original is not None and item["status"] == "completed"
                     and item["revision"] == revision and item["binding_sha256"] == binding,
                     "Prior phase proof unavailable before effect")
            delivery_evidence(root, task, item["evidence"])
            delivery_evidence(root, task, original["evidence"])
            if "machine_evidence" in item:
                _require(item["machine_evidence"] == {"attempt": item["attempt"], "facts_sha256": _digest(item["facts"])},
                         "Prior machine evidence changed before effect")
        delivery_evidence(root, task, intent["evidence"])
        authority = _current_authority(connection, root, task, revision, binding, phase, intent["facts"]["target"])
        _require(authority["sequence"] == intent["authority_sequence"], "Owner delivery decision changed before invocation")
        if phase in _REMOTE:
            _require_main_read(connection, root, task, intent, reserved=True)
        _begin_checks(connection, root, task, phase, intent, previous)
        yield connection, _drive_remaining(connection, task)


def _send_remote(root: Path, task: str, client: str, thread: str, intent: dict, *, timeout: float,
                 fabric_home: Path | None = None) -> None:
    provider = _provider(root)
    _require(provider is not None, "Trusted delivery provider became unavailable")
    phase = intent["phase"]
    reservation = ProviderReservation(**intent["provider"])
    with _fenced_effect(root, task, client, thread, intent, fabric_home) as (connection, remaining):
        _require(provider.permits_send(phase, reservation, intent["facts"], timeout=min(5, remaining)),
                 "Unsupported or changed provider constraints at the actual effect")
        result = provider.send(phase, reservation, intent["facts"],
                               timeout=min(timeout, _drive_remaining(connection, task)))
        if result is not None:
            _reject_secret_fields(result)
            stored = connection.execute(
                "UPDATE delivery_attempts SET receipt_json=? WHERE session_id=? AND phase=? AND started=1 AND receipt_json IS NULL",
                (json.dumps({"correlation": reservation.correlation, "facts": result}, sort_keys=True), task, phase),
            )
            _require(stored.rowcount == 1, "Unable to record the single exact invocation receipt")


def _run_local(root: Path, task: str, client: str, thread: str, intent: dict, fabric_home: Path | None) -> None:
    from .delivery_github import DeliveryGit

    phase = intent["phase"]
    with _fenced_effect(root, task, client, thread, intent, fabric_home) as (connection, remaining):
        git = DeliveryGit(root, timeout=remaining)
        if phase == "freeze":
            result = git.freeze({**intent["facts"], "task_id": task}, write=True)
        else:
            result = git.local(phase, intent["facts"], write=True)
        connection.execute("UPDATE delivery_attempts SET receipt_json=? WHERE session_id=? AND phase=?",
                           (json.dumps({"facts": result}, sort_keys=True), task, phase))


def delivery_phase(project_root: Path, session_id: str, client: str, thread_id: str, operation: str,
                   data: dict, fabric_home: Path | None = None, *, _machine: bool = False) -> dict:
    """Store an outcome or return a one-shot permission to dispatch one already-authorized action.

    The caller must be active Socrates and corroborate live facts. A lost grant is treated
    as possibly sent, even if the operation had not actually left the client.
    """
    from .distribution import require_bound_project

    root = project_root.resolve()
    _require(operation in {"begin", "report"} and isinstance(data, dict)
             and len(json.dumps(data, allow_nan=False)) <= 12000, "Invalid or oversized delivery operation")
    _reject_secret_fields(data)
    phase, report_id = data.get("phase"), data.get("report_id")
    status = "in-progress" if operation == "begin" else data.get("status")
    fields = {"phase", "report_id", "revision", "after", "evidence", "facts"}
    if operation == "report":
        fields |= {"status", "reason", "next_action", "decision_actor"}
    _require(data.keys() <= fields and phase in DELIVERY_PHASES and _safe_identifier(report_id)
             and status in ("in-progress", "completed", "blocked", "awaiting-decision")
             and isinstance(data.get("facts", {}), dict), "Invalid delivery report shape")
    if status in {"blocked", "awaiting-decision"}:
        _require(all(isinstance(data.get(f), str) and 0 < len(data[f].strip()) <= 240
                     for f in ("reason", "next_action")), "Report a bounded reason and next action")
    else:
        _require(not ({"reason", "next_action"} & data.keys()), "Reasons and next actions are only for stops")
    _require((status == "awaiting-decision" and data.get("decision_actor") in ("owner", "root", "socrates", "repository-operator"))
             or (status != "awaiting-decision" and "decision_actor" not in data), "Decision actor must be explicit")
    _require(not _machine or operation == "report" and status == "completed"
             and phase in {"freeze", "publish", "pr", "merge", "sync", "cleanup"}, "Invalid machine evidence phase")

    with delivery_write(root, session_id, client, thread_id) as (connection, claim):
        binding = require_bound_project(root, fabric_home)
        _require(client in binding["clients"], "Socrates client is not bound to this project")
        revision, binding_sha = _human_revision(root, session_id), delivery_binding_digest(root)
        _require(data.get("revision") == revision, "Delivery requires exact current pinned human readiness")
        check_delivery_enrollment(connection, session_id, revision, binding_sha)
        reports = delivery_reports(connection, session_id)
        existing = next((r for r in reports if r["report_id"] == report_id), None)
        current_review = delivery_intent(connection, session_id, "review") if phase == "review" else None
        fresh_review = (operation == "begin" and phase == "review"
                        and data["facts"].get("fresh_review") is True and current_review is not None)
        # Preserve past reservations. Only an acknowledged completed review can
        # be superseded, and only by a different exact candidate.
        generation = (":" + _digest({k: data["facts"].get(k) for k in _REVIEW_FIELDS}) + ":" + report_id
                      if fresh_review else "")
        key = (existing["attempt"] if existing is not None else
               current_review["attempt"] if current_review is not None and operation == "report"
               else hashlib.sha256(f"{root.as_uri()}\n{session_id}\n{phase}{generation}".encode()).hexdigest())
        report = {**data, "operation": operation, "claim": claim, "attempt": key,
                  "release": binding["release"], "binding_sha256": binding_sha,
                  "task_id": session_id, "status": status,
                  "facts": data.get("facts", {}), "evidence": data.get("evidence", [])}
        if _machine:
            report["machine_evidence"] = {"attempt": key, "facts_sha256": _digest(report["facts"])}
        if existing is not None:
            _require(report == {k: v for k, v in existing.items()
                                if k not in {"sequence", "provider", "authority_sequence"}}, "Conflicting phase report replay")
            return {"dispatch": False, "replay": True, "report": existing}
        latest = reports[-1] if reports else None
        _require(data.get("after") == (latest["report_id"] if latest else None), "Phase report cursor changed; observe again")
        last = {r["phase"]: r for r in reports}
        order = DELIVERY_PHASES.index(phase)
        prior = DELIVERY_PHASES[:order]
        done = [p for p in DELIVERY_PHASES if last.get(p, {}).get("status") == "completed"]
        refreshing = bool(done and done[-1] == phase and latest["phase"] == phase and status == "completed"
                          and latest["claim"] != claim)
        _require(not refreshing or phase not in {"publish", "pr"}, "Do not reattribute a completed remote effect")
        rechecking_review = refreshing and phase == "review"
        rereview = bool(fresh_review and latest and last["review"]["status"] == "completed"
                        and last["review"]["attempt"] == current_review["attempt"]
                        and all(last.get(p, {}).get("status") == "completed" for p in prior)
                        and done[-1] in {"review", "publish", "pr"}
                        and (latest["claim"] == claim or latest["status"] == "completed"
                             and latest["phase"] in {"review", "publish", "pr"}))
        if operation == "begin" and phase == "review" and report["facts"].get("fresh_review") is True:
            _require(rereview, "Fresh review requires a completed prior review")
        completing_rereview = (phase == "review" and status == "completed" and current_review is not None
                               and current_review["facts"].get("fresh_review") is True
                               and not any(r["status"] == "completed" and r["attempt"] == key for r in reports))
        _require(done == list(prior) or refreshing or rereview or completing_rereview,
                 "Phase is not the next unfinished phase")
        for p in prior:
            _require(last[p]["revision"] == revision and last[p]["binding_sha256"] == report["binding_sha256"],
                     "Prior phase revision or pinned release changed")
            delivery_evidence(root, session_id, last[p]["evidence"])
            prior_attempt = connection.execute("SELECT intent_json FROM delivery_attempts WHERE session_id=? AND phase=?",
                                               (session_id, p)).fetchone()
            _require(prior_attempt is not None, "Prior phase has no reserved action")
            original = json.loads(prior_attempt["intent_json"])
            delivery_evidence(root, session_id, original["evidence"])
        paths = delivery_evidence(root, session_id, report["evidence"])
        lifecycle = connection.execute("SELECT status, next_action FROM task_lifecycles WHERE session_id=?", (session_id,)).fetchone()
        if operation == "begin" or status == "completed":
            _require(lifecycle is not None and lifecycle["status"] == "active" and not delivery_guard_active(connection, session_id),
                     "Lifecycle or unresolved Guard blocks delivery")
        if rechecking_review:
            # Only the attribution and cursor change. The dispatched request,
            # acknowledged verdict, and its evidence remain tied to the original attempt.
            completed_attempts = {r["attempt"] for r in reports if r["status"] == "completed"}
            _require(latest["attempt"] == key and latest["revision"] == revision
                     and latest["binding_sha256"] == binding_sha and latest["release"] == binding["release"]
                     and report["facts"] == latest["facts"] and report["evidence"] == latest["evidence"]
                     and lifecycle["next_action"] in {"review", "validation", "close-out", "rollout"}
                     and not any(row["action_key"] not in completed_attempts
                                 for row in connection.execute("SELECT action_key FROM delivery_attempts WHERE session_id=?", (session_id,))),
                     "Transfer requires the unchanged completed review and no unresolved effect")
        elif (operation == "begin" or status == "completed") and not _machine:
            required_observation = {"task_id": session_id, "phase": phase, "revision": revision,
                                    "operation": operation, "after": data.get("after"), "facts": report["facts"]}
            _require(any(path.name.endswith("-observation.json") and _read_object(path) == required_observation
                         for path in paths), "Record the exact current phase observation as evidence")
            if phase in {"publish", "pr", "merge", "sync", "cleanup"}:
                _require(any(not path.name.endswith("-observation.json")
                             for path in paths), "Attach the corroborating local or provider observation")
        attempt = connection.execute("SELECT intent_json, started FROM delivery_attempts WHERE session_id=? AND phase=?",
                                     (session_id, phase)).fetchone()
        if operation == "begin":
            _require(attempt is None or rereview, "Action already reserved; reconcile read-only, never resend")
            expected_step = "implementation" if phase == "freeze" else phase if phase in {"implementation", "review"} else "rollout"
            _require(lifecycle["next_action"] == expected_step
                     or rereview and _review_step_open(lifecycle["next_action"], report["facts"]),
                     "The existing lifecycle gate is not open")
            if rereview:
                _rereview_basis(connection, root, session_id, reports, current_review, revision, binding_sha, binding["release"])
            elif prior:
                transferred_remote = (phase in {"pr", "merge"} and latest["phase"] == prior[-1]
                                      and latest["status"] == "completed")
                _require(last[prior[-1]]["claim"] == claim or transferred_remote,
                         "Previous report is stale under this claim; reconcile first")
                if last[prior[-1]]["claim"] != claim:
                    _rereview_basis(connection, root, session_id, reports, delivery_intent(connection, session_id, "review"),
                                    revision, binding_sha, binding["release"])
            _require(paths, "Dispatch requires fresh preflight evidence")
            _begin_checks(connection, root, session_id, phase, report, last)
            if phase in _OWNER_ACTIONS:
                authority = _current_authority(connection, root, session_id, revision, binding_sha, phase, report["facts"]["target"])
                report["authority_sequence"] = authority["sequence"]
            if phase in _REMOTE:
                _require_main_read(connection, root, session_id, report, reserved=True)
                _reverify_prior_remote(connection, root, session_id, last, claim, revision, binding_sha, binding["release"])
                report["provider"] = _provider_reservation(root, phase, report["facts"], timeout=_drive_remaining(connection, session_id))
            if rereview:
                _require(any(report["facts"][k] != current_review["facts"][k] for k in _REVIEW_FIELDS),
                         "Fresh review needs a changed candidate")
            if phase == "review":
                report["authority_sequence"] = _verify_review_main(connection, root, session_id, report, reserved=False)
                _verify_candidate(root, session_id, report["facts"])
            if rereview:
                connection.execute("UPDATE delivery_attempts SET phase=? WHERE session_id=? AND phase='review'",
                                   ("review:" + current_review["attempt"], session_id))
            connection.execute("INSERT INTO delivery_attempts(session_id, phase, action_key, intent_json) VALUES (?,?,?,?)",
                               (session_id, phase, key, json.dumps(report, sort_keys=True)))
        elif status == "completed":
            _require(attempt is not None and attempt["started"], "Completion has no dispatched reservation")
            intent = json.loads(attempt["intent_json"])
            _require(intent["revision"] == revision and intent["binding_sha256"] == binding_sha
                     and intent["release"] == binding["release"],
                     "Reserved action belongs to a different revision or binding")
            if phase == "review" and not rechecking_review:
                _require(intent["claim"] == claim and _review_step_open(lifecycle["next_action"], intent["facts"]),
                         "Review claim or lifecycle changed before acceptance")
            delivery_evidence(root, session_id, intent["evidence"])
            _completion_checks(connection, root, session_id, phase, report, intent, last, paths,
                               rechecking_review=rechecking_review)
            if refreshing:
                _require(report["facts"] == latest["facts"], "Re-attribution may not change a completed outcome")
        elif status == "in-progress":
            _require(attempt is not None, "An in-progress phase needs a reserved action")
        connection.execute("INSERT INTO delivery_reports(session_id, report_id, phase, payload_json) VALUES (?,?,?,?)",
                           (session_id, report_id, phase, json.dumps(report, sort_keys=True)))
        return {"dispatch": operation == "begin", "replay": False, "report": delivery_reports(connection, session_id)[-1]}


class ActiveDeliveryCallbacks(Protocol):
    """Callbacks of an already-running, real claimed session; never launch or wake a chat."""
    def prepare(self, phase: str, snapshot: dict, *, deadline: float) -> dict:
        """Read preconditions and prepare one scoped request; no dispatch or delivery effect."""

    def perform(self, reservation: dict, *, deadline: float) -> None:
        """Carry out one synchronous specialist handoff or Root report using the existing client."""

    def inspect(self, reservation: dict, *, deadline: float) -> dict | None:
        """Inspect or record returned evidence; never resend. None means not yet proved."""


def _close_completed(root: Path, task: str, thread: str, lifecycle: dict | None, report: dict) -> None:
    step = {"freeze": "implementation", "review": "review", "root-report": "rollout"}.get(report.get("phase"))
    if step and report.get("status") == "completed" and lifecycle and lifecycle["next_action"] == step:
        refs = report["evidence"] or (read_delivery_intent(root, task, report["phase"]) or {}).get("evidence", [])
        _require(refs, "Lifecycle closure evidence is unavailable")
        transition_step(root, task, step, "done", refs[0]["path"],
                        "Verified report-driven phase outcome", thread_id=thread)


def _review_refresh(report: dict) -> dict:
    return {**{key: report[key] for key in ("phase", "revision", "facts", "evidence", "status")},
            "after": report["report_id"], "report_id": "verified-" + uuid.uuid4().hex}


def _transferred_preflight(root: Path, task: str, client: str, thread: str, latest: dict,
                          fabric_home: Path | None) -> tuple[str, str]:
    """Check historical proof without appending a report under the new claim."""
    from .distribution import require_bound_project

    with delivery_write(root, task, client, thread) as (connection, claim):
        pinned = require_bound_project(root, fabric_home)
        revision, bound = _human_revision(root, task), delivery_binding_digest(root)
        check_delivery_enrollment(connection, task, revision, bound)
        reports = delivery_reports(connection, task)
        verdict = next((r for r in reversed(reports) if r["phase"] == "review"), None)
        review = delivery_intent(connection, task, "review")
        gate = connection.execute("SELECT status, next_action FROM task_lifecycles WHERE session_id=?", (task,)).fetchone()
        _require(client in pinned["clients"] and reports and reports[-1] == latest and latest["claim"] != claim
                 and latest["status"] == "completed" and latest["phase"] in {"review", "publish", "pr"}
                 and verdict is not None and verdict["status"] == "completed" and review is not None
                 and verdict["attempt"] == review["attempt"] and gate is not None and gate["status"] == "active"
                 and _review_step_open(gate["next_action"], {"fresh_review": True})
                 and not delivery_guard_active(connection, task),
                 "Transfer does not have a completed review eligible for rechecking")
        _rereview_basis(connection, root, task, reports, review, revision, bound, pinned["release"])
        _reverify_prior_remote(connection, root, task, {r["phase"]: r for r in reports}, claim,
                               revision, bound, pinned["release"])
        comparison, _ = _read_review_main(connection, root, task, review)
        try:
            _verify_candidate(root, task, review["facts"])
        except _ReviewDrift:
            return "review", comparison
        if comparison != review["facts"]["comparison"]:
            return "review", comparison
        return {"review": "publish", "publish": "pr", "pr": "merge"}[latest["phase"]], comparison


def _fresh_review_preflight(root: Path, task: str, snapshot: dict, latest: dict, lifecycle: dict | None,
                            comparison: str) -> dict:
    frozen = read_delivery_intent(root, task, "freeze")
    return {"status": "preflight", "phase": "review", "fresh_review": True,
            "reason": "Reviewed tip, comparison or whole diff changed",
            "comparison": comparison,
            "revision": snapshot["revision"], "after": latest["report_id"], "last_report": latest,
            "lifecycle_action": (lifecycle or {}).get("next_action"), "frozen_inputs": (frozen or {}).get("evidence", [])}


def coordinate_pending(project_root: Path, task: str, client: str, thread: str,
                       data: dict, fabric_home: Path | None = None) -> dict:
    """One bounded call by the real Socrates turn; never invoke a client process."""
    from .clients import detect_client
    from .distribution import require_bound_project

    root = project_root.resolve()
    _require(isinstance(data, dict), "Pending action must be an object")
    action = data.get("action", "next")
    _require(action in ("next", "start", "finish"), "Unknown pending action operation")
    _require(data.keys() <= {"action"} | ({"preflight"} if action == "start" else {"outcome"} if action == "finish" else set()),
             "Unexpected pending action fields")
    phase_hint = (data.get("preflight") if action == "start" else data.get("outcome")) or {}
    phase_hint = phase_hint.get("phase") if isinstance(phase_hint, dict) else None

    def stop(reason: str, phase: str | None = None, *, unsupported: bool = False) -> dict:
        # A stop remains recordable when readiness, evidence or authority has
        # changed. It never modifies attempts, approvals or the lifecycle.
        reason = reason[:240]
        try:
            _reject_secret_fields({"reason": reason})
        except ValueError:
            reason = "Scoped driver check failed; inspect locally without exposing credentials"
        with delivery_write(root, task, client, thread) as (connection, claim):
            latest = delivery_reports(connection, task)
            done = {item["attempt"] for item in latest if item["status"] == "completed"}
            reserved = next((row for row in connection.execute(
                "SELECT phase, action_key, started FROM delivery_attempts WHERE session_id=?", (task,),
            ) if row["action_key"] not in done), None)
            state = {"status": "reconcile-only" if reserved else "unsupported" if unsupported else "blocked",
                     "phase": reserved["phase"] if reserved else phase,
                     "attempt": reserved["action_key"] if reserved else None,
                     "cursor": latest[-1]["report_id"] if latest else None,
                     "reason": reason, "claim": claim,
                     "next_action": "inspect without resending" if reserved else "review the blocked prerequisite"}
            if unsupported:
                state["capability"] = "unsupported"
            now = time.time()
            connection.execute(
                "UPDATE delivery_drivers SET stop_json=?, exhausted=CASE "
                "WHEN last_at>? OR expires_at<=? THEN 1 ELSE exhausted END WHERE session_id=?",
                (json.dumps(state, sort_keys=True), now, now, task),
            )
        return state

    with delivery_write(root, task, client, thread) as (connection, _claim):
        _require(connection.execute("SELECT 1 FROM delivery_enrollments WHERE session_id=?", (task,)).fetchone(),
                 "Pending actions require enrollment")
        now = time.time()
        connection.execute("INSERT OR IGNORE INTO delivery_drivers(session_id,calls,expires_at,last_at) VALUES (?,0,?,?)",
                           (task, now + _DRIVER_SECONDS, now))
        budget = connection.execute("SELECT * FROM delivery_drivers WHERE session_id=?", (task,)).fetchone()
        exhausted = (budget["exhausted"] or budget["calls"] >= _DRIVER_CALLS
                     or not budget["last_at"] <= now < budget["expires_at"])
        if exhausted:
            connection.execute("UPDATE delivery_drivers SET exhausted=1 WHERE session_id=?", (task,))
        else:
            connection.execute("UPDATE delivery_drivers SET calls=calls+1,last_at=? WHERE session_id=?", (now, task))
    if exhausted:
        return stop("Persisted Copilot driver budget exhausted (call limit, deadline or clock regression)", phase_hint)
    try:
        binding = require_bound_project(root, fabric_home)
    except (OSError, ValueError):
        return stop("Current pinned project binding is unavailable for delivery", phase_hint)
    if client != "copilot" or client not in binding["clients"] or client not in detect_client(root).candidates or not shutil.which("copilot"):
        return stop("No detected bound Copilot CLI in-turn task/shell surface", phase_hint)

    def read() -> tuple[dict | None, dict]:
        lifecycle, _, state = observe_task_memory(root, task)
        snapshot = state["delivery"]
        claim = snapshot["claim"] or {}
        _require(snapshot["enrolled"] and claim.get("thread_id") == thread and claim.get("client") == client,
                 "Pending actions require the enrolled current Copilot claim")
        return lifecycle, snapshot

    def report(data: dict, *, machine: bool = False) -> dict:
        return delivery_phase(root, task, client, thread, "report", data, fabric_home, _machine=machine)["report"]

    def next_action() -> dict:
        nonlocal phase_hint
        lifecycle, snapshot = read()
        latest = snapshot["report"] or {}
        if snapshot["status"] == "completed":
            _close_completed(root, task, thread, lifecycle, latest)
            if latest["phase"] == "root-report":
                return {"status": "worker-reported", "report": latest, "root_receipt": "unconfirmed"}
            lifecycle, snapshot = read()
        unresolved = snapshot["unresolved_attempt"]
        if unresolved:
            phase = unresolved["phase"]
            phase_hint = phase
            intent = read_delivery_intent(root, task, phase)
            _require(intent is not None, "Reserved intent unavailable")
            facts = None
            reason = "No exact trusted outcome available for the reserved effect"
            try:
                with delivery_write(root, task, client, thread) as (connection, claim):
                    started = connection.execute("SELECT started FROM delivery_attempts WHERE session_id=? AND phase=?", (task, phase)).fetchone()[0]
                    if started and phase in _REMOTE:
                        pinned = require_bound_project(root, fabric_home)
                        _require(client in pinned["clients"], "Socrates client is not bound for confirmation")
                        result = _remote_outcome(connection, root, task, phase, _provider(root), intent, claim, pinned["release"])
                        facts = result.facts if result is not None else None
                        reason = "No exact invocation receipt for this remote attempt; resource state cannot establish attribution"
                    elif started and phase in _LOCAL:
                        facts = _local_outcome(connection, root, task, phase, intent)
                        reason = "No exact local invocation receipt; inspect Git state without repeating the effect"
                    elif not started:
                        reason = "Reservation has no committed dispatch; no automatic restart"
                    else:
                        reason = "Reserved in-turn handoff has no verified result yet"
            except DeliveryUnsupported as error:
                return stop(str(error), phase, unsupported=True)
            except ValueError as error:
                reason = str(error)
            except (AttributeError, KeyError, OSError, TypeError):
                reason = "Read-only verification could not obtain the reserved effect evidence"
            if facts is None:
                return stop(reason, phase)
            rid = "verified-" + uuid.uuid4().hex
            facts = {**facts, "observed_attempt": intent["attempt"]}
            current = report({"phase": phase, "after": latest["report_id"], "revision": snapshot["revision"],
                              "facts": facts, "status": "completed", "report_id": rid}, machine=True)
            return {"status": "phase-completed", "report": current, "next_action": "next"}
        phase = snapshot["next_action"] or "implementation"
        phase_hint = phase
        if snapshot["status"] == "stale":
            if (latest.get("phase") in {"review", "publish", "pr"} and latest["status"] == "completed"
                    and latest["claim"] != snapshot["claim"]):
                phase_hint = latest["phase"]
                if latest["phase"] == "review":
                    try:
                        current = report(_review_refresh(latest))
                    except _ReviewDrift:
                        pass  # A failed refresh has not written a report.
                    else:
                        _close_completed(root, task, thread, lifecycle, current)
                        return {"status": "phase-completed", "report": current, "next_action": "next"}
                phase, comparison = _transferred_preflight(root, task, client, thread, latest, fabric_home)
                if phase == "review":
                    return _fresh_review_preflight(root, task, snapshot, latest, lifecycle, comparison)
                return {"status": "preflight", "phase": phase, "revision": snapshot["revision"],
                        "after": latest["report_id"], "lifecycle_action": (lifecycle or {}).get("next_action"),
                        "last_report": latest}
            return stop("Current delivery claim, revision, human readiness or proof is stale", latest.get("phase"))
        if snapshot["next_action"] == "inspect-guard-before-progression":
            return stop("Unresolved Guard blocks delivery progression", latest.get("phase"))
        if snapshot["status"] in {"blocked", "awaiting-decision"}:
            return {"status": snapshot["status"], "report": latest, "next_action": phase}
        if phase in _REMOTE:
            with delivery_write(root, task, client, thread) as (connection, claim):
                pinned = require_bound_project(root, fabric_home)
                revision, bound = _human_revision(root, task), delivery_binding_digest(root)
                check_delivery_enrollment(connection, task, revision, bound)
                reports = delivery_reports(connection, task)
                last = {item["phase"]: item for item in reports}
                current = reports[-1] if reports else {}
                completed = last.get("review", {})
                reviewed = delivery_intent(connection, task, "review")
                gate = connection.execute("SELECT status, next_action FROM task_lifecycles WHERE session_id=?", (task,)).fetchone()
                _require(client in pinned["clients"] and reviewed is not None
                         and current.get("report_id") == latest.get("report_id") and current.get("claim") == claim
                         and completed.get("status") == "completed" and completed.get("attempt") == reviewed["attempt"]
                         and current.get("revision") == completed.get("revision") == reviewed["revision"] == revision
                         and current.get("binding_sha256") == completed.get("binding_sha256") == reviewed["binding_sha256"] == bound
                         and reviewed["release"] == pinned["release"]
                         and next((p for p in DELIVERY_PHASES if last.get(p, {}).get("status") != "completed"), None) == phase
                         and gate is not None and gate["status"] == "active" and gate["next_action"] in {"validation", "close-out", "rollout"}
                         and not delivery_guard_active(connection, task),
                         "Claim, readiness, lifecycle, review or Guard changed before the remote-main read")
                delivery_evidence(root, task, reviewed["evidence"])
                delivery_evidence(root, task, completed["evidence"])
                _reverify_prior_remote(connection, root, task, last, claim, revision, bound, pinned["release"])
                comparison, _ = _read_review_main(connection, root, task, reviewed)
                try:
                    _verify_candidate(root, task, reviewed["facts"])
                except _ReviewDrift:
                    drift = True
                else:
                    drift = comparison != reviewed["facts"]["comparison"]
            if drift:
                return _fresh_review_preflight(root, task, snapshot, latest, lifecycle, comparison)
        frozen = read_delivery_intent(root, task, "freeze") if phase == "review" else None
        return {"status": "preflight", "phase": phase, "revision": snapshot["revision"],
                "after": latest.get("report_id"), "lifecycle_action": (lifecycle or {}).get("next_action"),
                "last_report": latest, **({"frozen_inputs": frozen["evidence"]} if frozen else {})}

    try:
        if action == "next":
            return next_action()
        lifecycle, snapshot = read()
        if action == "finish":
            _require(isinstance(data.get("outcome"), dict), "Missing outcome")
            outcome = report(data["outcome"])
            _close_completed(root, task, thread, lifecycle, outcome)
            return {"status": outcome["status"], "report": outcome, "next_action": "next"}
        preflight = data.get("preflight")
        _require(isinstance(preflight, dict) and not snapshot["unresolved_attempt"], "Action already reserved; reconcile without resending")
        result = delivery_phase(root, task, client, thread, "begin", preflight, fabric_home)
        _require(result["dispatch"], "Reservation replay cannot dispatch")
        intent = result["report"]
        phase = intent["phase"]
        spend = {"phase": phase, "attempt": intent["attempt"]}
        if phase in {"implementation", "review"}:
            key = intent["facts"]["request_id"]
            _require(mark_request_dispatched(root, key, session_id=task, thread_id=thread, delivery_attempt=intent["attempt"]),
                     "Specialist reservation already consumed")
            return {"status": "invoke-specialist", **spend, "request_id": key, "role": "dev" if phase == "implementation" else "review"}
        _require(consume_delivery_action(root, task, client, thread, spend, fabric_home), "Action reservation already consumed")
        if phase == "root-report":
            return {"status": "invoke-local", **spend, "facts": intent["facts"]}
        if phase in _REMOTE:
            _send_remote(root, task, client, thread, intent, timeout=30, fabric_home=fabric_home)
        elif phase in _LOCAL:
            _run_local(root, task, client, thread, intent, fabric_home)
        return next_action()
    except DeliveryUnsupported as error:
        return stop(str(error), phase_hint, unsupported=True)
    except ValueError as error:
        return stop(str(error), phase_hint)
    except TimeoutError:
        return stop("Scoped effect timed out without an exact result; it may have been sent", phase_hint)
    except (AttributeError, KeyError, TypeError, OSError):
        return stop("Scoped effect or verification could not obtain its exact result", phase_hint)


def coordinate_delivery(project_root: Path, task: str, client: str, thread: str,
                        callbacks: ActiveDeliveryCallbacks | None, *, seconds: float = 60,
                        checks: int = 24, fabric_home: Path | None = None) -> dict:
    """Drive one active turn through durable outcomes, stopping visibly when unsupported."""
    _require(type(checks) is int and 1 <= checks <= 32 and 0 < seconds <= 300, "Invalid coordination budget")
    if callbacks is None:
        return {"status": "unsupported", "reason": "no active synchronous client callback is available",
                "next_action": "use a supported active worker integration"}
    deadline = time.monotonic() + seconds
    root = project_root.resolve()

    def phase_call(operation: str, data: dict) -> dict:
        return delivery_phase(root, task, client, thread, operation, data, fabric_home)

    def stop(snapshot: dict, phase: str, reason: str, next_action: str, *, unsupported: bool = False) -> dict:
        data = {"phase": phase, "after": (snapshot["report"] or {}).get("report_id"),
                "revision": snapshot["revision"], "report_id": "stop-" + uuid.uuid4().hex,
                "status": "blocked", "reason": reason, "next_action": next_action}
        state = {"status": "blocked", "reason": reason, "next_action": next_action}
        if unsupported:
            state.update(status="reconcile-only" if snapshot["unresolved_attempt"] else "unsupported", capability="unsupported")
        try:
            return {**state, "report": phase_call("report", data)["report"]}
        except (KeyError, OSError, ValueError):
            return {**state, "recorded": False}

    phase = "implementation"
    for _ in range(checks):
        lifecycle, _, state = observe_task_memory(root, task)
        snapshot = state["delivery"]
        report = snapshot["report"] or {}
        unresolved = snapshot["unresolved_attempt"]
        refresh = not unresolved and snapshot["status"] == "stale" and report.get("status") == "completed"
        phase = unresolved["phase"] if unresolved else report["phase"] if refresh else snapshot["next_action"] or "implementation"
        if not snapshot["enrolled"] or (snapshot["claim"] or {}).get("thread_id") != thread or snapshot["claim"]["client"] != client:
            return {"status": "blocked", "reason": "not enrolled or current claim unavailable",
                    "next_action": "verify enrollment and the real claimed worker"}
        if snapshot["status"] == "completed":
            _close_completed(root, task, thread, lifecycle, report)
        if report.get("phase") == "root-report" and snapshot["status"] == "completed":
            return {"status": "worker-reported", "report": report, "root_receipt": "unconfirmed"}
        if not unresolved and not refresh and snapshot["status"] in {"stale", "blocked", "awaiting-decision"}:
            return {"status": snapshot["status"], "report": report, "next_action": snapshot["next_action"]}
        if phase not in DELIVERY_PHASES:
            return {"status": "blocked", "reason": snapshot["reason"],
                    "next_action": snapshot["next_action"] or "inspect workflow gates"}
        if time.monotonic() >= deadline:
            return stop(snapshot, phase, "Worker budget exhausted", "reconcile without resending")
        try:
            if refresh and phase in {"review", "publish", "pr"} and report["claim"] != snapshot["claim"]:
                if phase == "review":
                    try:
                        completed = phase_call("report", _review_refresh(report))["report"]
                    except _ReviewDrift:
                        pass
                    else:
                        _close_completed(root, task, thread, lifecycle, completed)
                        continue
                phase, comparison = _transferred_preflight(root, task, client, thread, report, fabric_home)
                if phase == "review":
                    snapshot = {**snapshot, **_fresh_review_preflight(root, task, snapshot, report, lifecycle, comparison)}
                snapshot = {**snapshot, "next_action": phase}
                refresh = False
            if unresolved or refresh:
                # Never call prepare, consume or perform for an existing attempt.
                existing = read_delivery_intent(root, task, phase)
                _require(existing is not None, "Reserved intent unavailable")
                outcome = callbacks.inspect({**existing, "snapshot": snapshot}, deadline=deadline)
                if outcome is None:
                    time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
                    continue
            else:
                data = callbacks.prepare(phase, snapshot, deadline=deadline)
                _require(time.monotonic() < deadline and data.get("phase") == phase, "Callback budget or phase mismatch")
                if data.get("status") in ("blocked", "awaiting-decision"):
                    return {"status": data["status"], "report": phase_call("report", data)["report"]}
                reservation = phase_call("begin", data)
                _require(reservation["dispatch"], "Reservation replay cannot dispatch")
                intent = reservation["report"]
                if phase in {"implementation", "review"}:
                    allowed = mark_request_dispatched(root, intent["facts"]["request_id"], session_id=task,
                                                      thread_id=thread, delivery_attempt=intent["attempt"])
                else:
                    allowed = consume_delivery_action(root, task, client, thread,
                                                      {"phase": phase, "attempt": intent["attempt"]}, fabric_home)
                _require(allowed and time.monotonic() < deadline, "Dispatch unavailable or out of budget")
                if phase in _REMOTE:
                    _send_remote(root, task, client, thread, intent, timeout=min(30, deadline - time.monotonic()))
                elif phase in _LOCAL:
                    _run_local(root, task, client, thread, intent, fabric_home)
                else:
                    callbacks.perform(intent, deadline=deadline)
                continue
            _require(time.monotonic() < deadline, "Reconciliation budget exhausted")
            completed = phase_call("report", outcome)["report"]
            if completed["status"] != "completed":
                return {"status": completed["status"], "report": completed}
            _close_completed(root, task, thread, lifecycle, completed)
        except DeliveryUnsupported as error:
            latest = observe_task_memory(root, task)[2]["delivery"]
            action = ("inspect without resending" if latest["unresolved_attempt"]
                      else "leave the effect undispatched until a trusted provider is available")
            return stop(latest, phase, str(error), action, unsupported=True)
        except (KeyError, OSError, ValueError):
            latest = observe_task_memory(root, task)[2]["delivery"]
            return stop(latest, phase, "Callback, authority or delivery gate did not establish a result",
                        "inspect the current gate and reconcile without resending")
    snapshot = observe_task_memory(root, task)[2]["delivery"]
    last = snapshot["report"] or {}
    if last.get("phase") == "root-report" and snapshot["status"] == "completed":
        return {"status": "worker-reported", "report": last, "root_receipt": "unconfirmed"}
    next_phase = (snapshot["unresolved_attempt"] or {}).get("phase") or snapshot["next_action"]
    return stop(snapshot, next_phase if next_phase in DELIVERY_PHASES else phase,
                "Worker check budget exhausted", "reconcile without resending")
