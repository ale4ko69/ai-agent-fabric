from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys

from .clients import detect_client
from .client_launch import LAUNCH_CLIENTS, launch_client
from .capabilities import load_capabilities, unmet_requirements
from .bootstrap import bash_install_plan, install_bash
from .installer import load_project_profile, resolve_project_command
from .environment import detect_environment
from .memory import acknowledge_result, attest_new_product_mvp_approval, claim_socrates_chat, initialize, mark_request_dispatched, pending_requests, pending_results, quarantined_results, record, restore as restore_memory, start_session, submit_request, submit_result
from .task_specs import approve_planned_task, approval_preview, archive_task, attest_chat_approval, attest_root_delegation, revoke_root_delegation, attest_root_approval, delegation_preview, create_task, implementation_readiness, new_product_mvp_preview, require_new_product_client, validate_task
from .harness import close_retrospective, flush_guard_traces, health_report, record_checkpoint, resume_snapshot, retrospective_input
from .maintenance import apply_candidate, candidate_digest, inspect_operation, preview_candidate, parse_candidate, _safe_path
from .socrates import coordinate_pending, delivery_control, delivery_phase, diagnose
from .entrypoints import archive_completed_task, follow_observations, observe_tasks, prepare_project_root_route, process_project_root_host_result, recover_unicode_package, recover_task_metadata, restore_picker, restore_task, root_client_selection, start_preview, start_task, work_router
from .distribution import adapter_manifest, bind_project, binding_preview, client_enable_preview, client_rollback_preview, client_uninstall_preview, codex_skill_enable_preview, default_fabric_home, disable_codex_skills, enable_client, enable_codex_skills, enter_secret, install_release, onboard_project, project_context, project_onboarding_preview, project_rollback_preview, project_status, project_update_preview, release_preview, release_source_digest, repair_project_update, repair_project_update_preview, require_bound_project, rollback_client, rollback_project, secret_entry_preview, uninstall_client, update_project
from .memory import guard_retry_abandon, socrates_write_scope, transfer_socrates_chat
from .socrates import record_guard_failure, record_guard_retry_success, record_harness_signal, resolve_guard, transition_step
from .project_install import install_project, project_install_preview, restrict_runtime_command
from .project_update import project_update_preview as project_only_update_preview, project_recovery_preview, update_project_only, repair_project_only, rollback_project_only
from .project_git_cleanup import apply_project_git_cleanup, project_git_cleanup_preview
from .release_journal import project_journal, release_notes
from .codex_project import codex_project_preview, codex_project_status, install_codex_project


def main(*, project_runtime: Path | None = None, project_bootstrap: bool = False,
         installed_dispatch: bool = False, reviewed_updater_root: Path | None = None) -> None:
    # Локальный launcher задаёт scope до разбора аргументов; обычный global CLI не меняется.
    if project_runtime is not None:
        import os
        os.environ["AI_AGENT_FABRIC_HOME"] = str(project_runtime / ".agent-fabric/runtime")
    # Windows may inherit a legacy CP1252 console. JSON is always UTF-8.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="strict")
    parser = argparse.ArgumentParser(
        prog="ai-agent-fabric",
        description="Manage versioned Fabric releases and project-local task workflows.",
        epilog="Start with 'project status <project> --json' and 'work <project> --json'. Use '<command> --help' for options; previews do not apply changes.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    publish_parser = sub.add_parser("publish", help="Explicitly dispatch and verify official Fabric Publish (installed only)")
    publish_parser.add_argument("--reconcile-only", action="store_true",
                                help="Observe existing Publish evidence without dispatch")
    publish_parser.add_argument("--prior-outcome", type=Path,
                                help="Retain unresolved output as a no-send fence; never adopt it as a receipt")
    detect = sub.add_parser("detect", help="Detect host environment without executing project commands")
    detect.add_argument("--json", action="store_true")
    detect_client_command = sub.add_parser("detect-client", help="Detect a repository-local agent client")
    detect_client_command.add_argument("target", type=Path)
    detect_client_command.add_argument("--json", action="store_true")
    preflight = sub.add_parser("preflight", help="Compare declared project requirements to detected capabilities")
    preflight.add_argument("target", type=Path)
    preflight.add_argument("--json", action="store_true")
    work = sub.add_parser("work", help="Route a bound project to one restore or new-task path without writing", description="Inspect a bound project's task list and choose the next entry path; this command does not start work or modify task state.", epilog="Example: ai-agent-fabric work /path/to/project --json. Next: restore the selected task or preview start.")
    work.add_argument("target", type=Path)
    work.add_argument("selector", nargs="?")
    work.add_argument("--home", type=Path, default=default_fabric_home())
    work.add_argument("--json", action="store_true")
    launch = sub.add_parser(
        "launch", help="Open a client for the current Fabric project",
        description="Open a bound client without changing the binding or task state. Cloud is reserved for a future provider.",
    )
    launch.add_argument("client", choices=LAUNCH_CLIENTS)
    start = sub.add_parser("start", help="Preview or explicitly create one task package and request a separate Socrates chat", description="Requires a bound project. Without --apply, inspect the proposed package; --apply creates it and requests a separate Socrates chat.", epilog="Example: ai-agent-fabric start /path/to/project --title 'Fix error' --type small-bug --json. Next: review and use --apply, then claim the task in its Socrates chat.")
    start.add_argument("target", type=Path)
    start.add_argument("--title", required=True)
    start.add_argument("--type", dest="work_class", required=True, choices=("small-bug", "planned"))
    start.add_argument("--id")
    start.add_argument("--new-product", action="store_true", help="Opt into New Product discovery; requires --type planned and a Codex binding")
    start.add_argument("--home", type=Path, default=default_fabric_home())
    start.add_argument("--apply", action="store_true", help="Create the previewed package; omitted by default")
    start.add_argument("--json", action="store_true")
    restore = sub.add_parser("restore", help="Resume one bound task's Socrates lifecycle without running project commands", description="Without a selector, list active tasks. With one, restore durable task context; no project command is executed.", epilog="Example: ai-agent-fabric restore /path/to/project my-task --json. Next: reopen the returned Socrates chat and continue its durable step.")
    restore.add_argument("target", type=Path)
    restore.add_argument("task_id", nargs="?", help="Task id, exact title, or one-based number from the restore task list")
    for root_command in (start, restore):
        root_command.add_argument("--request-client", help="Actual client hosting the verified Root request")
        root_command.add_argument("--client", help="Explicit owner selection of another bound client (does not change saved ownership)")
    restore.add_argument("--home", type=Path, default=default_fabric_home())
    restore.add_argument("--json", action="store_true")
    observe = sub.add_parser("observe", help="Read independent durable snapshots for explicit task IDs; does not monitor chats")
    observe.add_argument("target", type=Path)
    observe.add_argument("task_ids", nargs="+", help="Exact task IDs")
    observe.add_argument("--home", type=Path, default=default_fabric_home())
    observe.add_argument("--json", action="store_true")
    observe.add_argument("--follow", action="store_true", help="Stream changed durable snapshots within a finite budget")
    observe.add_argument("--polls", type=int, default=12)
    observe.add_argument("--seconds", type=float, default=30)
    recover = sub.add_parser("recover-unicode-package", help="Preview or migrate one legacy Unicode task package into a safe ASCII Socrates lifecycle")
    recover.add_argument("target", type=Path)
    recover.add_argument("source", help="Exact existing directory name below docs/specs/active")
    recover.add_argument("--id", help="Optional lowercase ASCII kebab-case replacement id")
    recover.add_argument("--apply", action="store_true", help="Apply the previewed rename and lifecycle recovery")
    recover.add_argument("--home", type=Path, default=default_fabric_home())
    recover.add_argument("--json", action="store_true")
    memory = sub.add_parser("memory", help="Manage a target repository's local memory")
    memory_sub = memory.add_subparsers(dest="memory_command", required=True)
    memory_init = memory_sub.add_parser("init")
    memory_init.add_argument("target", type=Path)
    memory_init.add_argument("--home", type=Path, default=default_fabric_home())
    memory_quarantine = memory_sub.add_parser("quarantine", help="Inspect retained local results that need human relinking")
    memory_quarantine.add_argument("target", type=Path)
    memory_quarantine.add_argument("--home", type=Path, default=default_fabric_home())
    memory_quarantine.add_argument("--json", action="store_true")
    memory_pending_requests = memory_sub.add_parser("pending-requests", help="List outstanding project-local delegation requests")
    memory_pending_requests.add_argument("target", type=Path)
    memory_pending_requests.add_argument("--session", required=True)
    memory_pending_requests.add_argument("--home", type=Path, default=default_fabric_home())
    memory_pending_requests.add_argument("--json", action="store_true")
    memory_pending_results = memory_sub.add_parser("pending-results", help="List specialist results waiting for acknowledgement")
    memory_pending_results.add_argument("target", type=Path)
    memory_pending_results.add_argument("--session", required=True)
    memory_pending_results.add_argument("--home", type=Path, default=default_fabric_home())
    memory_pending_results.add_argument("--json", action="store_true")
    memory_submit_result = memory_sub.add_parser("submit-result", help="Enqueue a typed specialist result for a dispatched request")
    memory_submit_result.add_argument("target", type=Path)
    memory_submit_result.add_argument("--result", required=True, help="JSON result envelope")
    memory_submit_result.add_argument("--home", type=Path, default=default_fabric_home())
    memory_submit_result.add_argument("--json", action="store_true")
    memory_restore = memory_sub.add_parser("restore", help="Read one project-local memory session")
    memory_restore.add_argument("target", type=Path)
    memory_restore.add_argument("--session", required=True)
    memory_restore.add_argument("--home", type=Path, default=default_fabric_home())
    memory_restore.add_argument("--json", action="store_true")
    root_chat = sub.add_parser("root-chat", help="Prepare or accept a structured host request for a verified project Root chat")
    root_chat_sub = root_chat.add_subparsers(dest="root_chat_command", required=True)
    root_chat_request = root_chat_sub.add_parser("request", help="Prepare an exact-identity lookup for one project Root")
    root_chat_request.add_argument("target", type=Path)
    root_chat_request.add_argument("task_id")
    root_chat_request.add_argument("--title", required=True)
    root_chat_request.add_argument("--client", required=True, choices=("codex", "copilot", "claude"))
    root_chat_request.add_argument("--home", type=Path, default=default_fabric_home())
    root_chat_request.add_argument("--json", action="store_true")
    root_chat_result = root_chat_sub.add_parser("result", help="Validate a host result and continue Root routing only on verified evidence")
    root_chat_result.add_argument("target", type=Path)
    root_chat_result.add_argument("--request", required=True, help="JSON host request returned by root-chat request")
    root_chat_result.add_argument("--result", required=True, help="Structured JSON result from the selected host")
    root_chat_result.add_argument("--home", type=Path, default=default_fabric_home())
    root_chat_result.add_argument("--json", action="store_true")
    guard = sub.add_parser("guards", help="Record and process concrete project-local Guard failures")
    guard_sub = guard.add_subparsers(dest="guard_command", required=True)
    guard_failure = guard_sub.add_parser("failure", help="Record one Guard failure and its declared policy outcome", description="Requires a claimed task, a concrete failure and an existing project-local evidence artifact. Records the pinned Guard outcome; it never retries the action.", epilog="Example: ai-agent-fabric guards failure /path/to/project --session my-task --idempotency-key failure-1 --incident-id incident-1 --guard command --artifact docs/specs/active/my-task/evidence/failure.md --json. Next: follow the returned retry, block or escalation.")
    guard_failure.add_argument("target", type=Path)
    guard_failure.add_argument("--session", required=True)
    guard_failure.add_argument("--thread-id", help="Current Socrates chat ID; required on a dual binding")
    guard_failure.add_argument("--idempotency-key", required=True)
    guard_failure.add_argument("--incident-id", required=True, help="Stable id for one retry lineage")
    guard_failure.add_argument("--guard", required=True)
    guard_failure.add_argument("--artifact", required=True, help="Safe project-relative evidence artifact reference")
    guard_failure.add_argument("--home", type=Path, default=default_fabric_home())
    guard_failure.add_argument("--json", action="store_true")
    socrates = sub.add_parser("socrates", help="Run one task-local Socrates lifecycle transition")
    socrates_sub = socrates.add_subparsers(dest="socrates_command", required=True)
    socrates_step = socrates_sub.add_parser("step", help="Advance one declared checklist step")
    socrates_step.add_argument("target", type=Path)
    socrates_step.add_argument("--session", required=True)
    socrates_step.add_argument("--thread-id", help="Current Socrates chat ID; required on a dual binding")
    socrates_step.add_argument("--step", required=True)
    socrates_step.add_argument("--status", required=True, choices=("in-progress", "done", "skipped"))
    socrates_step.add_argument("--closure-artifact", help="Existing project-relative evidence required for done or skipped")
    socrates_step.add_argument("--closure-reason", help="Non-secret reason required for done or skipped")
    socrates_step.add_argument("--home", type=Path, default=default_fabric_home())
    socrates_step.add_argument("--json", action="store_true")
    socrates_claim = socrates_sub.add_parser("claim", help="Bind and activate one separate Socrates chat for a prepared task")
    socrates_claim.add_argument("target", type=Path)
    socrates_claim.add_argument("--session", required=True)
    socrates_claim.add_argument("--thread-id", required=True)
    socrates_claim.add_argument("--client", choices=("codex", "copilot", "claude"))
    socrates_claim.add_argument("--home", type=Path, default=default_fabric_home())
    socrates_claim.add_argument("--json", action="store_true")
    phase = socrates_sub.add_parser("phase", help="Drive or inspect one scoped Socrates delivery phase")
    phase.add_argument("target", type=Path)
    phase.add_argument("operation", choices=("enroll", "authority-preview", "authority-attest", "authority-revoke",
                                             "report", "coordinate"))
    phase.add_argument("--session", required=True)
    phase.add_argument("--thread-id", required=True)
    phase.add_argument("--client", required=True, choices=("codex", "copilot", "claude"))
    phase.add_argument("--data", default="{}", help="Phase, enrollment or decision JSON")
    phase.add_argument("--home", type=Path, default=default_fabric_home())
    phase.add_argument("--json", action="store_true")
    handoff = socrates_sub.add_parser("transfer", help="Preview or confirm transfer to a fresh Socrates chat")
    handoff.add_argument("target", type=Path)
    handoff.add_argument("--session", required=True)
    handoff.add_argument("--from-thread-id", required=True)
    handoff.add_argument("--to-thread-id", required=True)
    handoff.add_argument("--to-client", required=True, choices=("codex", "copilot"))
    handoff.add_argument("--apply", action="store_true", help="Apply with an exact chat decision or interactive owner confirmation")
    handoff.add_argument("--reviewed-preview-sha256")
    handoff.add_argument("--previewed-at", type=int, help="Copy previewed_at from the exact transfer preview")
    handoff.add_argument("--decision", choices=("approve", "deny"))
    handoff.add_argument("--decision-reference", help="Actual unique chat/message reference for the explicit decision")
    handoff.add_argument("--source-client-verification", help="For an unset legacy source client, JSON object with verified client and exact evidence reference")
    handoff.add_argument("--source-quiescent", action="store_true", help="Attest work stopped, in-flight actions reconciled and restart prevented through transfer")
    handoff.add_argument("--destination-verified", action="store_true", help="Attest the destination ID was verified in a real fresh visible session")
    handoff.add_argument("--home", type=Path, default=default_fabric_home())
    handoff.add_argument("--json", action="store_true")
    for command, help_text, argument in (
        ("submit-request", "Queue a typed delegation request", "--request"),
        ("dispatch-request", "Mark a queued delegation as dispatched", "--key"),
        ("acknowledge-result", "Persist a result from the specialist outbox", "--key"),
    ):
        delegation = socrates_sub.add_parser(command, help=help_text)
        delegation.add_argument("target", type=Path)
        delegation.add_argument("--session", required=True)
        delegation.add_argument("--thread-id", required=True)
        delegation.add_argument(argument, required=True)
        if command == "dispatch-request":
            delegation.add_argument("--delivery-attempt", help="Required reservation for enrolled dev/review handoffs")
        delegation.add_argument("--home", type=Path, default=default_fabric_home())
        delegation.add_argument("--json", action="store_true")
    socrates_mvp = socrates_sub.add_parser("approve-mvp", help="Preview or attest an explicit MVP owner decision before New Product planning")
    socrates_mvp.add_argument("target", type=Path)
    socrates_mvp.add_argument("--session", required=True)
    socrates_mvp.add_argument("--preview", action="store_true", help="Read the authoritative structured MVP scope and canonical digest without recording approval")
    socrates_mvp.add_argument("--thread-id", help="Required for approval writes; must match this task's claimed Socrates thread id")
    socrates_mvp.add_argument("--reviewed-scope-sha256", help="Exact canonical scope_sha256 from --preview; spec metadata is informational only")
    socrates_mvp.add_argument("--chat-reference", help="Source of the explicit owner decision; agent-attested, not authenticated identity")
    socrates_mvp.add_argument("--artifact", help="Existing decision evidence inside this task's evidence directory")
    socrates_mvp.add_argument("--home", type=Path, default=default_fabric_home())
    socrates_mvp.add_argument("--json", action="store_true")
    socrates_diagnose = socrates_sub.add_parser("diagnose", help="Read the task state, stop reason and recommended next action", description="Read a bound project's durable task and Guard state. It does not retry, resolve or change anything.", epilog="Example: ai-agent-fabric socrates diagnose /path/to/project --session my-task --json. Follow the returned recommended action.")
    socrates_diagnose.add_argument("target", type=Path)
    socrates_diagnose.add_argument("--session", required=True)
    socrates_diagnose.add_argument("--home", type=Path, default=default_fabric_home())
    socrates_diagnose.add_argument("--json", action="store_true")
    socrates_resolve_guard = socrates_sub.add_parser("resolve-guard", help="Record owner direction resolving one blocked or escalated Guard")
    socrates_resolve_guard.add_argument("target", type=Path)
    socrates_resolve_guard.add_argument("--session", required=True)
    socrates_resolve_guard.add_argument("--thread-id", help="Current Socrates chat ID; required on a dual binding")
    socrates_resolve_guard.add_argument("--failure-key", required=True)
    socrates_resolve_guard.add_argument("--artifact", required=True, help="Existing project-relative evidence for the resolved cause")
    socrates_resolve_guard.add_argument("--owner-direction", required=True, help="Auditable, non-secret owner direction")
    socrates_resolve_guard.add_argument("--home", type=Path, default=default_fabric_home())
    socrates_resolve_guard.add_argument("--json", action="store_true")
    retry_success = socrates_sub.add_parser("guard-retry-success", help="Record an evidenced successful retry for one active Guard incident")
    retry_success.add_argument("target", type=Path)
    for flag in ("session", "thread-id", "idempotency-key", "guard", "incident-id", "failure-key", "artifact"):
        retry_success.add_argument("--" + flag, required=True)
    retry_success.add_argument("--home", type=Path, default=default_fabric_home())
    retry_success.add_argument("--json", action="store_true")
    retry_abandon = socrates_sub.add_parser("guard-retry-abandon", help="Attest an incident decision or abandon one retry")
    retry_abandon.add_argument("target", type=Path)
    retry_abandon.add_argument("action", choices=("grant", "decision", "revoke", "apply"))
    retry_abandon.add_argument("--request", required=True, help="JSON object with action-specific incident and evidence fields")
    retry_abandon.add_argument("--home", type=Path, default=default_fabric_home())
    retry_abandon.add_argument("--json", action="store_true")
    socrates_archive = socrates_sub.add_parser("archive", help="Move one completed task package to the recoverable archive")
    socrates_archive.add_argument("target", type=Path)
    socrates_archive.add_argument("--session", required=True)
    socrates_archive.add_argument("--thread-id", help="Current Socrates chat ID; required on a dual binding")
    socrates_archive.add_argument("--reason", required=True)
    socrates_archive.add_argument("--home", type=Path, default=default_fabric_home())
    socrates_archive.add_argument("--json", action="store_true")
    from .harness import RETROSPECTIVE_SIGNAL_CATEGORIES

    socrates_signal = socrates_sub.add_parser("signal", help="Record one Socrates-owned Harness signal")
    socrates_signal.add_argument("target", type=Path)
    socrates_signal.add_argument("--category", required=True, choices=sorted(RETROSPECTIVE_SIGNAL_CATEGORIES))
    socrates_signal.add_argument("--task-id")
    socrates_signal.add_argument("--thread-id", help="Current Socrates chat ID for a task-local signal")
    socrates_signal.add_argument("--artifact", help="Optional safe project-relative evidence artifact reference")
    socrates_signal.add_argument("--home", type=Path, default=default_fabric_home())
    socrates_signal.add_argument("--json", action="store_true")
    secret = sub.add_parser("secret", help="Use the selected release's hidden terminal prompt for a project-local secret")
    secret_sub = secret.add_subparsers(dest="secret_command", required=True)
    secret_prompt = secret_sub.add_parser("prompt", help="Store one secret through a hidden Bash prompt")
    secret_prompt.add_argument("target", type=Path)
    secret_prompt.add_argument("--destination", required=True, help="Profile-allowed project-relative destination; never a secret value")
    secret_prompt.add_argument("--label", required=True, help="Non-secret prompt label")
    secret_prompt.add_argument("--home", type=Path, default=default_fabric_home())
    secret_prompt.add_argument("--preview", action="store_true")
    secret_prompt.add_argument("--json", action="store_true")
    spec = sub.add_parser("spec", help="Create and validate project-local task packages")
    spec_sub = spec.add_subparsers(dest="spec_command", required=True)
    spec_create = spec_sub.add_parser("create")
    spec_create.add_argument("target", type=Path)
    spec_create.add_argument("--type", dest="work_class", required=True, choices=("small-bug", "planned"))
    spec_create.add_argument("--title", required=True)
    spec_create.add_argument("--id")
    spec_create.add_argument("--home", type=Path, default=default_fabric_home())
    spec_validate = spec_sub.add_parser("validate")
    spec_validate.add_argument("target", type=Path)
    spec_validate.add_argument("task_id")
    spec_recover = spec_sub.add_parser("recover-metadata", help="Preview or apply evidence-based recovery of a missing task.json")
    spec_recover.add_argument("target", type=Path)
    spec_recover.add_argument("task_id")
    spec_recover.add_argument("--home", type=Path, default=default_fabric_home())
    spec_recover.add_argument("--owner-values", help="JSON object supplying values only where evidence is unknown")
    spec_recover.add_argument("--apply", action="store_true")
    spec_recover.add_argument("--reviewed-preview-sha256")
    spec_recover.add_argument("--json", action="store_true")
    spec_readiness = spec_sub.add_parser("readiness", help="Read whether a task package satisfies its implementation gate")
    spec_readiness.add_argument("target", type=Path)
    spec_readiness.add_argument("task_id")
    spec_readiness.add_argument("--json", action="store_true")
    spec_approve = spec_sub.add_parser("approve", help="Record an interactive human approval for the current Kepler-reviewed package", description="Requires a bound project and a current Kepler advice verdict. --preview is read-only; without it a human terminal confirmation records approval for the shown digests.", epilog="Example: ai-agent-fabric spec approve /path/to/project my-task --preview --json. Next: present the reviewed package and record the owner's decision.")
    spec_approve.add_argument("target", type=Path)
    spec_approve.add_argument("task_id")
    spec_approve.add_argument("--home", type=Path, default=default_fabric_home())
    spec_approve.add_argument("--preview", action="store_true")
    spec_approve.add_argument("--json", action="store_true")
    spec_chat = spec_sub.add_parser("attest-chat-approval", help="Record the agent's assertion of a specific owner chat decision", description="Requires an explicit owner decision after presenting the exact reviewed package. Records a 24-hour agent assertion, not authenticated owner identity or terminal input.", epilog="Example: ai-agent-fabric spec attest-chat-approval /path/to/project my-task --reviewed-kepler-sha256 <digest> --chat-reference <reference>. Next: recheck spec readiness.")
    spec_chat.add_argument("target", type=Path)
    spec_chat.add_argument("task_id")
    spec_chat.add_argument("--reviewed-kepler-sha256", required=True)
    spec_chat.add_argument("--chat-reference", required=True)
    spec_chat.add_argument("--home", type=Path, default=default_fabric_home())
    for name in ("delegation-preview", "attest-root-delegation", "revoke-root-delegation", "attest-root-approval"):
        command = spec_sub.add_parser(name, help="Inspect or record a task-scoped, agent-attested Root delegation")
        command.add_argument("target", type=Path)
        command.add_argument("task_id")
        command.add_argument("--home", type=Path, default=default_fabric_home())
        command.add_argument("--json", action="store_true")
        if name in {"attest-root-delegation", "revoke-root-delegation"}:
            command.add_argument("--owner-chat-reference", required=True)
        if name in {"attest-root-delegation", "attest-root-approval"}:
            command.add_argument("--root-chat-reference", required=True)
        if name in {"revoke-root-delegation", "attest-root-approval"}:
            command.add_argument("--grant-id", required=True)
        if name == "attest-root-approval":
            command.add_argument("--grant-sha256", required=True)
            command.add_argument("--reviewed-kepler-sha256", required=True)
    spec_archive = spec_sub.add_parser("archive")
    spec_archive.add_argument("target", type=Path)
    spec_archive.add_argument("task_id")
    spec_archive.add_argument("--reason", required=True)
    spec_archive.add_argument("--home", type=Path, default=default_fabric_home())
    bootstrap = sub.add_parser("bootstrap", help="Inspect or explicitly install host prerequisites")
    bootstrap_sub = bootstrap.add_subparsers(dest="bootstrap_target", required=True)
    bootstrap_bash = bootstrap_sub.add_parser("bash", help="Prepare Bash for Fabric workflows")
    bootstrap_bash.add_argument("--install", action="store_true")
    bootstrap_bash.add_argument("--json", action="store_true")
    harness = sub.add_parser("harness", help="Use project-local trace and recovery helpers")
    harness_sub = harness.add_subparsers(dest="harness_command", required=True)
    harness_resume = harness_sub.add_parser("resume")
    harness_resume.add_argument("target", type=Path)
    harness_resume.add_argument("task_id")
    harness_resume.add_argument("--json", action="store_true")
    harness_checkpoint = harness_sub.add_parser("checkpoint", help="Validate a shared Fabric gate and append its local checkpoint", description="Requires a bound project and task session. Validates the evidence labels declared by the pinned release and appends an identifier-only trace; labels are not proof that work occurred.", epilog="Example: ai-agent-fabric harness checkpoint /path/to/project --session my-task --gate intake --evidence '[\"task-classification\",\"task-state\"]' --json. Next: inspect the checkpoint or recorded failure.")
    harness_checkpoint.add_argument("target", type=Path)
    harness_checkpoint.add_argument("--gate", required=True)
    harness_checkpoint.add_argument("--evidence", required=True, help="JSON list of evidence names, never secret values")
    harness_checkpoint.add_argument("--session", required=True, help="Task-local Socrates session that owns this gate")
    harness_checkpoint.add_argument("--thread-id", help="Current Socrates chat ID; required on a dual binding")
    harness_checkpoint.add_argument("--failure-id", help="Stable idempotency key required if the checkpoint fails")
    harness_checkpoint.add_argument("--failure-artifact", help="Existing evidence artifact required if the checkpoint fails")
    harness_checkpoint.add_argument("--home", type=Path, default=default_fabric_home())
    harness_checkpoint.add_argument("--json", action="store_true")
    harness_health = harness_sub.add_parser("health")
    harness_health.add_argument("target", type=Path)
    harness_health.add_argument("--home", type=Path, default=default_fabric_home())
    harness_health.add_argument("--json", action="store_true")
    harness_retro_input = harness_sub.add_parser("retrospective-input", help="Read local Harness signals since the last approved retrospective")
    harness_retro_input.add_argument("target", type=Path)
    harness_retro_input.add_argument("--home", type=Path, default=default_fabric_home())
    harness_retro_input.add_argument("--json", action="store_true")
    harness_review = harness_sub.add_parser("review", help="Read the bounded Harness retrospective input for Kepler and human review")
    harness_review.add_argument("target", type=Path)
    harness_review.add_argument("--home", type=Path, default=default_fabric_home())
    harness_review.add_argument("--json", action="store_true")
    harness_maintenance = harness_sub.add_parser("maintenance-preview", help="Inspect a maintenance candidate against the project policy without changing files", description="Requires a bound project, enabled maintenance capability, enabled local policy and a currently approved task. Reads the project-local candidate; executes no commands and applies no changes.", epilog="Example: ai-agent-fabric harness maintenance-preview /path/to/project --task-id my-task --candidate docs/specs/active/my-task/candidate.json --json. Next: inspect the result and evidence; preview is not approval to apply.")
    harness_maintenance.add_argument("target", type=Path)
    harness_maintenance.add_argument("--task-id", required=True)
    harness_maintenance.add_argument("--candidate", type=Path, required=True, help="Project-local JSON candidate")
    harness_maintenance.add_argument("--home", type=Path, default=default_fabric_home())
    harness_maintenance.add_argument("--json", action="store_true")
    harness_digest = harness_sub.add_parser("maintenance-digest", help="Compute a project-local candidate digest without approving it", description="Reads a project-local JSON candidate without requiring task approval. Returns a canonical digest only; it grants no authority and performs no mutation.", epilog="Example: ai-agent-fabric harness maintenance-digest /path/to/project --candidate docs/specs/active/my-task/candidate.json --json. Next: include the digest in the scoped task for review and owner decision.")
    harness_digest.add_argument("target", type=Path)
    harness_digest.add_argument("--candidate", type=Path, required=True)
    harness_digest.add_argument("--home", type=Path, default=default_fabric_home())
    harness_digest.add_argument("--json", action="store_true")
    harness_apply = harness_sub.add_parser("maintenance-apply", help="Apply one approved maintenance text edit after conflict checks", description="Requires a bound project, enabled policy, current approved task and a candidate digest in its approved specification. Applies one existing project-local text file after a preimage check; executes no commands or delivery. Concurrent-write checks are not atomic compare-and-swap.", epilog="Preview the candidate first. On conflict, preserve the target and agree on a resolution.")
    harness_apply.add_argument("--thread-id", help="Current Socrates chat ID; required on a dual binding")
    harness_apply.add_argument("target", type=Path)
    harness_apply.add_argument("--task-id", required=True)
    harness_apply.add_argument("--candidate", type=Path, required=True)
    harness_apply.add_argument("--home", type=Path, default=default_fabric_home())
    harness_apply.add_argument("--json", action="store_true")
    harness_inspect = harness_sub.add_parser("maintenance-inspect", help="Inspect a journaled maintenance operation without changing it", description="Requires a bound project and a candidate digest. Compares the current target and saved preimage with the local journal; it never restores, retries or writes.", epilog="Example: ai-agent-fabric harness maintenance-inspect /path/to/project --candidate-sha256 <digest> --json. Preserve a conflicting file and agree on a resolution.")
    harness_inspect.add_argument("target", type=Path)
    harness_inspect.add_argument("--candidate-sha256", required=True)
    harness_inspect.add_argument("--home", type=Path, default=default_fabric_home())
    harness_inspect.add_argument("--json", action="store_true")
    harness_retro_close = harness_sub.add_parser("close-retrospective", help="Advance the project Harness cursor after Kepler and human approval")
    harness_retro_close.add_argument("target", type=Path)
    harness_retro_close.add_argument("--report-artifact", required=True, help="Safe project-relative retrospective report path")
    harness_retro_close.add_argument("--kepler-verdict-artifact", required=True, help="Safe project-relative Kepler verdict path")
    harness_retro_close.add_argument("--human-decision-artifact", required=True, help="Safe project-relative approved human decision path")
    harness_retro_close.add_argument("--snapshot-start-offset", type=int, required=True, help="Unchanged snapshot start_offset returned by retrospective-input")
    harness_retro_close.add_argument("--watermark", type=int, required=True, help="Unchanged byte watermark returned by retrospective-input")
    harness_retro_close.add_argument("--snapshot-digest", required=True, help="Unchanged snapshot SHA-256 returned by retrospective-input")
    harness_retro_close.add_argument("--reviewer", required=True, choices=("opponent",))
    harness_retro_close.add_argument("--human-approved", action="store_true")
    harness_retro_close.add_argument("--home", type=Path, default=default_fabric_home())
    harness_retro_close.add_argument("--json", action="store_true")
    distribution = sub.add_parser("distribution", help="Manage versioned user-level Fabric releases and project bindings")
    distribution_sub = distribution.add_subparsers(dest="distribution_command", required=True)
    distribution_home = distribution_sub.add_parser("home", help="Show the default Fabric installation home")
    distribution_home.add_argument("--json", action="store_true")
    distribution_adapter = distribution_sub.add_parser("adapter-manifest", help="Show a client adapter contract")
    distribution_adapter.add_argument("client", choices=("codex", "copilot", "claude"))
    distribution_adapter.add_argument("--json", action="store_true")
    distribution_install = distribution_sub.add_parser("install-release", help="Install a new immutable Fabric release", description="Requires a valid source checkout and an unused release version. --preview lists proposed global writes; without it the versioned installer writes the release and installation metadata.", epilog="Example: ai-agent-fabric distribution install-release /path/to/source --preview. Next: inspect the preview before installation.")
    distribution_install.add_argument("source", type=Path)
    distribution_install.add_argument("--home", type=Path)
    distribution_install.add_argument("--version")
    distribution_install.add_argument("--preview", action="store_true")
    distribution_install.add_argument("--json", action="store_true", help="Print the preview or installed paths as JSON")
    distribution_install.add_argument("--expected-source-sha256", help="Source digest from preview; required for cross-version installation")
    distribution_bind = distribution_sub.add_parser("bind-project", help="Bind a project to an installed Fabric release")
    distribution_bind.add_argument("target", type=Path)
    distribution_bind.add_argument("--release", required=True)
    distribution_bind.add_argument("--client", required=True, choices=("codex", "copilot", "claude"))
    distribution_bind.add_argument("--home", type=Path)
    distribution_bind.add_argument("--preview", action="store_true")
    distribution_update = distribution_sub.add_parser("update-project", help="Move one project binding to another installed release", description="Requires a bound project and a compatible installed release. --preview reports binding, memory migration and policy disposition without writing; applying journals the update and backs up the binding.", epilog="Example: ai-agent-fabric distribution update-project /path/to/project --release 1.0.0 --preview. Next: review the preview and preserve project-owned configuration.")
    distribution_update.add_argument("target", type=Path)
    distribution_update.add_argument("--release", required=True)
    distribution_update.add_argument("--home", type=Path)
    distribution_update.add_argument("--preview", action="store_true")
    distribution_repair_update = distribution_sub.add_parser("repair-project-update", help="Explicitly finish an interrupted project update from its recovery journal")
    distribution_repair_update.add_argument("target", type=Path)
    distribution_repair_update.add_argument("--home", type=Path)
    distribution_repair_update.add_argument("--preview", action="store_true")
    distribution_project_rollback = distribution_sub.add_parser("rollback-project", help="Restore the most recent project binding backup")
    distribution_project_rollback.add_argument("target", type=Path)
    distribution_project_rollback.add_argument("--home", type=Path)
    distribution_project_rollback.add_argument("--preview", action="store_true")
    distribution_enable = distribution_sub.add_parser("enable-client", help="Connect a user-level client entry point to the active release")
    distribution_enable.add_argument("client", choices=("codex", "copilot", "claude"))
    distribution_enable.add_argument("--home", type=Path, default=default_fabric_home())
    distribution_enable.add_argument("--method", choices=("symlink", "import", "wrapper", "managed-block"))
    distribution_enable.add_argument("--elevate", action="store_true", help="On Windows, permit a UAC request only for the selected symlink delivery")
    distribution_enable.add_argument("--preview", action="store_true")
    distribution_rollback = distribution_sub.add_parser("rollback-client", help="Restore the prior installer-owned client artifact")
    distribution_rollback.add_argument("client", choices=("codex", "copilot", "claude"))
    distribution_rollback.add_argument("--home", type=Path, default=default_fabric_home())
    distribution_rollback.add_argument("--elevate", action="store_true", help="On Windows, permit a UAC request only when rollback restores a symlink")
    distribution_rollback.add_argument("--preview", action="store_true")
    distribution_uninstall = distribution_sub.add_parser("uninstall-client", help="Remove an installer-owned client artifact")
    distribution_uninstall.add_argument("client", choices=("codex", "copilot", "claude"))
    distribution_uninstall.add_argument("--home", type=Path, default=default_fabric_home())
    distribution_uninstall.add_argument("--preview", action="store_true")
    distribution_codex_skills = distribution_sub.add_parser("enable-codex-skills", help="Install Fabric-owned user-scoped Codex skill links")
    distribution_codex_skills.add_argument("--home", type=Path, default=default_fabric_home())
    distribution_codex_skills.add_argument("--elevate", action="store_true", help="On Windows, permit UAC only if native skill links require it")
    distribution_codex_skills.add_argument("--preview", action="store_true")
    distribution_disable_codex_skills = distribution_sub.add_parser("disable-codex-skills", help="Remove Fabric-owned legacy direct Codex skill links")
    distribution_disable_codex_skills.add_argument("--home", type=Path, default=default_fabric_home())
    project = sub.add_parser("project", help="Initialize and manage project-owned Fabric overlays")
    project_sub = project.add_subparsers(dest="project_command", required=True)
    project_install = project_sub.add_parser("install", help="Install an isolated project runtime without client activation")
    project_install.add_argument("target")
    project_install.add_argument("--source", required=True)
    project_install.add_argument("--client", required=True, choices=("codex", "copilot"))
    project_install.add_argument("--also-client", choices=("codex", "copilot"))
    project_install_mode = project_install.add_mutually_exclusive_group(required=True)
    project_install_mode.add_argument("--preview", action="store_true")
    project_install_mode.add_argument("--apply", action="store_true")
    project_install.add_argument("--expected-preview-sha256")
    project_install.add_argument("--json", action="store_true")
    project_update = project_sub.add_parser("update", help="Preview or update from official stable or explicit trusted source")
    project_update.add_argument("target")
    project_update.add_argument("--source")
    update_mode = project_update.add_mutually_exclusive_group()
    update_mode.add_argument("--preview", action="store_true")
    update_mode.add_argument("--apply", action="store_true")
    project_update.add_argument("--expected-preview-sha256")
    project_update.add_argument("--offline-confirmed", action="store_true")
    project_update.add_argument("--json", action="store_true")
    project_update_many = project_sub.add_parser("update-many", help="Review and coordinate project-only updates")
    project_update_many.add_argument("targets", nargs="+")
    project_update_many.add_argument("--source", required=True)
    many_mode = project_update_many.add_mutually_exclusive_group(required=True)
    many_mode.add_argument("--preview", action="store_true")
    many_mode.add_argument("--apply", action="store_true")
    project_update_many.add_argument("--offline-confirmed", action="store_true", help="Assert a maintained offline window covering every affected worktree")
    project_update_many.add_argument("--json", action="store_true")
    project_recover = project_sub.add_parser("recover", help="Preview or recover a pending project-only update")
    project_recover.add_argument("target")
    project_recover.add_argument("--source")
    recovery_mode = project_recover.add_mutually_exclusive_group(required=True)
    recovery_mode.add_argument("--preview", action="store_true")
    recovery_mode.add_argument("--repair", action="store_true")
    recovery_mode.add_argument("--rollback", action="store_true")
    project_recover.add_argument("--expected-preview-sha256")
    project_recover.add_argument("--offline-confirmed", action="store_true")
    project_recover.add_argument("--json", action="store_true")
    codex_migrate = project_sub.add_parser("codex-migrate", help="Preview or migrate a verified legacy Codex adapter")
    codex_migrate.add_argument("target")
    codex_migrate_mode = codex_migrate.add_mutually_exclusive_group(required=True)
    codex_migrate_mode.add_argument("--preview", action="store_true")
    codex_migrate_mode.add_argument("--apply", action="store_true")
    codex_migrate.add_argument("--expected-preview-sha256")
    codex_migrate.add_argument("--offline-confirmed", action="store_true")
    codex_migrate.add_argument("--json", action="store_true")
    codex_migration_recover = project_sub.add_parser("codex-migration-recover", help="Recover or roll back an interrupted Codex migration")
    codex_migration_recover.add_argument("target")
    codex_migration_mode = codex_migration_recover.add_mutually_exclusive_group(required=True)
    codex_migration_mode.add_argument("--preview", action="store_true")
    codex_migration_mode.add_argument("--repair", action="store_true")
    codex_migration_mode.add_argument("--rollback", action="store_true")
    codex_migration_recover.add_argument("--expected-preview-sha256")
    codex_migration_recover.add_argument("--offline-confirmed", action="store_true")
    codex_migration_recover.add_argument("--json", action="store_true")
    git_cleanup = project_sub.add_parser("git-cleanup", help="Preview or apply local Git exclusions for an existing project installation")
    git_cleanup.add_argument("target")
    git_cleanup_mode = git_cleanup.add_mutually_exclusive_group(required=True)
    git_cleanup_mode.add_argument("--preview", action="store_true")
    git_cleanup_mode.add_argument("--apply", action="store_true")
    git_cleanup.add_argument("--expected-preview-sha256")
    git_cleanup.add_argument("--json", action="store_true")
    project_codex_install = project_sub.add_parser("codex-install", help="Preview or install project-local Codex links; Desktop support remains unverified")
    project_codex_install.add_argument("target")
    project_codex_mode = project_codex_install.add_mutually_exclusive_group(required=True)
    project_codex_mode.add_argument("--preview", action="store_true")
    project_codex_mode.add_argument("--apply", action="store_true")
    project_codex_install.add_argument("--expected-preview-sha256")
    project_codex_install.add_argument("--json", action="store_true")
    project_codex_uninstall = project_sub.add_parser("codex-uninstall", help="Preview or remove the owned project-local Codex adapter")
    project_codex_uninstall.add_argument("target")
    project_codex_uninstall_mode = project_codex_uninstall.add_mutually_exclusive_group(required=True)
    project_codex_uninstall_mode.add_argument("--preview", action="store_true")
    project_codex_uninstall_mode.add_argument("--apply", action="store_true")
    project_codex_uninstall.add_argument("--expected-preview-sha256")
    project_codex_uninstall.add_argument("--json", action="store_true")
    project_codex_recover = project_sub.add_parser("codex-recover", help="Preview or resume an interrupted Codex adapter operation")
    project_codex_recover.add_argument("target")
    project_codex_recover_mode = project_codex_recover.add_mutually_exclusive_group(required=True)
    project_codex_recover_mode.add_argument("--preview", action="store_true")
    project_codex_recover_mode.add_argument("--apply", action="store_true")
    project_codex_recover.add_argument("--expected-preview-sha256")
    project_codex_recover.add_argument("--json", action="store_true")
    project_codex_status = project_sub.add_parser("codex-status", help="Observe owned local Codex links without claiming app discovery")
    project_codex_status.add_argument("target")
    project_codex_status.add_argument("--json", action="store_true")
    project_copilot_install = project_sub.add_parser("copilot-install", help="Preview or install project-local Copilot agents and bind Copilot")
    project_copilot_install.add_argument("target", type=Path)
    copilot_install_mode = project_copilot_install.add_mutually_exclusive_group(required=True)
    copilot_install_mode.add_argument("--preview", action="store_true")
    copilot_install_mode.add_argument("--apply", action="store_true")
    project_copilot_install.add_argument("--expected-preview-sha256")
    project_copilot_install.add_argument("--json", action="store_true")
    project_status_command = project_sub.add_parser("status", help="Inspect Fabric state in a project without writing")
    project_status_command.add_argument("target", type=Path)
    project_status_command.add_argument("--home", type=Path, default=default_fabric_home())
    project_status_command.add_argument("--json", action="store_true")
    project_context_command = project_sub.add_parser("context", help="Show read-only pinned release and project-contract paths for a bound project")
    project_context_command.add_argument("target", type=Path)
    project_context_command.add_argument("--client", help="Select a client already bound to the project")
    project_context_command.add_argument("--home", type=Path, default=default_fabric_home())
    project_context_command.add_argument("--json", action="store_true")
    agent_context_command = project_sub.add_parser("agent-context", help="Read common and one role's project overlay instructions")
    agent_context_command.add_argument("target", type=Path)
    agent_context_command.add_argument("--role", required=True)
    agent_context_command.add_argument("--client", help="Select a client already bound to the project")
    agent_context_command.add_argument("--home", type=Path, default=default_fabric_home())
    agent_context_command.add_argument("--json", action="store_true")
    project_data_command = project_sub.add_parser("data", help="Read the versioned project data snapshot")
    project_data_command.add_argument("target", type=Path)
    project_data_command.add_argument("--home", type=Path, default=default_fabric_home())
    project_data_command.add_argument("--json", action="store_true")
    project_task_export = project_sub.add_parser("export-tasks", help="Explicitly collect a project-local task snapshot; may briefly delay SQLite writers")
    project_task_export.add_argument("target", type=Path)
    project_task_export.add_argument("--home", type=Path, default=default_fabric_home())
    project_task_export.add_argument("--json", action="store_true")
    project_center = project_sub.add_parser("command-center", help="Open the local read-only Command Center")
    project_center.add_argument("target", type=Path)
    project_center.add_argument("--home", type=Path, default=default_fabric_home())
    project_tools_command = project_sub.add_parser("tools", help="List shared Fabric tools and declared project commands")
    project_tools_command.add_argument("target", type=Path)
    project_tools_command.add_argument("--home", type=Path, default=default_fabric_home())
    project_tools_command.add_argument("--json", action="store_true")
    project_command_preview = project_sub.add_parser("command-preview", help="Resolve one declared project command after host capability checks")
    project_command_preview.add_argument("target", type=Path)
    project_command_preview.add_argument("name")
    project_command_preview.add_argument("--home", type=Path, default=default_fabric_home())
    project_command_preview.add_argument("--json", action="store_true")
    project_journal_parser = project_sub.add_parser("journal", help="Read completed task journal entries")
    project_journal_parser.add_argument("target", type=Path)
    project_journal_parser.add_argument("--home", type=Path, default=default_fabric_home())
    project_journal_parser.add_argument("--json", action="store_true")
    project_notes = project_sub.add_parser("release-notes", help="Create one local What's New file for explicitly selected tasks")
    project_notes.add_argument("target", type=Path)
    project_notes.add_argument("--version", required=True)
    project_notes.add_argument("--task", action="append", required=True, dest="task_ids")
    project_notes.add_argument("--home", type=Path, default=default_fabric_home())
    project_notes.add_argument("--json", action="store_true")
    project_init = project_sub.add_parser("init", help="Bind a fresh or cloned project to the active Fabric release", description="Requires an installed release and a selected client. --preview lists project-local writes; applying creates a binding and project state without replacing existing user-owned instructions.", epilog="Example: ai-agent-fabric project init /path/to/project --client codex --preview. Next: inspect the preview before binding.")
    project_init.add_argument("target", type=Path)
    project_init.add_argument("--client", required=True, choices=("codex", "copilot", "claude"))
    project_init.add_argument("--release")
    project_init.add_argument("--home", type=Path, default=default_fabric_home())
    project_init.add_argument("--preview", action="store_true")
    project_init.add_argument("--require-empty", action="store_true", help="Require an existing empty local folder before preview or binding")
    args = parser.parse_args()
    if args.command == "launch":
        args.target = project_runtime if project_runtime is not None else Path.cwd()

    def task_writer_thread(*, task_local: bool = True) -> str | None:
        binding = require_bound_project(args.target, args.home)
        if task_local and len(binding["clients"]) > 1 and not args.thread_id:
            parser.error("--thread-id is required for a task write in a multi-client project")
        return args.thread_id

    if project_runtime is not None:
        try:
            restrict_runtime_command(args, project_runtime)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    if args.command == "publish":
        from .official_publish import installed_runtime, publish
        try:
            if project_bootstrap or (not installed_dispatch and project_runtime is None):
                raise ValueError("Publish requires the verified installed dispatcher or official pinned project launcher")
            runtime = installed_runtime(__file__)
            result = publish(Path.cwd(), project_runtime, runtime, reconcile_only=args.reconcile_only,
                             prior_outcome=args.prior_outcome,
                             emit=lambda event: print(json.dumps(event), file=sys.stderr, flush=True))
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result["status"] not in ("published", "pre-existing"):
            raise SystemExit(1)
    elif args.command == "detect":
        environment = detect_environment().as_dict()
        print(json.dumps(environment) if args.json else environment)
    elif args.command == "detect-client":
        result = detect_client(args.target).as_dict()
        print(json.dumps(result) if args.json else result)
    elif args.command == "preflight":
        missing = unmet_requirements(load_capabilities(args.target))
        result = {"ready": not missing, "missing": missing}
        print(json.dumps(result) if args.json else result)
    elif args.command == "work":
        require_bound_project(args.target, args.home)
        try:
            result = work_router(args.target, args.selector)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "launch":
        try:
            code = launch_client(args.target, args.client)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        except KeyboardInterrupt:
            raise SystemExit(130) from None
        if code:
            raise SystemExit(128 - code if code < 0 else code)
    elif args.command == "start":
        binding = require_bound_project(args.target, args.home)
        try:
            selection = root_client_selection(binding["clients"], args.request_client, args.client)
        except ValueError as error:
            parser.error(str(error))
        if args.new_product:
            require_new_product_client(args.target)
            if selection.get("selected_client", "codex") != "codex":
                parser.error("New Product requires Codex as the selected client")
        result = start_preview(args.target, args.title, args.work_class, args.id, new_product=args.new_product)
        if selection:
            result["client_selection"] = selection
        if args.apply:
            result["created"] = start_task(args.target, args.title, args.work_class, args.id,
                                           new_product=args.new_product, client_selection=selection)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "restore":
        binding = require_bound_project(args.target, args.home)
        try:
            selection = root_client_selection(binding["clients"], args.request_client, args.client)
            picker = restore_picker(args.target, args.task_id)
            result = (restore_task(args.target, picker["task_id"], client_selection=selection)
                      if picker["route"] == "restore" else picker)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "observe":
        require_bound_project(args.target, args.home)
        if args.follow:
            try:
                for event in follow_observations(args.target, args.task_ids, polls=args.polls, seconds=args.seconds):
                    print(json.dumps(event, ensure_ascii=False) if args.json else event, flush=True)
            except ValueError as error:
                parser.error(str(error))
        else:
            result = observe_tasks(args.target, args.task_ids)
            print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "recover-unicode-package":
        require_bound_project(args.target, args.home)
        result = recover_unicode_package(args.target, args.source, args.id, apply=args.apply)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "memory" and args.memory_command == "init":
        # A release update journals its pending state before invoking the selected
        # release's memory initializer. This narrowly permits that initializer to
        # finish the durable migration; other state-changing commands remain blocked.
        require_bound_project(args.target, args.home, allow_pending_update=True)
        print(initialize(args.target.resolve()))
    elif args.command == "memory" and args.memory_command == "quarantine":
        require_bound_project(args.target, args.home)
        entries = quarantined_results(args.target.resolve())
        print(json.dumps(entries, ensure_ascii=False, indent=2) if args.json else entries)
    elif args.command == "memory" and args.memory_command == "pending-requests":
        require_bound_project(args.target, args.home)
        items = pending_requests(args.target.resolve(), args.session)
        print(json.dumps(items, ensure_ascii=False, indent=2) if args.json else items)
    elif args.command == "memory" and args.memory_command == "pending-results":
        require_bound_project(args.target, args.home)
        items = pending_results(args.target.resolve(), args.session)
        print(json.dumps(items, ensure_ascii=False, indent=2) if args.json else items)
    elif args.command == "memory" and args.memory_command == "submit-result":
        require_bound_project(args.target, args.home)
        result = {"submitted": submit_result(args.target.resolve(), json.loads(args.result))}
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "memory" and args.memory_command == "restore":
        require_bound_project(args.target, args.home)
        snapshot = restore_memory(args.target.resolve(), args.session)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2) if args.json else snapshot)
    elif args.command == "root-chat" and args.root_chat_command == "request":
        binding = require_bound_project(args.target, args.home)
        if args.client not in binding["clients"]:
            parser.error(f"Client is not bound to this project: {args.client}")
        try:
            result = prepare_project_root_route(args.target, args.task_id, args.title, args.client)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "root-chat" and args.root_chat_command == "result":
        try:
            binding = require_bound_project(args.target, args.home)
            host_request = json.loads(args.request)
            host_result = json.loads(args.result)
            if not isinstance(host_request, dict) or host_request.get("client") not in binding["clients"]:
                parser.error("Root host request client is not bound to this project")
            result = process_project_root_host_result(args.target, host_request, host_result)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "guards" and args.guard_command == "failure":
        result = record_guard_failure(
            args.target.resolve(),
            args.session,
            args.idempotency_key,
            args.incident_id,
            args.guard,
            args.artifact,
            args.home,
            thread_id=task_writer_thread(),
        )
        flush_guard_traces(args.target)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "step":
        result = transition_step(
            args.target.resolve(), args.session, args.step, args.status,
            args.closure_artifact, args.closure_reason, thread_id=task_writer_thread(),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "claim":
        binding = require_bound_project(args.target, args.home)
        if len(binding["clients"]) > 1 and args.client is None:
            parser.error("--client is required for a claim in a multi-client project")
        if args.client is not None and args.client not in binding["clients"]:
            parser.error(f"Client is not bound to this project: {args.client}")
        client = args.client if args.client is not None else ("copilot" if binding["client"] == "copilot" else None)
        result = claim_socrates_chat(args.target.resolve(), args.session, args.thread_id, client=client)
        flush_guard_traces(args.target)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "phase":
        try:
            key = (args.target, args.session, args.client, args.thread_id)
            data = json.loads(args.data)
            if args.operation in {"enroll", "authority-preview", "authority-attest", "authority-revoke"}:
                result = delivery_control(*key, args.operation, data, args.home)
            elif args.operation == "coordinate":
                result = coordinate_pending(*key, data, args.home)
            else:
                result = delivery_phase(*key, args.operation, data, args.home)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, RecursionError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "transfer":
        binding = require_bound_project(args.target, args.home)
        if args.to_client not in binding["clients"]:
            parser.error("Socrates transfer destination client is not bound to this project")
        transfer_args = (args.target.resolve(), args.session, args.from_thread_id, args.to_thread_id, args.to_client)
        try:
            source_client_verification = json.loads(args.source_client_verification) if args.source_client_verification else None
            decision_args = {key: getattr(args, key) for key in ("reviewed_preview_sha256", "previewed_at",
                             "decision", "decision_reference", "source_quiescent", "destination_verified")}
            if any(value is not None and value is not False for value in decision_args.values()):
                if not args.apply:
                    parser.error("Transfer decision flags require --apply")
                result = transfer_socrates_chat(*transfer_args, source_client_verification=source_client_verification, **decision_args)
            else:
                result = transfer_socrates_chat(*transfer_args, source_client_verification=source_client_verification)
            if args.apply and not result["transferred"]:
                if not sys.stdin.isatty() or not sys.stdout.isatty():
                    parser.error("Socrates transfer --apply requires an interactive owner confirmation")
                print(json.dumps(result, ensure_ascii=False, indent=2))
                prompt = (
                    "Confirm the exact preview only after stopping the old chat, reconciling in-flight actions, "
                    "keeping the old chat quiescent through transfer and verifying the real destination ID. Type yes: "
                )
                if input(prompt).strip() != "yes":
                    parser.error("Socrates transfer was not confirmed")
                result = transfer_socrates_chat(*transfer_args, expected=result,
                                                source_client_verification=source_client_verification)
        except (OSError, ValueError, sqlite3.Error, EOFError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command in {"submit-request", "dispatch-request", "acknowledge-result"}:
        require_bound_project(args.target, args.home)
        project = args.target.resolve()
        if args.socrates_command == "submit-request":
            request = json.loads(args.request)
            if not isinstance(request, dict) or request.get("session_id") != args.session:
                raise ValueError("request does not belong to this Socrates session")
            result = {"submitted": submit_request(project, request, thread_id=args.thread_id)}
        elif args.socrates_command == "dispatch-request":
            result = {"dispatched": mark_request_dispatched(
                project, args.key, session_id=args.session, thread_id=args.thread_id, delivery_attempt=args.delivery_attempt,
            )}
        else:
            result = {"acknowledged": acknowledge_result(
                project, args.key, session_id=args.session, thread_id=args.thread_id,
            )}
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "approve-mvp":
        require_bound_project(args.target, args.home)
        if args.preview:
            result = new_product_mvp_preview(args.target, args.session)
        else:
            if not all((args.thread_id, args.reviewed_scope_sha256, args.chat_reference, args.artifact)):
                parser.error("approve-mvp requires --thread-id, --reviewed-scope-sha256, --chat-reference and --artifact; inspect --preview first")
            result = attest_new_product_mvp_approval(
                args.target.resolve(), args.session, args.reviewed_scope_sha256,
                args.chat_reference, args.artifact, thread_id=args.thread_id,
            )
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "diagnose":
        require_bound_project(args.target, args.home)
        result = diagnose(args.target.resolve(), args.session)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "resolve-guard":
        result = resolve_guard(
            args.target.resolve(), args.session, args.failure_key, args.artifact,
            args.owner_direction, thread_id=task_writer_thread(),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "guard-retry-success":
        require_bound_project(args.target, args.home)
        result = record_guard_retry_success(args.target.resolve(), args.session, args.thread_id,
                                            args.idempotency_key, args.guard, args.incident_id,
                                            args.failure_key, args.artifact)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "guard-retry-abandon":
        require_bound_project(args.target, args.home)
        result = guard_retry_abandon(args.target.resolve(), args.action, json.loads(args.request))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "archive":
        result = archive_completed_task(args.target.resolve(), args.session, args.reason, thread_id=task_writer_thread())
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "socrates" and args.socrates_command == "signal":
        result = record_harness_signal(
            args.target, args.category, args.task_id, args.artifact,
            thread_id=task_writer_thread(task_local=args.task_id is not None),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "secret" and args.secret_command == "prompt":
        preview = secret_entry_preview(args.target, args.destination, args.label, args.home)
        if args.preview:
            print(json.dumps(preview, ensure_ascii=False, indent=2) if args.json else preview)
        else:
            enter_secret(args.target, args.destination, args.label, args.home)
    elif args.command == "spec" and args.spec_command == "create":
        require_bound_project(args.target, args.home)
        print(start_task(args.target, args.title, args.work_class, args.id)["package"])
    elif args.command == "spec" and args.spec_command == "validate":
        errors = validate_task(args.target, args.task_id)
        if errors:
            parser.error("; ".join(errors))
        print("Task package is valid.")
    elif args.command == "spec" and args.spec_command == "recover-metadata":
        try:
            require_bound_project(args.target, args.home)
            try:
                owner_values = json.loads(args.owner_values) if args.owner_values else None
            except json.JSONDecodeError as error:
                raise ValueError(f"Invalid --owner-values JSON: {error.msg}") from error
            result = recover_task_metadata(
                args.target, args.task_id, owner_values=owner_values, apply=args.apply,
                reviewed_preview_sha256=args.reviewed_preview_sha256,
            )
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "spec" and args.spec_command == "readiness":
        result = implementation_readiness(args.target, args.task_id)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "spec" and args.spec_command == "approve":
        require_bound_project(args.target, args.home)
        preview = approval_preview(args.target, args.task_id)
        if args.preview:
            print(json.dumps(preview, ensure_ascii=False, indent=2) if args.json else preview)
        else:
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                parser.error("spec approve requires an interactive terminal; use --preview for read-only inspection")
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            reviewed_sha256 = str(preview["kepler_verdict_sha256"])
            confirmation = input(
                "Approve the exact reviewed package shown above? Type yes: "
            )
            path = approve_planned_task(args.target, args.task_id, confirmation, reviewed_sha256)
            print(path)
    elif args.command == "spec" and args.spec_command == "attest-chat-approval":
        require_bound_project(args.target, args.home)
        print(attest_chat_approval(args.target, args.task_id, args.reviewed_kepler_sha256, args.chat_reference))
    elif args.command == "spec" and args.spec_command in {"delegation-preview", "attest-root-delegation", "revoke-root-delegation", "attest-root-approval"}:
        require_bound_project(args.target, args.home)
        if args.spec_command == "delegation-preview":
            result = delegation_preview(args.target, args.task_id)
        elif args.spec_command == "attest-root-delegation":
            result = attest_root_delegation(args.target, args.task_id, args.owner_chat_reference, args.root_chat_reference)
        elif args.spec_command == "revoke-root-delegation":
            result = revoke_root_delegation(args.target, args.task_id, args.grant_id, args.owner_chat_reference)
        else:
            result = {"approval_path": str(attest_root_approval(args.target, args.task_id, args.reviewed_kepler_sha256, args.grant_id, args.grant_sha256, args.root_chat_reference)), "agent_attested": True}
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "spec" and args.spec_command == "archive":
        binding = require_bound_project(args.target, args.home)
        if len(binding["clients"]) > 1:
            parser.error("Use socrates archive with the current --thread-id in a multi-client project")
        print(archive_task(args.target, args.task_id, args.reason))
    elif args.command == "bootstrap" and args.bootstrap_target == "bash":
        if args.install:
            install_bash()
            print("Bash is available.")
        else:
            plan = asdict(bash_install_plan())
            print(json.dumps(plan) if args.json else plan)
    elif args.command == "harness" and args.harness_command == "resume":
        snapshot = resume_snapshot(args.target, args.task_id)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2) if args.json else snapshot)
    elif args.command == "harness" and args.harness_command == "checkpoint":
        thread_id = task_writer_thread()
        if bool(args.failure_id) != bool(args.failure_artifact):
            parser.error("--failure-id and --failure-artifact must be supplied together")
        try:
            evidence = json.loads(args.evidence)
        except json.JSONDecodeError as error:
            parser.error(f"--evidence must be a JSON list: {error}")
        result = record_checkpoint(
            args.target, args.gate, evidence, args.home,
            session_id=args.session, failure_id=args.failure_id, failure_artifact=args.failure_artifact,
            thread_id=thread_id,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "harness" and args.harness_command == "health":
        report = health_report(args.target, args.home)
        print(json.dumps(report) if args.json else report)
    elif args.command == "harness" and args.harness_command == "retrospective-input":
        require_bound_project(args.target, args.home)
        report = retrospective_input(args.target)
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)
    elif args.command == "harness" and args.harness_command == "review":
        require_bound_project(args.target, args.home)
        report = retrospective_input(args.target)
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)
    elif args.command == "harness" and args.harness_command in {"maintenance-digest", "maintenance-preview", "maintenance-apply"}:
        apply = args.harness_command == "maintenance-apply"
        if apply:
            thread_id = task_writer_thread()
        else:
            require_bound_project(args.target, args.home)
        root = args.target.resolve()
        candidate_path = args.candidate if args.candidate.is_absolute() else root / args.candidate
        try:
            relative_candidate = candidate_path.relative_to(root).as_posix()
            resolved = _safe_path(root, relative_candidate)
            if not resolved.is_file():
                raise ValueError("candidate must be an existing project file")
            candidate = parse_candidate(resolved.read_text(encoding="utf-8"))
            if args.harness_command == "maintenance-digest":
                report = candidate_digest(candidate)
            elif apply:
                with socrates_write_scope(root, args.task_id, thread_id):
                    report = apply_candidate(root, args.task_id, candidate)
            else:
                report = preview_candidate(root, args.task_id, candidate)
        except (OSError, ValueError, PermissionError) as error:
            parser.error(str(error))
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)
    elif args.command == "harness" and args.harness_command == "maintenance-inspect":
        require_bound_project(args.target, args.home)
        try:
            report = inspect_operation(args.target, args.candidate_sha256)
        except (OSError, ValueError, PermissionError) as error:
            parser.error(str(error))
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)
    elif args.command == "harness" and args.harness_command == "close-retrospective":
        require_bound_project(args.target, args.home)
        result = close_retrospective(
            args.target,
            args.report_artifact,
            args.kepler_verdict_artifact,
            args.human_decision_artifact,
            args.snapshot_start_offset,
            args.watermark,
            args.snapshot_digest,
            args.reviewer,
            args.human_approved,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "distribution" and args.distribution_command == "home":
        home = default_fabric_home()
        print(json.dumps({"fabric_home": str(home)}) if args.json else home)
    elif args.command == "distribution" and args.distribution_command == "adapter-manifest":
        manifest = adapter_manifest(args.client)
        print(json.dumps(manifest, ensure_ascii=False, indent=2) if args.json else manifest)
    elif args.command == "distribution" and args.distribution_command == "install-release":
        digest = release_source_digest(args.source)
        paths = release_preview(args.source, args.home, args.version) if args.preview else [install_release(args.source, args.home, args.version, expected_source_sha256=args.expected_source_sha256)]
        if args.preview and release_source_digest(args.source) != digest:
            parser.error("release source changed while preparing preview; inspect it again")
        if args.json:
            print(json.dumps({"paths": [str(path) for path in paths], "source_sha256": digest}, ensure_ascii=False, indent=2))
        else:
            for path in paths:
                print(path)
    elif args.command == "distribution" and args.distribution_command == "bind-project":
        paths = binding_preview(args.target, args.release, args.client, args.home) if args.preview else [bind_project(args.target, args.release, args.client, args.home)]
        for path in paths:
            print(path)
    elif args.command == "distribution" and args.distribution_command == "update-project":
        if args.preview:
            print(json.dumps(project_update_preview(args.target, args.release, args.home), ensure_ascii=False, indent=2))
        else:
            print(update_project(args.target, args.release, args.home))
    elif args.command == "distribution" and args.distribution_command == "repair-project-update":
        if args.preview:
            print(json.dumps(repair_project_update_preview(args.target, args.home), ensure_ascii=False, indent=2))
        else:
            print(repair_project_update(args.target, args.home))
    elif args.command == "distribution" and args.distribution_command == "rollback-project":
        if args.preview:
            print(json.dumps(project_rollback_preview(args.target, args.home), ensure_ascii=False, indent=2))
        else:
            print(rollback_project(args.target, args.home))
    elif args.command == "distribution" and args.distribution_command == "enable-client":
        if args.preview:
            print(json.dumps(client_enable_preview(args.home, args.client, args.method), ensure_ascii=False, indent=2))
        else:
            preview = client_enable_preview(args.home, args.client, args.method)
            if args.elevate:
                notice = preview.get("windows_elevation_notice")
                if notice is None:
                    raise ValueError("--elevate is valid only for the symlink delivery method on Windows")
                print(json.dumps(notice, ensure_ascii=False, indent=2), file=sys.stderr, flush=True)
            print(enable_client(
                args.home,
                args.client,
                args.method,
                allow_windows_elevation=args.elevate,
                elevation_notice_acknowledged=args.elevate,
            ))
    elif args.command == "distribution" and args.distribution_command == "rollback-client":
        if args.preview:
            print(json.dumps(client_rollback_preview(args.home, args.client), ensure_ascii=False, indent=2))
        else:
            preview = client_rollback_preview(args.home, args.client)
            if args.elevate:
                notice = preview.get("windows_elevation_notice")
                if notice is None:
                    raise ValueError("--elevate is valid only when Windows rollback may restore a symlink")
                print(json.dumps(notice, ensure_ascii=False, indent=2), file=sys.stderr, flush=True)
            print(rollback_client(
                args.home,
                args.client,
                allow_windows_elevation=args.elevate,
                elevation_notice_acknowledged=args.elevate,
            ))
    elif args.command == "distribution" and args.distribution_command == "uninstall-client":
        if args.preview:
            print(json.dumps(client_uninstall_preview(args.home, args.client), ensure_ascii=False, indent=2))
        else:
            uninstall_client(args.home, args.client)
            print("Client adapter removed.")
    elif args.command == "distribution" and args.distribution_command == "enable-codex-skills":
        preview = codex_skill_enable_preview(args.home)
        if args.preview:
            print(json.dumps(preview, ensure_ascii=False, indent=2))
        else:
            if args.elevate:
                print(json.dumps(preview["windows_elevation_notice"], ensure_ascii=False, indent=2), file=sys.stderr, flush=True)
            print(enable_codex_skills(args.home, allow_windows_elevation=args.elevate))
    elif args.command == "distribution" and args.distribution_command == "disable-codex-skills":
        disable_codex_skills(args.home)
        print("Legacy direct Codex skill links removed.")
    elif args.command == "project" and args.project_command in {"codex-install", "codex-status", "codex-uninstall", "codex-recover"}:
        if project_runtime is None:
            parser.error("Use the pinned project-local Python launcher for Codex project adapter commands")
        try:
            if args.project_command == "codex-status":
                result = codex_project_status(args.target)
            else:
                if args.apply and not args.expected_preview_sha256:
                    parser.error("--apply requires --expected-preview-sha256 from a reviewed adapter preview")
                if args.preview and args.expected_preview_sha256 is not None:
                    parser.error("--expected-preview-sha256 is valid only with --apply")
                if args.project_command == "codex-uninstall":
                    from .codex_coexist import uninstall, uninstall_preview
                    result = uninstall(args.target, expected_preview_sha256=args.expected_preview_sha256) if args.apply else uninstall_preview(args.target)
                elif args.project_command == "codex-recover":
                    from .codex_coexist import recover, recovery_preview
                    result = recover(args.target, expected_preview_sha256=args.expected_preview_sha256) if args.apply else recovery_preview(args.target)
                else:
                    result = (
                        install_codex_project(args.target, expected_preview_sha256=args.expected_preview_sha256)
                        if args.apply else codex_project_preview(args.target)
                    )
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "project" and args.project_command in {"codex-migrate", "codex-migration-recover"}:
        if not project_bootstrap:
            parser.error("Codex migration requires the trusted source runner")
        applying = not args.preview
        if applying and (not args.expected_preview_sha256 or not args.offline_confirmed):
            parser.error("Apply or recovery requires --expected-preview-sha256 and --offline-confirmed")
        if args.preview and (args.expected_preview_sha256 is not None or args.offline_confirmed):
            parser.error("Preview does not accept an apply digest or offline confirmation")
        try:
            from .project_update import (project_codex_migration_preview, migrate_project_codex,
                                         project_codex_migration_recovery_preview, project_codex_migration_recover,
                                         rollback_project_codex_migration)
            if args.project_command == "codex-migrate":
                result = migrate_project_codex(args.target, expected_preview_sha256=args.expected_preview_sha256, offline_confirmed=True) if applying else project_codex_migration_preview(args.target)
            elif args.preview:
                result = project_codex_migration_recovery_preview(args.target)
            elif args.rollback:
                result = rollback_project_codex_migration(args.target, expected_preview_sha256=args.expected_preview_sha256, offline_confirmed=True)
            else:
                result = project_codex_migration_recover(args.target, expected_preview_sha256=args.expected_preview_sha256, offline_confirmed=True)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "project" and args.project_command == "update-many":
        if not project_bootstrap:
            parser.error("Project updates require the trusted source runner")
        if args.preview and args.offline_confirmed:
            parser.error("Preview does not accept offline confirmation")
        from .project_update_many import update_many, update_many_preview
        try:
            if args.preview:
                result = update_many_preview(args.targets, args.source)
            else:
                def review(preview):
                    if not sys.stdin.isatty():
                        raise ValueError("Interactive review is required; no supported agent decision bridge is available")
                    print(json.dumps(preview, ensure_ascii=False, indent=2), file=sys.stderr)
                    print("Approve this exact preview? Type yes to proceed: ", end="", file=sys.stderr, flush=True)
                    return input().strip() == "yes"
                result = update_many(args.targets, args.source, offline_confirmed=args.offline_confirmed, review=review)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
        if result.get("status") in {"blocked", "failed", "declined"}:
            raise SystemExit(1)
    elif args.command == "project" and args.project_command in {"update", "recover"}:
        official = args.source is None
        if not official and not project_bootstrap:
            parser.error("Project update and recovery require python -I -S -B scripts/run-fabric.py from trusted source")
        if not official and reviewed_updater_root is not None:
            parser.error("--reviewed-updater-sha does not authorize explicit --source")
        if official and not (installed_dispatch or (project_bootstrap and reviewed_updater_root is not None)):
            parser.error("Official update and recovery require an installed dispatcher or independently reviewed updater checkout outside the target")
        if args.project_command == "update" and not args.apply and not args.preview:
            if not official:
                parser.error("Explicit --source requires --preview or --apply")
            args.preview = True
        applying = not args.preview
        if applying and (not args.expected_preview_sha256 or not args.offline_confirmed):
            parser.error("Apply or recovery requires --expected-preview-sha256 and --offline-confirmed")
        if args.preview and (args.expected_preview_sha256 is not None or args.offline_confirmed):
            parser.error("Preview does not accept an apply digest or offline confirmation")
        try:
            if official:
                import zipfile
                from .official_publish import installed_runtime
                from .official_stage import official_update
                try:
                    result = official_update(args.target, command=args.project_command, preview=args.preview,
                                             repair=getattr(args, "repair", False), digest=args.expected_preview_sha256,
                                             offline=args.offline_confirmed,
                                             runtime_root=reviewed_updater_root or installed_runtime(__file__),
                                             **({"external_checkout": True} if reviewed_updater_root is not None else {}))
                except zipfile.BadZipFile as error:
                    raise ValueError("Invalid official source ZIP") from error
            elif args.project_command == "update":
                result = (update_project_only(args.target, args.source, expected_preview_sha256=args.expected_preview_sha256,
                                              offline_confirmed=args.offline_confirmed) if applying else
                          project_only_update_preview(args.target, args.source))
            elif args.preview:
                result = project_recovery_preview(args.target, args.source)
            else:
                operation = repair_project_only if args.repair else rollback_project_only
                result = operation(args.target, args.source, expected_preview_sha256=args.expected_preview_sha256,
                                   offline_confirmed=args.offline_confirmed)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "project" and args.project_command == "git-cleanup":
        if not project_bootstrap:
            parser.error("project git-cleanup requires python -I -S -B scripts/run-fabric.py from trusted source")
        if args.apply and not args.expected_preview_sha256:
            parser.error("--apply requires --expected-preview-sha256 from a reviewed cleanup preview")
        if args.preview and args.expected_preview_sha256 is not None:
            parser.error("--expected-preview-sha256 is valid only with --apply")
        try:
            result = (
                apply_project_git_cleanup(args.target, expected_preview_sha256=args.expected_preview_sha256)
                if args.apply else project_git_cleanup_preview(args.target)
            )
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "project" and args.project_command == "install":
        if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
            parser.error("project install requires python -I -S -B scripts/run-fabric.py from trusted source")
        if args.apply and not args.expected_preview_sha256:
            parser.error("--apply requires --expected-preview-sha256 from a reviewed preview")
        if args.preview and args.expected_preview_sha256 is not None:
            parser.error("--expected-preview-sha256 is valid only with --apply")
        try:
            result = (
                install_project(args.target, args.source, args.client,
                                expected_preview_sha256=args.expected_preview_sha256, also_client=args.also_client)
                if args.apply else project_install_preview(args.target, args.source, args.client, also_client=args.also_client)
            )
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "project" and args.project_command == "init":
        paths = project_onboarding_preview(args.target, args.client, args.home, args.release, require_empty=args.require_empty) if args.preview else [onboard_project(args.target, args.client, args.home, args.release, require_empty=args.require_empty)]
        for path in paths:
            print(path)
    elif args.command == "project" and args.project_command == "context":
        try:
            context = project_context(args.target, args.home, client=args.client)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(context, ensure_ascii=False, indent=2) if args.json else context)
    elif args.command == "project" and args.project_command == "copilot-install":
        from .copilot_project import copilot_project_preview, install_copilot_project

        if args.apply != bool(args.expected_preview_sha256):
            parser.error("Copilot adapter --apply requires a reviewed digest; --preview takes no digest")
        try:
            result = (install_copilot_project(args.target, expected_preview_sha256=args.expected_preview_sha256)
                      if args.apply else copilot_project_preview(args.target))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    elif args.command == "project" and args.project_command == "agent-context":
        from .agent_context import agent_context
        try:
            context = agent_context(args.target, args.role, args.home, client=args.client)
        except (OSError, UnicodeError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(context, ensure_ascii=False, indent=2) if args.json else context)
    elif args.command == "project" and args.project_command == "data":
        from .project_data import project_data
        report = project_data(args.target, args.home)
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)
    elif args.command == "project" and args.project_command == "export-tasks":
        from .project_task_export import export_project
        try:
            report = export_project(args.target, args.home)
        except (OSError, ValueError, sqlite3.Error) as error:
            safe = {'task export state must be excluded from Git before exporting',
                    'task export state must not be Git tracked',
                    'export must run from the project pinned runtime'}
            detail = ('replacement may be visible but durability is uncertain' if 'durability uncertain' in str(error)
                      else str(error) if str(error) in safe else type(error).__name__)
            parser.exit(1, f"Task export failed: {detail}\n")
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)
    elif args.command == "project" and args.project_command == "command-center":
        from .command_center import serve
        try:
            serve(args.target, args.home)
        except (OSError, ValueError) as error:
            parser.exit(1, f"{error}\n")
    elif args.command == "project" and args.project_command == "tools":
        from .project_tools import project_tool_catalog

        try:
            catalog = project_tool_catalog(args.target, args.home)
        except (OSError, ValueError) as error:
            parser.exit(1, f"Tool catalog unavailable: {error}\n")
        print(json.dumps(catalog, ensure_ascii=False, indent=2) if args.json else catalog)
    elif args.command == "project" and args.project_command == "command-preview":
        failures = {}
        try:
            require_bound_project(args.target, args.home)
            profile = load_project_profile(args.target)
        except (OSError, ValueError) as error:
            failures = {"code": "invalid_project", "message": str(error)}
        else:
            try:
                command = resolve_project_command(profile, args.name)
            except KeyError as error:
                failures = {"code": "undeclared_command", "message": error.args[0]}
            except ValueError as error:
                failures = {"code": "unavailable_command", "message": str(error)}
        if failures:
            if args.json:
                print(json.dumps({"error": failures}, ensure_ascii=False))
                parser.exit(1)
            parser.exit(1, f"{failures['message']}\n")
        print(json.dumps(command, ensure_ascii=False, indent=2) if args.json else command)
    elif args.command == "project" and args.project_command in {"journal", "release-notes"}:
        try:
            require_bound_project(args.target, args.home)
            if args.project_command == "journal":
                report = project_journal(args.target)
            else:
                report = release_notes(args.target, args.version, args.task_ids)
        except (OSError, ValueError) as error:
            parser.exit(1, f"{error}\n")
        if args.json or args.project_command == "journal":
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(report["path"])
    elif args.command == "project" and args.project_command == "status":
        report = project_status(args.target, args.home)
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)


if __name__ == "__main__":
    main()
