from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from .identifiers import is_safe_identifier, require_task_id

from .project_state import state_path
from .release_journal import capture_completion, output_baseline, verify_outputs
from .task_specs import _artifact_digests, _research_baseline_sha256, archived_package_path, new_product_context, new_product_mvp_preview, package_path, workflow_steps, delegation_preview, implementation_readiness


SECRET_FIELD_MARKERS = {"token", "password", "secret", "apikey", "authorization", "credential", "privatekey"}
CANONICAL_AGENTS = {"orchestrator", "explore", "plan", "opponent", "dev", "review", "validation", "maintenance", "design"}
MEMORY_SCHEMA_VERSION = 19
SAFE_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9._/-]*$")
SAFE_PATH_REFERENCE = re.compile(r"^[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*$")
SECRET_VALUE_PATTERNS = (
    re.compile(r"(?:^|[^a-z0-9])(sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|xox[baprs]-[a-z0-9-]{10,}|akia[0-9a-z]{16})(?:$|[^a-z0-9])", re.IGNORECASE),
    re.compile(r"eyj[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----", re.IGNORECASE),
    re.compile(r"\bbearer\s+[a-z0-9._~+/-]{12,}", re.IGNORECASE),
)

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  actor TEXT NOT NULL,
  summary TEXT NOT NULL,
  evidence_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS records_session_kind ON records(session_id, kind);
CREATE TABLE IF NOT EXISTS delegation_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT NOT NULL UNIQUE,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  agent TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'dispatched')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  dispatched_at TEXT
);
CREATE INDEX IF NOT EXISTS delegation_requests_session_status ON delegation_requests(session_id, status);
CREATE TABLE IF NOT EXISTS result_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT NOT NULL UNIQUE,
  request_id TEXT NOT NULL UNIQUE REFERENCES delegation_requests(idempotency_key),
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  agent TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'acknowledged')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  acknowledged_at TEXT
);
CREATE INDEX IF NOT EXISTS result_outbox_session_status ON result_outbox(session_id, status);
CREATE TABLE IF NOT EXISTS guard_failures (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT NOT NULL UNIQUE,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  incident_id TEXT NOT NULL,
  taxonomy TEXT NOT NULL,
  guard TEXT NOT NULL,
  evidence_artifact TEXT NOT NULL,
  policy TEXT NOT NULL CHECK(policy IN ('block', 'retry-then-escalate')),
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'retrying', 'blocked', 'escalated')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS guard_failures_session_guard ON guard_failures(session_id, guard, taxonomy, incident_id, id);
CREATE TABLE IF NOT EXISTS guard_incidents_v16 (
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  guard TEXT NOT NULL,
  incident_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('retrying', 'blocked', 'escalated')),
  PRIMARY KEY(session_id, guard, incident_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS guard_incidents_v16_active ON guard_incidents_v16(session_id, guard) WHERE status='retrying';
CREATE TABLE IF NOT EXISTS guard_outcomes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT NOT NULL UNIQUE,
  failure_key TEXT NOT NULL UNIQUE REFERENCES guard_failures(idempotency_key) ON DELETE CASCADE,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  guard TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK(outcome IN ('retry', 'block', 'escalate')),
  attempt INTEGER NOT NULL CHECK(attempt >= 1),
  evidence_artifact TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS guard_outcomes_session_guard ON guard_outcomes(session_id, guard, id);
CREATE TABLE IF NOT EXISTS guard_resolutions (
  failure_key TEXT PRIMARY KEY REFERENCES guard_failures(idempotency_key) ON DELETE CASCADE,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  owner_direction TEXT NOT NULL,
  evidence_artifact TEXT NOT NULL,
  resolved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS guard_resolutions_session ON guard_resolutions(session_id, resolved_at);
CREATE TABLE IF NOT EXISTS task_lifecycles (
  session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
  task_package TEXT NOT NULL,
  next_action TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('active', 'awaiting-owner-approval', 'blocked', 'escalated', 'completed')),
  started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resumed_at TEXT
);
CREATE TABLE IF NOT EXISTS socrates_chats (
  session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
  thread_id TEXT UNIQUE,
  status TEXT NOT NULL CHECK(status IN ('awaiting-claim', 'claimed')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  claimed_at TEXT,
  client TEXT CHECK(client IN ('codex', 'copilot', 'claude'))
);
CREATE TABLE IF NOT EXISTS task_steps (
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  step_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending', 'in-progress', 'done', 'skipped')),
  closure_artifact TEXT,
  closure_reason TEXT,
  PRIMARY KEY(session_id, step_id)
);
CREATE TABLE IF NOT EXISTS project_journal (
  session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
  snapshot_json TEXT NOT NULL,
  completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS journal_output_baselines (
  request_id TEXT PRIMARY KEY REFERENCES delegation_requests(idempotency_key) ON DELETE CASCADE,
  baseline_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journal_contribution_proofs (
  result_id TEXT PRIMARY KEY REFERENCES result_outbox(idempotency_key) ON DELETE CASCADE,
  evidence_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS guard_trace_outbox (
  failure_key TEXT PRIMARY KEY REFERENCES guard_failures(idempotency_key) ON DELETE CASCADE,
  event_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'delivered')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS delivery_attempts (
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  phase TEXT NOT NULL,
  action_key TEXT NOT NULL UNIQUE,
  intent_json TEXT NOT NULL,
  started INTEGER NOT NULL DEFAULT 0 CHECK(started IN (0,1)),
  receipt_json TEXT,
  PRIMARY KEY(session_id, phase)
);
CREATE TABLE IF NOT EXISTS delivery_reports (
  sequence INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  report_id TEXT NOT NULL,
  phase TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  UNIQUE(session_id, report_id)
);
CREATE INDEX IF NOT EXISTS delivery_reports_session ON delivery_reports(session_id, sequence);
CREATE TABLE IF NOT EXISTS delivery_enrollments (
  session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
  revision_json TEXT NOT NULL,
  binding_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_authority_events (
  sequence INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES delivery_enrollments(session_id) ON DELETE CASCADE,
  payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS delivery_authority_session ON delivery_authority_events(session_id, sequence);
CREATE TABLE IF NOT EXISTS delivery_drivers (
  session_id TEXT PRIMARY KEY REFERENCES delivery_enrollments(session_id) ON DELETE CASCADE,
  calls INTEGER NOT NULL,
  expires_at REAL NOT NULL,
  last_at REAL NOT NULL,
  exhausted INTEGER NOT NULL DEFAULT 0 CHECK(exhausted IN (0,1)),
  stop_json TEXT
);
CREATE TABLE IF NOT EXISTS project_root_chats (
  client TEXT PRIMARY KEY CHECK(client IN ('codex', 'copilot', 'claude')),
  project_ref TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  verification_ref TEXT NOT NULL,
  last_task_id TEXT NOT NULL,
  receipt_ref TEXT NOT NULL,
  verified_at TEXT NOT NULL,
  received_at TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def database_path(project_root: Path) -> Path:
    return state_path(project_root, "memory.db")


def connect(project_root: Path, *, create: bool = True) -> sqlite3.Connection:
    path = state_path(project_root, "memory.db", create_parents=create)
    if not create and not path.is_file():
        raise FileNotFoundError(f"Project memory database does not exist: {path}")
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def migrate_connection(connection: sqlite3.Connection, *, migration_timestamp: str | None = None) -> None:
    """Apply migrations without committing the caller-owned transaction.

    executescript commits before execution; complete statements are executed
    individually so an updater can retain an exclusive database transaction.
    The caller owns commit and rollback.
    """
    prior_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if prior_version > MEMORY_SCHEMA_VERSION:
        raise ValueError("Project memory is newer than this runtime; downgrade is unsupported")
    statement = ""
    for line in SCHEMA.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("Incomplete memory schema statement")
    if prior_version < 15 and connection.execute("SELECT 1 FROM records WHERE kind='guard-retry-succeeded' LIMIT 1").fetchone():
        raise ValueError("Legacy memory contains an untrusted reserved Guard success record")
    if prior_version < 16 and connection.execute("SELECT 1 FROM records WHERE kind LIKE 'guard-retry-abandon%' LIMIT 1").fetchone():
        raise ValueError("Legacy memory contains an untrusted reserved Guard abandonment record")
    if prior_version < 17 and connection.execute("SELECT 1 FROM records WHERE kind='socrates-chat-transferred' LIMIT 1").fetchone():
        raise ValueError("Legacy memory contains an untrusted reserved Socrates handoff record")
    legacy_incidents = connection.execute("SELECT type FROM sqlite_master WHERE name='guard_incidents'").fetchone()
    v15 = connection.execute("SELECT type FROM sqlite_master WHERE name='guard_incidents_v15'").fetchone()
    if v15 is not None and v15["type"] == "table":
        connection.execute("INSERT INTO guard_incidents_v16 SELECT session_id, guard, incident_id, status FROM guard_incidents_v15")
        if legacy_incidents is not None and legacy_incidents["type"] == "view":
            connection.execute("DROP VIEW guard_incidents")
        connection.execute("DROP TABLE guard_incidents_v15")
    elif legacy_incidents is not None and legacy_incidents["type"] == "table":
        connection.execute("INSERT INTO guard_incidents_v16 SELECT session_id, guard, incident_id, status FROM guard_incidents")
        connection.execute("DROP TABLE guard_incidents")
    connection.execute("CREATE VIEW IF NOT EXISTS guard_incidents_v15 AS SELECT session_id, guard, incident_id, status FROM guard_incidents_v16")
    connection.execute("CREATE VIEW IF NOT EXISTS guard_incidents AS SELECT session_id, guard, incident_id, status FROM guard_incidents_v16")
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(result_outbox)")}
    if "request_id" not in columns:
        connection.execute("ALTER TABLE result_outbox ADD COLUMN request_id TEXT")
    guard_columns = {row["name"] for row in connection.execute("PRAGMA table_info(guard_failures)")}
    if "incident_id" not in guard_columns:
        connection.execute("ALTER TABLE guard_failures ADD COLUMN incident_id TEXT NOT NULL DEFAULT 'legacy-incident'")
    step_columns = {row["name"] for row in connection.execute("PRAGMA table_info(task_steps)")}
    if "closure_artifact" not in step_columns:
        connection.execute("ALTER TABLE task_steps ADD COLUMN closure_artifact TEXT")
    if "closure_reason" not in step_columns:
        connection.execute("ALTER TABLE task_steps ADD COLUMN closure_reason TEXT")
    chat_columns = {row["name"] for row in connection.execute("PRAGMA table_info(socrates_chats)")}
    if "client" not in chat_columns:
        connection.execute("ALTER TABLE socrates_chats ADD COLUMN client TEXT CHECK(client IN ('codex', 'copilot', 'claude'))")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS legacy_result_outbox ("
        "original_id INTEGER PRIMARY KEY, idempotency_key TEXT NOT NULL, session_id TEXT NOT NULL, "
        "agent TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, "
        "acknowledged_at TEXT, quarantined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO legacy_result_outbox(original_id, idempotency_key, session_id, agent, payload_json, status, created_at, acknowledged_at, quarantined_at) "
        "SELECT id, idempotency_key, session_id, agent, payload_json, status, created_at, acknowledged_at, COALESCE(?, CURRENT_TIMESTAMP) "
        "FROM result_outbox WHERE request_id IS NULL", (migration_timestamp,)
    )
    connection.execute("DELETE FROM result_outbox WHERE request_id IS NULL")
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS result_outbox_request_id ON result_outbox(request_id) WHERE request_id IS NOT NULL")
    if prior_version < 10:
        connection.execute(
            "INSERT OR IGNORE INTO socrates_chats(session_id, status, created_at) "
            "SELECT id, 'awaiting-claim', COALESCE(?, CURRENT_TIMESTAMP) FROM sessions WHERE status='active'",
            (migration_timestamp,),
        )
        connection.execute(
            "UPDATE sessions SET status='awaiting-socrates-chat', updated_at=COALESCE(?, CURRENT_TIMESTAMP) "
            "WHERE status='active' AND id IN (SELECT session_id FROM socrates_chats WHERE status='awaiting-claim')",
            (migration_timestamp,),
        )
        connection.execute(
            "UPDATE task_lifecycles SET next_action='awaiting-socrates-chat' "
            "WHERE session_id IN (SELECT session_id FROM socrates_chats WHERE status='awaiting-claim')"
        )
    if prior_version < 11:
        _migrate_task_lifecycle_states(connection)
    if prior_version < 12:
        _add_rollout_steps(connection)
    connection.execute(f"PRAGMA user_version={MEMORY_SCHEMA_VERSION}")


def initialize(project_root: Path) -> Path:
    connection = connect(project_root)
    try:
        with connection:
            # SQLite does not implicitly begin a transaction for DDL; acquire one
            # before any migration statement so failure restores the old schema.
            connection.execute("BEGIN EXCLUSIVE")
            migrate_connection(connection)
    finally:
        connection.close()
    return database_path(project_root)


ROOT_CHAT_CLIENTS = {"codex", "copilot", "claude"}


def get_project_root_chat(project_root: Path, client: str) -> dict[str, str] | None:
    """Read one verified, project-local Root identity without consulting chat titles."""
    if not isinstance(client, str) or client not in ROOT_CHAT_CLIENTS:
        raise ValueError("Unsupported project Root client")
    root = project_root.resolve()
    connection = connect(root, create=False)
    try:
        _require_current_schema_connection(connection)
        row = connection.execute(
            "SELECT client, project_ref, thread_id, verification_ref, last_task_id, receipt_ref, verified_at, received_at, created_at, updated_at "
            "FROM project_root_chats WHERE client=?", (client,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        if result["project_ref"] != str(root):
            raise ValueError("Project Root identity belongs to a different local project path")
        return result
    finally:
        connection.close()


def record_project_root_chat(
    project_root: Path,
    client: str,
    thread_id: str,
    verification_ref: str,
    task_id: str,
    receipt_ref: str,
    *,
    verified_at: str | None = None,
    received_at: str | None = None,
) -> dict[str, str]:
    """Persist a Root identity only after host identity and task receipt readback."""
    if not isinstance(client, str) or client not in ROOT_CHAT_CLIENTS:
        raise ValueError("Unsupported project Root client")
    stable_task_id = require_task_id(task_id)
    for field, value in (("thread_id", thread_id), ("verification_ref", verification_ref), ("receipt_ref", receipt_ref)):
        if not isinstance(value, str) or not value.strip() or len(value) > 512 or any(ord(character) < 32 for character in value):
            raise ValueError(f"Invalid project Root {field}")
    root = project_root.resolve()
    verified_timestamp = _root_chat_timestamp(verified_at)
    received_timestamp = _root_chat_timestamp(received_at)
    connection = connect(root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT project_ref, thread_id FROM project_root_chats WHERE client=?", (client,),
            ).fetchone()
            if existing is not None and (existing["project_ref"] != str(root) or existing["thread_id"] != thread_id):
                raise ValueError("A different project Root is already recorded for this client")
            connection.execute(
                "INSERT INTO project_root_chats(client, project_ref, thread_id, verification_ref, last_task_id, receipt_ref, verified_at, received_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(client) DO UPDATE SET "
                "verification_ref=excluded.verification_ref, last_task_id=excluded.last_task_id, "
                "receipt_ref=excluded.receipt_ref, verified_at=excluded.verified_at, received_at=excluded.received_at, "
                "updated_at=CURRENT_TIMESTAMP",
                (client, str(root), thread_id, verification_ref, stable_task_id, receipt_ref,
                 verified_timestamp, received_timestamp),
            )
        result = get_project_root_chat(root, client)
        if result is None:
            raise ValueError("Project Root identity was not persisted")
        return result
    finally:
        connection.close()


def _root_chat_timestamp(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    if not isinstance(value, str) or not value.strip() or len(value) > 64 or any(ord(character) < 32 for character in value):
        raise ValueError("Invalid project Root timestamp")
    return value


def _migrate_task_lifecycle_states(connection: sqlite3.Connection) -> None:
    """Expand lifecycle states and resume legacy internal successors safely."""
    connection.execute("ALTER TABLE task_lifecycles RENAME TO task_lifecycles_legacy")
    connection.execute(
        "CREATE TABLE task_lifecycles ("
        "session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE, "
        "task_package TEXT NOT NULL, next_action TEXT NOT NULL, "
        "status TEXT NOT NULL CHECK(status IN ('active', 'awaiting-owner-approval', 'blocked', 'escalated', 'completed')), "
        "started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, resumed_at TEXT)"
    )
    connection.execute(
        "INSERT INTO task_lifecycles(session_id, task_package, next_action, status, started_at, resumed_at) "
        "SELECT session_id, task_package, next_action, status, started_at, resumed_at FROM task_lifecycles_legacy"
    )
    connection.execute("DROP TABLE task_lifecycles_legacy")
    for row in connection.execute(
        "SELECT lifecycle.session_id, chat.status AS chat_status FROM task_lifecycles AS lifecycle "
        "LEFT JOIN socrates_chats AS chat ON chat.session_id=lifecycle.session_id"
    ).fetchall():
        if row["chat_status"] == "claimed":
            action = _derive_task_action(connection, row["session_id"])
            connection.execute(
                "UPDATE task_lifecycles SET next_action=?, status=? WHERE session_id=?",
                (action["next_action"], action["status"], row["session_id"]),
            )


def _add_rollout_steps(connection: sqlite3.Connection) -> None:
    """Require delivery for active legacy tasks without reopening completed work."""
    connection.execute(
        "INSERT INTO task_steps(session_id, step_id, status) "
        "SELECT lifecycle.session_id, 'rollout', 'pending' FROM task_lifecycles AS lifecycle "
        "WHERE lifecycle.status <> 'completed' "
        "AND NOT EXISTS (SELECT 1 FROM task_steps AS step WHERE step.session_id=lifecycle.session_id AND step.step_id='rollout')"
    )


def require_current_schema(project_root: Path) -> None:
    """Read-only guard: lifecycle operations never silently migrate a project's memory."""
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
    finally:
        connection.close()


def schema_version(project_root: Path) -> int:
    """Return the declared local schema version without creating or migrating state."""
    connection = connect(project_root, create=False)
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


def quarantined_results(project_root: Path) -> list[dict[str, Any]]:
    """Read retained legacy specialist results that require human relinking."""
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_result_outbox'"
        ).fetchone()
        if exists is None:
            return []
        rows = connection.execute(
            "SELECT original_id, idempotency_key, session_id, agent, status, created_at, acknowledged_at, quarantined_at "
            "FROM legacy_result_outbox ORDER BY original_id"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def _require_current_schema_connection(connection: sqlite3.Connection) -> None:
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version != MEMORY_SCHEMA_VERSION:
        raise ValueError("Project memory schema version differs from this runtime; use the supported offline update")
    legacy = connection.execute("SELECT type FROM sqlite_master WHERE name='guard_incidents'").fetchone()
    if legacy is None or legacy["type"] != "view":
        raise ValueError("Guard compatibility barrier is missing; manual recovery required")
    legacy_v15 = connection.execute("SELECT type FROM sqlite_master WHERE name='guard_incidents_v15'").fetchone()
    if legacy_v15 is None or legacy_v15["type"] != "view":
        raise ValueError("Guard v15 compatibility barrier is missing; manual recovery required")
    tables = {row["name"] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required_tables = {"sessions", "records", "delegation_requests", "result_outbox", "guard_failures", "guard_incidents_v16", "guard_outcomes", "task_lifecycles", "task_steps", "guard_trace_outbox", "socrates_chats",
                       "project_journal", "journal_output_baselines", "journal_contribution_proofs",
                       "delivery_attempts", "delivery_reports", "delivery_enrollments", "delivery_authority_events", "delivery_drivers",
                       "project_root_chats"}
    if not required_tables.issubset(tables):
        raise ValueError("Project memory schema requires migration; run `memory init <project> --home <fabric-home>` explicitly")
    result_columns = {row["name"] for row in connection.execute("PRAGMA table_info(result_outbox)")}
    if "request_id" not in result_columns:
        raise ValueError("Project memory schema requires migration; run `memory init <project> --home <fabric-home>` explicitly")
    step_columns = {row["name"] for row in connection.execute("PRAGMA table_info(task_steps)")}
    if not {"closure_artifact", "closure_reason"}.issubset(step_columns):
        raise ValueError("Project memory schema requires migration; run `memory init <project> --home <fabric-home>` explicitly")
    chat_columns = {row["name"] for row in connection.execute("PRAGMA table_info(socrates_chats)")}
    if "client" not in chat_columns:
        raise ValueError("Socrates chat ownership schema is missing its client column")


def start_session(project_root: Path, session_id: str, title: str, actor: str = "orchestrator") -> None:
    if actor != "orchestrator" or not _safe_identifier(session_id) or not isinstance(title, str) or not title.strip():
        raise ValueError("only the orchestrator may start a session with a safe identifier and title")
    _reject_secret_fields({"title": title})
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        connection.execute(
            "INSERT INTO sessions(id, title) VALUES (?, ?) "
            "ON CONFLICT(id) DO UPDATE SET title=excluded.title, status='active', updated_at=CURRENT_TIMESTAMP",
            (session_id, title),
        )
        connection.commit()
    finally:
        connection.close()


def activate_task_lifecycle(
    project_root: Path,
    session_id: str,
    title: str,
    task_package: str,
    step_ids: list[str],
    mode: str,
    start_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create or resume the durable task-local Socrates execution context."""
    if mode not in {"start", "restore"} or not _safe_identifier(session_id) or not _safe_path_reference(task_package):
        raise ValueError("task lifecycle requires a safe session and task package")
    if not step_ids or len(step_ids) != len(set(step_ids)) or not all(_safe_identifier(step) for step in step_ids):
        raise ValueError("task lifecycle requires unique safe workflow steps")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute(
                "INSERT INTO sessions(id, title) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, status='active', updated_at=CURRENT_TIMESTAMP",
                (session_id, title),
            )
            lifecycle = connection.execute("SELECT task_package FROM task_lifecycles WHERE session_id=?", (session_id,)).fetchone()
            if lifecycle is None:
                connection.execute(
                    "INSERT INTO task_lifecycles(session_id, task_package, next_action, status) VALUES (?, ?, ?, 'active')",
                    (session_id, task_package, step_ids[0]),
                )
                connection.executemany(
                    "INSERT INTO task_steps(session_id, step_id, status) VALUES (?, ?, 'pending')",
                    [(session_id, step) for step in step_ids],
                )
            elif lifecycle["task_package"] != task_package:
                raise ValueError("task lifecycle package does not match its existing session")
            if mode == "restore":
                connection.execute("UPDATE task_lifecycles SET resumed_at=CURRENT_TIMESTAMP WHERE session_id=?", (session_id,))
            chat = connection.execute(
                "SELECT status FROM socrates_chats WHERE session_id=?", (session_id,)
            ).fetchone()
            active = _derive_task_action(connection, session_id, project_root=project_root) if chat is not None and chat["status"] == "claimed" else _initial_task_action(connection, session_id)
            connection.execute(
                "UPDATE task_lifecycles SET next_action=?, status=? WHERE session_id=?",
                (active["next_action"], active["status"], session_id),
            )
            if start_record is not None:
                # Opt-in сохраняется также в существующем audit-record: удаление markdown-маркера
                # после старта не должно превращать New Product в обычную задачу для обхода gate.
                if new_product_context(project_root, session_id):
                    start_record = {**start_record, "mode": "new-product"}
                connection.execute(
                    "INSERT INTO records(session_id, kind, actor, summary, evidence_json) VALUES (?, ?, 'orchestrator', ?, ?)",
                    (session_id, "task-started", "task-lifecycle-started", json.dumps(start_record, ensure_ascii=False, sort_keys=True)),
                )
        return active
    finally:
        connection.close()


def prepare_socrates_chat(project_root: Path, session_id: str) -> None:
    """Mark a new task as waiting for a separate Socrates chat to claim it."""
    if not _safe_identifier(session_id):
        raise ValueError("Socrates chat session id is invalid")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute(
                "INSERT INTO socrates_chats(session_id, status) VALUES (?, 'awaiting-claim') "
                "ON CONFLICT(session_id) DO NOTHING",
                (session_id,),
            )
            connection.execute("UPDATE sessions SET status='awaiting-socrates-chat', updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
            connection.execute("UPDATE task_lifecycles SET next_action='awaiting-socrates-chat' WHERE session_id=?", (session_id,))
    finally:
        connection.close()


def claim_socrates_chat(
    project_root: Path, session_id: str, thread_id: str, *, client: str | None = None,
) -> dict[str, Any]:
    """Bind one visible Socrates chat before it may run the task lifecycle."""
    if not _safe_identifier(session_id) or not _safe_identifier(thread_id):
        raise ValueError("Socrates chat identifiers must be safe")
    if client is not None and client not in {"codex", "copilot", "claude"}:
        raise ValueError("Invalid Socrates claim client")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT thread_id, client, status FROM socrates_chats WHERE session_id=?", (session_id,)).fetchone()
            if row is None:
                raise KeyError("Task has no pending Socrates chat")
            if row["status"] == "claimed":
                if row["thread_id"] != thread_id or (client and row["client"] and row["client"] != client):
                    raise ValueError("Task is already claimed by a different Socrates chat")
                if client and row["client"] is None:
                    raise ValueError("Legacy claim has no verified client; use an explicit transfer to a new chat")
                action = _derive_task_action(connection, session_id, project_root=project_root)
                return {"thread_id": thread_id, **action}
            connection.execute(
                "UPDATE socrates_chats SET thread_id=?, client=?, status='claimed', claimed_at=COALESCE(claimed_at, CURRENT_TIMESTAMP) WHERE session_id=?",
                (thread_id, client, session_id),
            )
            connection.execute("UPDATE sessions SET status='active', updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
            action = _derive_task_action(connection, session_id, project_root=project_root)
            connection.execute("UPDATE task_lifecycles SET next_action=?, status=? WHERE session_id=?", (action["next_action"], action["status"], session_id))
            connection.execute(
                "INSERT INTO records(session_id, kind, actor, summary, evidence_json) VALUES (?, 'socrates-chat-claimed', 'orchestrator', 'socrates-chat-claimed', ?)",
                (session_id, json.dumps({"thread_id": thread_id, "client": client}, ensure_ascii=False, sort_keys=True)),
            )
        return {"thread_id": thread_id, **action}
    finally:
        connection.close()


def transfer_socrates_chat(
    project_root: Path, session_id: str, old_thread_id: str, new_thread_id: str, new_client: str,
    *, expected: dict[str, Any] | None = None,
    reviewed_preview_sha256: str | None = None, previewed_at: int | None = None,
    decision: str | None = None, decision_reference: str | None = None,
    source_quiescent: bool = False, destination_verified: bool = False,
    source_client_verification: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Preview or record an operator-confirmed handoff without advancing the workflow."""
    if not all(_safe_identifier(value) for value in (session_id, old_thread_id, new_thread_id)):
        raise ValueError("Socrates handoff identifiers must be safe")
    if old_thread_id == new_thread_id or not isinstance(new_client, str) or new_client not in {"codex", "copilot"}:
        raise ValueError("Socrates handoff requires a different chat and a supported client")
    _reject_secret_fields({"old_thread_id": old_thread_id, "new_thread_id": new_thread_id,
                           "source_client_verification": source_client_verification})
    attested = (any(value is not None for value in (reviewed_preview_sha256, previewed_at, decision, decision_reference))
                or source_quiescent or destination_verified)
    if attested:
        if (expected is not None or decision != "approve" or source_quiescent is not True
                or destination_verified is not True):
            raise ValueError("Transfer requires an explicit approval, verified destination and reconciled, quiescent source")
        if (not isinstance(reviewed_preview_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", reviewed_preview_sha256)
                or type(previewed_at) is not int or not isinstance(decision_reference, str)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/#-]{0,255}", decision_reference)):
            raise ValueError("Transfer requires the exact reviewed preview and a short decision reference")
        _reject_secret_fields({"decision_reference": decision_reference})
    confirmed = expected is not None or attested
    project_root = project_root.resolve()
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE" if confirmed else "BEGIN")
            _require_socrates_owner(connection, session_id, old_thread_id)
            if _new_product_mvp_scope(connection, project_root, session_id) is not None:
                raise ValueError("New Product task handoff is not supported")
            owner = connection.execute(
                "SELECT client FROM socrates_chats WHERE session_id=?", (session_id,),
            ).fetchone()
            from . import distribution
            binding_path = state_path(project_root, "fabric-binding.json")
            binding = distribution._load_project_binding(binding_path)
            bound_clients = set(distribution.binding_clients(binding))
            if new_client not in bound_clients:
                raise ValueError("Transfer destination client is not bound to this project")
            if owner["client"] is not None and owner["client"] not in bound_clients:
                raise ValueError("Saved source client is not bound to this project")
            if source_client_verification is not None:
                if (
                    not isinstance(source_client_verification, dict)
                    or set(source_client_verification) != {"client", "reference"}
                    or not isinstance(source_client_verification.get("client"), str)
                    or source_client_verification.get("client") not in {"codex", "copilot"}
                    or not isinstance(source_client_verification.get("reference"), str)
                    or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/#-]{0,255}", source_client_verification["reference"])
                ):
                    raise ValueError("Source-client verification requires a supported client and an exact short reference")
            if owner["client"] is None:
                if len(bound_clients) != 1:
                    raise ValueError("Legacy source-client verification is supported only in a single-client project binding")
                if (source_client_verification is None
                        or source_client_verification["client"] != new_client):
                    raise ValueError("Legacy source client must be explicitly verified as the destination client")
            elif (source_client_verification is not None
                  and source_client_verification["client"] != owner["client"]):
                raise ValueError("Source-client verification conflicts with the saved source client")
            lifecycle = connection.execute(
                "SELECT status, next_action FROM task_lifecycles WHERE session_id=?", (session_id,),
            ).fetchone()
            if lifecycle is None or lifecycle["status"] == "completed":
                raise ValueError("Only unfinished Socrates tasks may be transferred")
            if connection.execute("SELECT 1 FROM socrates_chats WHERE thread_id=?", (new_thread_id,)).fetchone():
                raise ValueError("Destination chat already owns a task")
            history = connection.execute(
                "SELECT evidence_json FROM records WHERE kind IN ('socrates-chat-claimed', 'socrates-chat-transferred')",
            )
            for row in history:
                evidence = json.loads(row["evidence_json"])
                if new_thread_id in (evidence.get("thread_id"), evidence.get("old_thread_id")):
                    raise ValueError("Destination chat previously owned this task; open a fresh session")
                if attested and evidence.get("decision_reference") == decision_reference:
                    raise ValueError("Transfer decision reference has already been used")
            if attested and owner["client"] not in {"codex", "copilot"} and source_client_verification is None:
                raise ValueError("Attested transfer requires verified source-client ownership")
            now = int(datetime.now(timezone.utc).timestamp())
            issued = (expected.get("previewed_at") if expected is not None else previewed_at) if confirmed else now
            if type(issued) is not int or not 0 <= now - issued < 15 * 60:
                raise ValueError("Transfer preview expired or has an invalid time; inspect a fresh preview")
            work = [
                [list(row) for row in connection.execute(query, (session_id,))]
                for query in (
                    "SELECT MAX(id) FROM records WHERE session_id=?",
                    "SELECT * FROM task_steps WHERE session_id=? ORDER BY step_id",
                    "SELECT id, status FROM delegation_requests WHERE session_id=? ORDER BY id",
                    "SELECT id, status FROM result_outbox WHERE session_id=? ORDER BY id",
                    "SELECT * FROM delivery_attempts WHERE session_id=? ORDER BY action_key",
                    "SELECT * FROM delivery_reports WHERE session_id=? ORDER BY sequence",
                )
            ]
            from .task_specs import package_path
            package = package_path(project_root, session_id)
            artifact_names = ("task.json", "spec.md", "research.md", "plan.md", "kepler.json", "approval.json")
            artifacts = {}
            for name in artifact_names:
                path = package / name
                artifacts[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            handoff = {
                "project_root": str(project_root), "previewed_at": issued,
                "artifacts": artifacts,
                "work_sha256": hashlib.sha256(json.dumps(work, ensure_ascii=False).encode()).hexdigest(),
                "session_id": session_id, "old_thread_id": old_thread_id, "old_client": owner["client"],
                "verified_old_client": owner["client"] or (source_client_verification or {}).get("client"),
                "source_client_verification": source_client_verification,
                "thread_id": new_thread_id, "client": new_client, "next_action": lifecycle["next_action"],
                "status": lifecycle["status"],
            }
            handoff["preview_sha256"] = hashlib.sha256(json.dumps(handoff, sort_keys=True).encode()).hexdigest()
            if confirmed:
                if ((attested and reviewed_preview_sha256 != handoff["preview_sha256"])
                        or (not attested and expected != {**handoff, "transferred": False})):
                    raise ValueError("Task changed after the handoff preview; inspect a fresh preview")
                if attested:
                    handoff.update(decision_reference=decision_reference, approval_method="operator-attested-chat",
                                   source_quiescent=True, destination_verified=True)
                connection.execute(
                    "UPDATE socrates_chats SET thread_id=?, client=?, claimed_at=CURRENT_TIMESTAMP WHERE session_id=?",
                    (new_thread_id, new_client, session_id),
                )
                connection.execute(
                    "INSERT INTO records(session_id, kind, actor, summary, evidence_json) "
                    "VALUES (?, 'socrates-chat-transferred', 'orchestrator', 'socrates-chat-transferred', ?)",
                    (session_id, json.dumps(handoff, sort_keys=True)),
                )
                connection.execute("UPDATE sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
        return {**handoff, "transferred": confirmed}
    finally:
        connection.close()


def _require_socrates_owner(
    connection: sqlite3.Connection, session_id: str, thread_id: str | None,
) -> None:
    chat = connection.execute(
        "SELECT thread_id, status FROM socrates_chats WHERE session_id=?", (session_id,),
    ).fetchone()
    if chat is None or chat["status"] != "claimed":
        raise PermissionError("This operation requires a claimed separate Socrates chat")
    if thread_id is not None and chat["thread_id"] != thread_id:
        raise PermissionError("This operation requires the current Socrates chat for this task")


@contextmanager
def socrates_write_scope(
    project_root: Path, session_id: str | None, thread_id: str | None,
) -> Iterator[None]:
    """Keep the ownership check valid during a task-local write outside SQLite."""
    if thread_id is None:
        yield
        return
    if session_id is None:
        raise ValueError("A task ID is required when providing a Socrates chat ID")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            _require_socrates_owner(connection, session_id, thread_id)
            yield
    finally:
        connection.close()


def _derive_task_action(connection: sqlite3.Connection, session_id: str, *, project_root: Path | None = None) -> dict[str, Any]:
    """Persist the only permitted post-transition state for one task lifecycle."""
    escalated = connection.execute(
        "SELECT 1 FROM guard_failures AS failure WHERE session_id=? AND status='escalated' "
        "AND NOT EXISTS (SELECT 1 FROM guard_resolutions AS resolution WHERE resolution.failure_key=failure.idempotency_key) LIMIT 1", (session_id,)
    ).fetchone()
    if escalated is not None:
        return {
            "next_action": "user-escalation",
            "status": "escalated",
            "continuation": {
                "kind": "escalated",
                "reason": "guard-escalated",
                "recommended_action": "provide-owner-direction",
            },
        }
    blocked = connection.execute(
        "SELECT 1 FROM guard_failures AS failure WHERE session_id=? AND status='blocked' "
        "AND NOT EXISTS (SELECT 1 FROM guard_resolutions AS resolution WHERE resolution.failure_key=failure.idempotency_key) LIMIT 1", (session_id,)
    ).fetchone()
    if blocked is not None:
        return {
            "next_action": "guard-blocked",
            "status": "blocked",
            "continuation": {
                "kind": "blocked",
                "reason": "guard-blocked",
                "recommended_action": "resolve-guard-blocker",
            },
        }
    steps = connection.execute(
        "SELECT rowid, step_id, status FROM task_steps WHERE session_id=? ORDER BY rowid", (session_id,)
    ).fetchall()
    step_position = next((index for index, item in enumerate(steps) if item["status"] not in {"done", "skipped"}), None)
    step = steps[step_position] if step_position is not None else None
    if step is None:
        if project_root is not None:
            capture_completion(connection, project_root, session_id)
        return {
            "next_action": "archive",
            "status": "completed",
            "continuation": {
                "kind": "completed",
                "reason": "workflow-complete",
                "recommended_action": "archive-task",
            },
        }
    # A legacy database can contain more than one in-progress row. The first open
    # workflow row is authoritative; later rows were never safely dispatched.
    for later in steps[step_position + 1:]:
        if later["status"] == "in-progress":
            connection.execute(
                "UPDATE task_steps SET status='pending' WHERE session_id=? AND step_id=?",
                (session_id, later["step_id"]),
            )
    if step["status"] == "pending":
        connection.execute(
            "UPDATE task_steps SET status='in-progress' WHERE session_id=? AND step_id=?",
            (session_id, step["step_id"]),
        )
    if step["step_id"] == "human-approval":
        continuation = _approval_continuation(project_root, session_id)
        return {
            "next_action": "owner-approval",
            "status": "awaiting-owner-approval",
            "continuation": continuation,
        }
    return {
        "next_action": step["step_id"],
        "status": "active",
        "continuation": {"kind": "resume", "step_id": step["step_id"]},
    }


def _initial_task_action(connection: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Describe an unclaimed lifecycle without changing its workflow rows."""
    step = connection.execute(
        "SELECT step_id FROM task_steps WHERE session_id=? AND status NOT IN ('done', 'skipped') ORDER BY rowid LIMIT 1",
        (session_id,),
    ).fetchone()
    if step is None:
        return {"next_action": "archive", "status": "completed", "continuation": {"kind": "completed", "reason": "workflow-complete", "recommended_action": "archive-task"}}
    return {
        "next_action": step["step_id"],
        "status": "active",
        "continuation": {"kind": "resume", "step_id": step["step_id"]},
    }


def advance_task_step(
    project_root: Path, session_id: str, step_id: str, status: str,
    closure_artifact: str | None = None, closure_reason: str | None = None,
    *, thread_id: str | None = None,
) -> dict[str, Any]:
    """Socrates-only durable checklist transition; steps may only move forward."""
    if not _safe_identifier(session_id) or not _safe_identifier(step_id) or status not in {"in-progress", "done", "skipped"}:
        raise ValueError("task step transition is invalid")
    closing = status in {"done", "skipped"}
    if closing:
        if not _safe_path_reference(closure_artifact or "") or not isinstance(closure_reason, str) or not closure_reason.strip():
            raise ValueError("closing a task step requires an evidence artifact and reason")
        _reject_secret_fields({"closure_reason": closure_reason})
        artifact_path = (project_root.resolve() / closure_artifact).resolve()
        if not artifact_path.is_file() or project_root.resolve() not in artifact_path.parents:
            raise ValueError("task step closure evidence artifact must exist below the project root")
    elif closure_artifact is not None or closure_reason is not None:
        raise ValueError("only a completed or skipped task step may declare closure evidence")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            _require_socrates_owner(connection, session_id, thread_id)
            row = connection.execute(
                "SELECT rowid, status FROM task_steps WHERE session_id=? AND step_id=?", (session_id, step_id)
            ).fetchone()
            if row is None:
                raise KeyError(step_id)
            # Проверка внутри того же write-boundary предшествует закрытию discovery (включая
            # skipped) и любому последующему переходу; отказ не продвигает checklist.
            if (step_id == "discovery" and closing) or step_id in workflow_steps("planned")[2:]:
                _require_new_product_mvp_approval(connection, project_root, session_id)
            if row["status"] in {"done", "skipped"}:
                if row["status"] != status:
                    raise ValueError("completed task steps are immutable")
            else:
                earlier_open = connection.execute(
                    "SELECT 1 FROM task_steps WHERE session_id=? AND rowid<? AND status NOT IN ('done', 'skipped') LIMIT 1",
                    (session_id, row["rowid"]),
                ).fetchone()
                if earlier_open is not None:
                    raise ValueError("task steps must advance in workflow order")
                if (step_id == "human-approval" and closing) or (step_id == "implementation" and row["status"] == "pending"):
                    if step_id == "human-approval" and status == "skipped":
                        raise ValueError("planned approval gate cannot be skipped")
                    readiness = implementation_readiness(project_root, session_id)
                    if not readiness["ready"]:
                        raise ValueError("Implementation requires current approval: " + "; ".join(readiness["reasons"]))
                phase = {"implementation": "freeze", "review": "review", "rollout": "root-report"}.get(step_id)
                if closing and phase and connection.execute(
                    "SELECT 1 FROM delivery_enrollments WHERE session_id=?", (session_id,),
                ).fetchone():
                    observed = _observe_delivery(connection, project_root, session_id)
                    if (status != "done" or observed["status"] != "completed"
                            or observed["report"]["phase"] != phase or delivery_guard_active(connection, session_id)):
                        raise ValueError(f"Report-driven delivery requires current completed {phase} evidence")
                connection.execute(
                    "UPDATE task_steps SET status=?, closure_artifact=?, closure_reason=? WHERE session_id=? AND step_id=?",
                    (status, closure_artifact, closure_reason, session_id, step_id),
                )
            active = _derive_task_action(connection, session_id, project_root=project_root)
            connection.execute(
                "UPDATE task_lifecycles SET next_action=?, status=? WHERE session_id=?",
                (active["next_action"], active["status"], session_id),
            )
        return {"step_id": step_id, "step_status": status, "closure_artifact": closure_artifact, **active}
    finally:
        connection.close()


def _new_product_mvp_scope(connection: sqlite3.Connection, project_root: Path, session_id: str) -> dict[str, object] | None:
    """Распознать opt-in по состоянию или старому audit trail; обычные задачи не менять."""
    lifecycle = connection.execute("SELECT 1 FROM task_lifecycles WHERE session_id=?", (session_id,)).fetchone()
    if lifecycle is None:
        return None
    records = connection.execute(
        "SELECT kind, evidence_json FROM records WHERE session_id=? AND actor='orchestrator' "
        "AND kind IN ('task-started', 'new-product-mvp-approved')", (session_id,)
    ).fetchall()
    recorded_mode = any(
        row["kind"] == "new-product-mvp-approved" or json.loads(row["evidence_json"]).get("mode") == "new-product"
        for row in records
    )
    if not recorded_mode and not new_product_context(project_root, session_id):
        return None
    return new_product_mvp_preview(project_root, session_id)


def _mvp_decision_digest(project_root: Path, session_id: str, artifact: str) -> str:
    """Связать решение с существующим evidence-файлом именно этого task package, а не чужим."""
    if not _safe_path_reference(artifact):
        raise ValueError("MVP decision requires a safe task-local evidence artifact")
    package = package_path(project_root, session_id)
    evidence = (package / "evidence").resolve()
    path = (project_root.resolve() / artifact).resolve(strict=True)
    if not evidence.is_relative_to(package) or not path.is_relative_to(evidence) or not path.is_file():
        raise ValueError("MVP decision artifact must exist inside this task's evidence directory")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _require_new_product_mvp_approval(connection: sqlite3.Connection, project_root: Path, session_id: str) -> dict[str, object] | None:
    """Return the approved contract for lifecycle or delegation checks."""
    scope = _new_product_mvp_scope(connection, project_root, session_id)
    if scope is None:
        return
    row = connection.execute(
        "SELECT evidence_json FROM records WHERE session_id=? AND kind='new-product-mvp-approved' "
        "AND actor='orchestrator' ORDER BY id DESC LIMIT 1", (session_id,)
    ).fetchone()
    message = (
        "New Product planning requires current MVP owner approval bound to mvp-scope.json; "
        "use socrates approve-mvp --preview. Legacy spec-only approval is insufficient. "
        "Record the exact prior explicit chat decision if it covers this contract; otherwise obtain "
        "an owner decision on the change. Do not ask a duplicate question."
    )
    if row is None:
        raise PermissionError(message)
    try:
        approval = json.loads(row["evidence_json"])
        if (
            not isinstance(approval, dict)
            or not all(approval.get(key) == scope[key] for key in ("task_id", "scope_artifact", "scope_sha256", "scope"))
            or approval.get("approved") is not True
            or approval.get("approved_by") != "human"
            or approval.get("approval_method") != "agent-attested-chat"
            or not isinstance(approval.get("chat_reference"), str)
            or not approval["chat_reference"].strip()
            or _mvp_decision_digest(project_root, session_id, approval.get("decision_artifact", "")) != approval.get("decision_artifact_sha256")
        ):
            raise PermissionError(message)
    except (OSError, ValueError):
        raise PermissionError(message) from None
    return scope


def attest_new_product_mvp_approval(
    project_root: Path, session_id: str, reviewed_scope_sha256: str,
    chat_reference: str, decision_artifact: str, actor: str = "orchestrator", *, thread_id: str,
) -> dict[str, Any]:
    """Record an owner decision attested by the task's claimed Socrates chat.

    An earlier explicit decision must cover the exact structured contract.
    Comparing thread IDs does not authenticate the chat or owner independently.
    """
    if actor != "orchestrator" or not _safe_identifier(session_id):
        raise ValueError("only the orchestrator may attest MVP owner approval")
    if not _safe_identifier(thread_id):
        raise ValueError("Socrates chat thread id must be safe")
    if not isinstance(chat_reference, str) or not chat_reference.strip() or len(chat_reference) > 256 or any(c in chat_reference for c in "\r\n"):
        raise ValueError("A short source chat reference is required")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            chat = connection.execute("SELECT thread_id, status FROM socrates_chats WHERE session_id=?", (session_id,)).fetchone()
            if chat is None or chat["status"] != "claimed":
                raise PermissionError("MVP owner approval requires a claimed separate Socrates chat")
            if chat["thread_id"] != thread_id:
                raise PermissionError("MVP owner approval thread id does not match the claimed Socrates chat")
            scope = _new_product_mvp_scope(connection, project_root, session_id)
            if scope is None:
                raise ValueError("MVP approval requires an existing New Product task lifecycle")
            if reviewed_scope_sha256 != scope["scope_sha256"]:
                raise ValueError(
                    "The MVP contract changed after preview; inspect the new preview and record an explicit "
                    "owner decision covering it. Reuse an existing exact decision; do not ask twice."
                )
            evidence = {
                **scope,
                "approved": True,
                "approved_by": "human",
                "approval_method": "agent-attested-chat",
                "chat_reference": chat_reference.strip(),
                "decision_artifact": decision_artifact,
                "decision_artifact_sha256": _mvp_decision_digest(project_root, session_id, decision_artifact),
            }
            _reject_secret_fields(evidence)
            connection.execute(
                "INSERT INTO records(session_id, kind, actor, summary, evidence_json) "
                "VALUES (?, 'new-product-mvp-approved', 'orchestrator', 'mvp-owner-scope-approved', ?)",
                (session_id, json.dumps(evidence, ensure_ascii=False, sort_keys=True)),
            )
            connection.execute("UPDATE sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
        return evidence
    finally:
        connection.close()


def record(project_root: Path, session_id: str, kind: str, actor: str, summary: str, evidence: dict[str, Any]) -> None:
    if actor != "orchestrator" or not all(_safe_identifier(value) for value in (session_id, kind)) or not isinstance(summary, str) or not summary.strip() or not isinstance(evidence, dict):
        raise ValueError("only the orchestrator may persist records with safe identifiers, summary, and object evidence")
    if kind == "new-product-mvp-approved":
        raise ValueError("MVP owner approval must use the claimed Socrates attestation operation")
    if kind == "guard-retry-succeeded" or kind.startswith("guard-retry-abandon"):
        raise ValueError("Guard retry transitions must use the claimed Socrates operation")
    if kind in {"socrates-chat-claimed", "socrates-chat-transferred"}:
        raise ValueError("Socrates ownership records require the dedicated claim or transfer operation")
    _reject_secret_fields({"summary": summary, "evidence": evidence})
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        connection.execute(
            "INSERT INTO records(session_id, kind, actor, summary, evidence_json) VALUES (?, ?, ?, ?, ?)",
            (session_id, kind, actor, summary, json.dumps(evidence, ensure_ascii=False, sort_keys=True)),
        )
        connection.execute("UPDATE sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
        connection.commit()
    finally:
        connection.close()


def submit_request(
    project_root: Path, request: dict[str, Any], actor: str = "orchestrator", *,
    thread_id: str | None = None,
) -> bool:
    """Queue one bounded, project-local delegation request; duplicate retries are harmless."""
    if actor != "orchestrator" or not _valid_request(request):
        raise ValueError("only the orchestrator may submit a valid delegation request")
    _reject_secret_fields(request)
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        if thread_id is not None:
            connection.execute("BEGIN IMMEDIATE")
            _require_socrates_owner(connection, request["session_id"], thread_id)
        payload = dict(request)
        if request["agent"] == "plan":
            scope = _require_new_product_mvp_approval(connection, project_root, request["session_id"])
            if scope is not None:
                if request["scope_artifact"] != scope["scope_artifact"] or request["task_id"] != request["session_id"]:
                    raise ValueError("New Product Plan request requires this task's authoritative mvp-scope.json scope_artifact")
                # Reapproval must not rebind an already queued request to a new scope.
                payload["_new_product_mvp_scope_sha256"] = scope["scope_sha256"]
        cursor = connection.execute(
            "INSERT INTO delegation_requests(idempotency_key, session_id, agent, payload_json) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(idempotency_key) DO NOTHING",
            (request["idempotency_key"], request["session_id"], request["agent"], json.dumps(payload, ensure_ascii=False, sort_keys=True)),
        )
        connection.commit()
        return cursor.rowcount == 1
    finally:
        connection.close()


def pending_requests(project_root: Path, session_id: str) -> list[dict[str, Any]]:
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        rows = connection.execute(
            "SELECT request.idempotency_key, request.agent, request.payload_json, request.status, request.created_at "
            "FROM delegation_requests AS request WHERE request.session_id=? "
            "AND request.status IN ('pending', 'dispatched') "
            "AND NOT EXISTS (SELECT 1 FROM result_outbox AS result WHERE result.request_id=request.idempotency_key) "
            "ORDER BY request.id", (session_id,)
        ).fetchall()
        requests = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            diagnostic = None
            if row["agent"] == "plan" and row["status"] == "pending":
                diagnostic = _new_product_plan_request_diagnostic(connection, project_root, session_id, payload)
            payload.pop("_new_product_mvp_scope_sha256", None)
            item = {"idempotency_key": row["idempotency_key"], "agent": row["agent"], "status": row["status"], "payload": payload, "created_at": row["created_at"]}
            if diagnostic is not None:
                item["dispatch_guard"] = diagnostic
            requests.append(item)
        return requests
    finally:
        connection.close()


def _new_product_plan_request_diagnostic(
    connection: sqlite3.Connection, project_root: Path, session_id: str, payload: dict[str, Any],
) -> dict[str, str] | None:
    """Diagnose an undispatched plan request without changing its stored status."""
    try:
        approval_current = True
        try:
            scope = _require_new_product_mvp_approval(connection, project_root, session_id)
        except PermissionError:
            approval_current = False
            # Distinguish stale scope from missing approval without granting dispatch.
            scope = _new_product_mvp_scope(connection, project_root, session_id)
        if scope is None:
            return None
        if (
            payload.get("_new_product_mvp_scope_sha256") != scope["scope_sha256"]
            or payload.get("scope_artifact") != scope["scope_artifact"]
            or payload.get("task_id") != session_id
        ):
            return {"state": "obsolete", "reason": "mvp-scope-pin-mismatch", "recommended_action": "replace-plan-request"}
        if not approval_current:
            return {"state": "blocked", "reason": "mvp-owner-approval-required", "recommended_action": "record-exact-owner-decision"}
    except (OSError, ValueError):
        return {"state": "blocked", "reason": "mvp-scope-unavailable", "recommended_action": "inspect-mvp-scope-preview"}
    return None


def mark_request_dispatched(
    project_root: Path, idempotency_key: str, actor: str = "orchestrator", *,
    session_id: str | None = None, thread_id: str | None = None, delivery_attempt: str | None = None,
) -> bool:
    """Record one hand-off without changing the request's immutable scope payload."""
    if actor != "orchestrator" or not _safe_identifier(idempotency_key):
        raise ValueError("only the orchestrator may dispatch a safe request identifier")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status, agent, session_id, payload_json FROM delegation_requests WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if row is None:
                raise KeyError(idempotency_key)
            if session_id is not None and row["session_id"] != session_id:
                raise ValueError("request does not belong to this Socrates session")
            if thread_id is not None:
                _require_socrates_owner(connection, row["session_id"], thread_id)
            if row["status"] == "dispatched":
                return False
            if row["agent"] in {"dev", "review"} and connection.execute(
                "SELECT 1 FROM delivery_enrollments WHERE session_id=?", (row["session_id"],),
            ).fetchone():
                from .socrates import require_specialist_reservation

                require_specialist_reservation(
                    connection, project_root, row["session_id"], row["agent"],
                    idempotency_key, thread_id, delivery_attempt,
                )
                connection.execute("UPDATE delivery_attempts SET started=1 WHERE session_id=? AND action_key=?",
                                   (row["session_id"], delivery_attempt))
            elif delivery_attempt is not None:
                raise ValueError("Delivery reservation provided for an unenrolled request")
            if row["agent"] == "plan":
                diagnostic = _new_product_plan_request_diagnostic(
                    connection, project_root, row["session_id"], json.loads(row["payload_json"]),
                )
                if diagnostic is not None:
                    raise PermissionError(
                        "New Product Plan request is {state}: {reason}; "
                        "{recommended_action}. Socrates must replace obsolete requests with a fresh "
                        "idempotency key after recording the exact owner decision; no duplicate owner approval."
                        .format(**diagnostic)
                    )
            baseline = output_baseline(project_root, json.loads(row["payload_json"]))
            connection.execute(
                "INSERT INTO journal_output_baselines(request_id, baseline_json) VALUES (?, ?)",
                (idempotency_key, json.dumps(baseline, sort_keys=True)),
            )
            connection.execute(
                "UPDATE delegation_requests SET status='dispatched', dispatched_at=CURRENT_TIMESTAMP WHERE idempotency_key=?",
                (idempotency_key,),
            )
        return True
    finally:
        connection.close()


def submit_result(project_root: Path, result: dict[str, Any]) -> bool:
    """Durably enqueue a specialist result. Duplicate retries are harmless."""
    required = {"idempotency_key", "request_id", "session_id", "agent", "summary", "artifacts", "findings", "decisions"}
    if not isinstance(result, dict) or set(result) != required:
        raise ValueError("result does not satisfy the delegation-result contract")
    if not all(_safe_identifier(result[field]) for field in ("idempotency_key", "request_id", "session_id")) or not isinstance(result["summary"], str) or not result["summary"].strip():
        raise ValueError("result does not satisfy the delegation-result contract")
    if result["agent"] not in CANONICAL_AGENTS - {"orchestrator"} or not _valid_result_items(result):
        raise ValueError("result does not satisfy the delegation-result contract")
    _reject_secret_fields(result)
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            request = connection.execute(
                "SELECT session_id, agent, status FROM delegation_requests WHERE idempotency_key=?", (result["request_id"],)
            ).fetchone()
            if request is None or request["status"] != "dispatched":
                raise ValueError("result requires a matching dispatched delegation request")
            if request["session_id"] != result["session_id"] or request["agent"] != result["agent"]:
                raise ValueError("result does not match the delegated session or agent")
            cursor = connection.execute(
                "INSERT INTO result_outbox(idempotency_key, request_id, session_id, agent, payload_json) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(idempotency_key) DO NOTHING",
                (result["idempotency_key"], result["request_id"], result["session_id"], result["agent"], json.dumps(result, ensure_ascii=False, sort_keys=True)),
            )
        return cursor.rowcount == 1
    finally:
        connection.close()


def acknowledge_result(
    project_root: Path, idempotency_key: str, actor: str = "orchestrator", *,
    session_id: str | None = None, thread_id: str | None = None,
) -> bool:
    """Atomically persist a queued result and mark it acknowledged by the orchestrator."""
    if actor != "orchestrator" or not _safe_identifier(idempotency_key):
        raise ValueError("only the orchestrator may acknowledge a safe result identifier")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT session_id, agent, payload_json, status FROM result_outbox WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if row is None:
                raise KeyError(idempotency_key)
            if session_id is not None and row["session_id"] != session_id:
                raise ValueError("result does not belong to this Socrates session")
            if thread_id is not None:
                _require_socrates_owner(connection, row["session_id"], thread_id)
            if row["status"] == "acknowledged":
                return False
            payload = json.loads(row["payload_json"])
            baseline = connection.execute(
                "SELECT request.payload_json, baseline.baseline_json FROM delegation_requests AS request "
                "JOIN journal_output_baselines AS baseline ON baseline.request_id=request.idempotency_key "
                "WHERE request.idempotency_key=? AND request.status='dispatched' AND request.session_id=? AND request.agent=?",
                (payload["request_id"], row["session_id"], row["agent"]),
            ).fetchone()
            if baseline is not None and any("sha256" in artifact for artifact in payload["artifacts"]):
                outputs = verify_outputs(
                    project_root, payload, json.loads(baseline["payload_json"]), json.loads(baseline["baseline_json"]),
                )
                if outputs:
                    connection.execute(
                        "INSERT INTO journal_contribution_proofs(result_id, evidence_json) VALUES (?, ?)",
                        (idempotency_key, json.dumps(outputs, sort_keys=True)),
                    )
            connection.execute(
                "INSERT INTO records(session_id, kind, actor, summary, evidence_json) VALUES (?, ?, ?, ?, ?)",
                (row["session_id"], "agent-result", actor, payload["summary"], row["payload_json"]),
            )
            connection.execute(
                "UPDATE result_outbox SET status='acknowledged', acknowledged_at=CURRENT_TIMESTAMP WHERE idempotency_key=?",
                (idempotency_key,),
            )
            connection.execute("UPDATE sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (row["session_id"],))
        return True
    finally:
        connection.close()


def pending_results(project_root: Path, session_id: str) -> list[dict[str, Any]]:
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        rows = connection.execute(
            "SELECT idempotency_key, agent, payload_json, created_at FROM result_outbox "
            "WHERE session_id=? AND status='pending' ORDER BY id", (session_id,)
        ).fetchall()
    finally:
        connection.close()
    return [{"idempotency_key": row["idempotency_key"], "agent": row["agent"], "payload": json.loads(row["payload_json"]), "created_at": row["created_at"]} for row in rows]


@contextmanager
def _restore_read(project_root: Path, session_id: str) -> Iterator[tuple[sqlite3.Connection, Path, sqlite3.Row]]:
    path = database_path(project_root)
    if not path.is_file():
        raise FileNotFoundError(f"Project memory database does not exist: {path}")
    # The existence check is only for diagnostics. SQLite must not create a
    # replacement database if the file disappears before open.
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        _require_current_schema_connection(connection)
        session = connection.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if session is None:
            raise KeyError(session_id)
        yield connection, path, session
    finally:
        connection.close()


def _restore_lifecycle_rows(
    connection: sqlite3.Connection, session_id: str,
) -> tuple[sqlite3.Row | None, sqlite3.Row | None, list[sqlite3.Row]]:
    lifecycle = connection.execute(
        "SELECT task_package, next_action, status, started_at, resumed_at FROM task_lifecycles WHERE session_id=?", (session_id,),
    ).fetchone()
    chat = connection.execute(
        "SELECT thread_id, client, status, created_at, claimed_at FROM socrates_chats WHERE session_id=?", (session_id,),
    ).fetchone()
    steps = connection.execute(
        "SELECT step_id, status, closure_artifact, closure_reason FROM task_steps WHERE session_id=? ORDER BY rowid", (session_id,),
    ).fetchall()
    return lifecycle, chat, steps


def _restore_lifecycle_payload(
    lifecycle: sqlite3.Row | None, project_root: Path, session_id: str,
) -> dict[str, Any] | None:
    if lifecycle is None:
        return None
    payload = dict(lifecycle)
    payload["continuation"] = _continuation_from_lifecycle(payload, project_root, session_id)
    return payload


def restore(project_root: Path, session_id: str) -> dict[str, Any]:
    with _restore_read(project_root, session_id) as (connection, _, session):
        rows = connection.execute(
            "SELECT kind, actor, summary, evidence_json, created_at FROM records WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        failures = connection.execute(
            "SELECT idempotency_key, incident_id, taxonomy, guard, evidence_artifact, policy, status, created_at "
            "FROM guard_failures WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        outcomes = connection.execute(
            "SELECT idempotency_key, failure_key, guard, outcome, attempt, evidence_artifact, created_at "
            "FROM guard_outcomes WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        resolutions = connection.execute(
            "SELECT failure_key, owner_direction, evidence_artifact, resolved_at FROM guard_resolutions "
            "WHERE session_id=? ORDER BY resolved_at", (session_id,)
        ).fetchall()
        lifecycle, socrates_chat, steps = _restore_lifecycle_rows(connection, session_id)
    return {
        "session": dict(session),
        "records": [{**dict(row), "evidence": json.loads(row["evidence_json"])} for row in rows],
        "guard_failures": [dict(row) for row in failures],
        "guard_outcomes": [dict(row) for row in outcomes],
        "guard_resolutions": [dict(row) for row in resolutions],
        "lifecycle": _restore_lifecycle_payload(lifecycle, project_root, session_id),
        "socrates_chat": dict(socrates_chat) if socrates_chat is not None else None,
        "steps": [dict(row) for row in steps],
    }


def observe_task_memory(
    project_root: Path, session_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    """Read the same lifecycle and chat as restore, without loading unrelated history."""
    with _restore_read(project_root, session_id) as (connection, path, _):
        lifecycle, chat, steps = _restore_lifecycle_rows(connection, session_id)
        observation = _observe_continuation(connection, path, session_id, lifecycle, chat, steps)
        observation["delivery"] = _observe_delivery(connection, project_root, session_id)
    return _restore_lifecycle_payload(lifecycle, project_root, session_id), dict(chat) if chat is not None else None, observation


# Separate from the general checklist: a rollout pointer is not proof of delivery.
DELIVERY_PHASES = ("implementation", "freeze", "review", "publish", "pr", "merge", "sync", "cleanup", "root-report")


@contextmanager
def delivery_write(project_root: Path, session_id: str, client: str, thread_id: str) -> Iterator[tuple[sqlite3.Connection, dict]]:
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            claim = delivery_claim(connection, session_id)
            if claim is None or (claim["client"], claim["thread_id"]) != (client, thread_id):
                raise PermissionError("Delivery writes require the current verified Socrates claim")
            yield connection, claim
    finally:
        connection.close()


def delivery_claim(connection: sqlite3.Connection, session_id: str) -> dict | None:
    chat = connection.execute("SELECT * FROM socrates_chats WHERE session_id=?", (session_id,)).fetchone()
    record = connection.execute(
        "SELECT id, kind, actor, summary, evidence_json FROM records WHERE session_id=? "
        "AND kind IN ('socrates-chat-claimed', 'socrates-chat-transferred') ORDER BY id DESC LIMIT 1", (session_id,),
    ).fetchone()
    if (chat is None or chat["status"] != "claimed" or chat["client"] not in ("codex", "copilot", "claude")
            or not _safe_identifier(chat["thread_id"]) or record is None
            or not _claim_record_matches(record, session_id, chat["client"], chat["thread_id"])):
        return None
    return {"client": chat["client"], "thread_id": chat["thread_id"], "generation": record["id"]}


def delivery_guard_active(connection: sqlite3.Connection, session_id: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM guard_failures f WHERE f.session_id=? AND "
        "(f.status IN ('open','blocked','escalated') OR (f.status='retrying' AND EXISTS "
        "(SELECT 1 FROM guard_incidents_v16 i WHERE i.session_id=f.session_id AND i.guard=f.guard "
        "AND i.incident_id=f.incident_id AND i.status='retrying'))) "
        "AND NOT EXISTS (SELECT 1 FROM guard_resolutions WHERE failure_key=f.idempotency_key)", (session_id,),
    ).fetchone() is not None


def delivery_intent(connection: sqlite3.Connection, session_id: str, phase: str) -> dict | None:
    row = connection.execute("SELECT intent_json FROM delivery_attempts WHERE session_id=? AND phase=?",
                             (session_id, phase)).fetchone()
    return json.loads(row["intent_json"]) if row is not None else None


def read_delivery_intent(project_root: Path, session_id: str, phase: str) -> dict | None:
    with _restore_read(project_root, session_id) as (connection, _, _session):
        return delivery_intent(connection, session_id, phase)


def delivery_authority_event(connection: sqlite3.Connection, session_id: str) -> dict | None:
    row = connection.execute(
        "SELECT sequence, payload_json FROM delivery_authority_events WHERE session_id=? ORDER BY sequence DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    return {**json.loads(row["payload_json"]), "sequence": row["sequence"]} if row is not None else None


def check_delivery_enrollment(connection: sqlite3.Connection, session_id: str, revision: dict,
                              binding_sha256: str) -> None:
    row = connection.execute("SELECT * FROM delivery_enrollments WHERE session_id=?", (session_id,)).fetchone()
    if (row is None or json.loads(row["revision_json"]) != revision or row["binding_sha256"] != binding_sha256):
        raise PermissionError("Delivery requires enrollment under the exact current revision and binding")


def delivery_revision(project_root: Path, session_id: str, *, archive: bool = False) -> dict:
    package = archived_package_path(project_root, session_id) if archive else package_path(project_root, session_id)
    revision = {}
    for name in ("kepler", "approval"):
        path = (package / f"{name}.json").resolve(strict=True)
        if path.parent != package.resolve():
            raise ValueError("Delivery revision artifacts must belong to this task")
        raw = path.read_bytes()
        revision[f"{name}_sha256"] = hashlib.sha256(raw).hexdigest()
        if name == "kepler":
            verdict = json.loads(raw)
            for field in ("spec_revision", "plan_revision"):
                if not isinstance(verdict, dict) or type(verdict.get(field)) is not int or verdict[field] < 1:
                    raise ValueError("Invalid delivery revision")
                revision[field] = verdict[field]
            if archive and verdict.get("artifact_digests") != _artifact_digests(package, _research_baseline_sha256(verdict)):
                raise ValueError("Archived reviewed artifacts changed")
    return revision


def delivery_binding_digest(project_root: Path) -> str:
    return hashlib.sha256(state_path(project_root, "fabric-binding.json").read_bytes()).hexdigest()


def delivery_evidence(project_root: Path, session_id: str, refs: Any, *, archive: bool = False) -> list[Path]:
    """Check digest-pinned evidence below this task's evidence directory."""
    project_root = project_root.resolve()
    package = package_path(project_root, session_id)
    evidence = (package / "evidence").relative_to(project_root).as_posix()
    directory = (archived_package_path(project_root, session_id) if archive else package) / "evidence"
    if not isinstance(refs, list) or len(refs) > 16:
        raise ValueError("Delivery evidence must be a bounded list of artifact references")
    paths: list[Path] = []
    for ref in refs:
        if not isinstance(ref, dict) or ref.keys() != {"path", "sha256"} or not _safe_path_reference(ref["path"]):
            raise ValueError("Invalid delivery evidence reference")
        if not ref["path"].startswith(evidence + "/"):
            raise ValueError("Delivery evidence must belong to this task")
        path = (directory / ref["path"][len(evidence) + 1:]).resolve(strict=True)
        if (directory not in path.parents or path in paths or not path.is_file() or path.stat().st_size > 4_000_000
                or hashlib.sha256(path.read_bytes()).hexdigest() != ref["sha256"]):
            raise ValueError("Delivery evidence is duplicated, escapes the task, or has changed")
        paths.append(path)
    return paths


def delivery_reports(connection: sqlite3.Connection, session_id: str) -> list[dict]:
    rows = connection.execute(
        "SELECT sequence, payload_json FROM delivery_reports WHERE session_id=? ORDER BY sequence", (session_id,),
    )
    return [{**json.loads(row["payload_json"]), "sequence": row["sequence"]} for row in rows]


def _observe_delivery(connection: sqlite3.Connection, project_root: Path, session_id: str) -> dict:
    claim = delivery_claim(connection, session_id)
    reports = delivery_reports(connection, session_id)
    report = reports[-1] if reports else None
    attempts = connection.execute("SELECT * FROM delivery_attempts WHERE session_id=?", (session_id,)).fetchall()
    completed = {r["attempt"] for r in reports if r["status"] == "completed"}
    unresolved = next(({"phase": row["phase"], "action_key": row["action_key"], "state": "possibly-sent"}
                       for row in attempts if row["action_key"] not in completed), None)
    enrolled = connection.execute("SELECT 1 FROM delivery_enrollments WHERE session_id=?", (session_id,)).fetchone() is not None
    result = {"status": "unknown", "reason": "no-phase-report", "report": report, "enrolled": enrolled,
              "claim": claim, "revision": None, "unresolved_attempt": unresolved,
              "next_action": None, "root_receipt": "unconfirmed"}
    driver = connection.execute("SELECT calls, expires_at, exhausted, stop_json FROM delivery_drivers WHERE session_id=?",
                                (session_id,)).fetchone()
    if driver is not None:
        result["driver"] = {"calls": driver["calls"], "expires_at": driver["expires_at"],
                            "exhausted": bool(driver["exhausted"]),
                            "stop": json.loads(driver["stop_json"]) if driver["stop_json"] is not None else None}
    try:
        archive = archived_package_path(project_root, session_id).is_dir()
        result["revision"] = delivery_revision(project_root, session_id, archive=archive)
        if report is None:
            return result
        if (claim is None or report["claim"] != claim or report["revision"] != result["revision"]
                or report["binding_sha256"] != delivery_binding_digest(project_root)):
            raise ValueError("claim-or-revision-changed")
        if not archive:
            readiness = implementation_readiness(project_root, session_id)
            if not readiness["ready"] or readiness.get("decision_source") != "human":
                raise ValueError("owner-readiness-changed")
        # Recheck the last accepted proof in every phase, not a historical status
        # that may already have been replaced by stronger evidence.
        for item in {r["phase"]: r for r in reports}.values():
            delivery_evidence(project_root, session_id, item["evidence"], archive=archive)
            if "machine_evidence" in item:
                observed = hashlib.sha256(json.dumps(item["facts"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                if item["machine_evidence"] != {"attempt": item["attempt"], "facts_sha256": observed}:
                    raise ValueError("Machine evidence changed")
        for row in attempts:
            intent = json.loads(row["intent_json"])
            delivery_evidence(project_root, session_id, intent["evidence"], archive=archive)
    except (OSError, ValueError, AttributeError, TypeError):
        if report is not None:
            result.update(status="stale", reason="claim-revision-or-evidence-changed",
                          next_action="reconcile-with-current-claim")
        return result
    result.update(status=report["status"], reason=report.get("reason"), next_action=report.get("next_action"))
    latest_by_phase = {r["phase"]: r for r in reports}
    merged = latest_by_phase.get("merge", {})
    if merged.get("status") == "completed":
        result["integration"] = {"report_id": merged["report_id"], "facts": merged["facts"],
                                 "sync": latest_by_phase.get("sync", {}).get("status", "not-reported"),
                                 "cleanup": latest_by_phase.get("cleanup", {}).get("status", "not-reported")}
    if report["status"] == "completed":
        result["next_action"] = next((p for p in DELIVERY_PHASES if latest_by_phase.get(p, {}).get("status") != "completed"),
                                     "root-read-and-report")
    elif unresolved is not None and report["status"] == "in-progress":
        result["next_action"] = "reconcile-reserved-action"
    if delivery_guard_active(connection, session_id) and report["phase"] != "root-report":
        result["next_action"] = "inspect-guard-before-progression"
    return result


def _observe_continuation(
    connection: sqlite3.Connection, path: Path, session_id: str, lifecycle: sqlite3.Row | None,
    chat: sqlite3.Row | None, steps: list[sqlite3.Row],
) -> dict[str, Any]:
    def result(status: str, reason: str, key: str | None = None) -> dict[str, Any]:
        return {"schema_version": 1, "comparison_key": key, "status": status, "reason": reason}

    if lifecycle is None:
        return result("inconsistent", "missing-lifecycle")
    status, action = lifecycle["status"], lifecycle["next_action"]
    # Mirror the escalation-before-block precedence without deriving or advancing state.
    guard = connection.execute(
        "SELECT status FROM guard_failures AS failure WHERE session_id=? AND status IN ('blocked', 'escalated') "
        "AND NOT EXISTS (SELECT 1 FROM guard_resolutions AS resolution WHERE resolution.failure_key=failure.idempotency_key) "
        "ORDER BY CASE status WHEN 'escalated' THEN 0 ELSE 1 END LIMIT 1", (session_id,),
    ).fetchone()
    if guard is not None:
        guard_status = guard["status"]
        guard_action = "user-escalation" if guard_status == "escalated" else "guard-blocked"
        if (status, action) != (guard_status, guard_action):
            return result("inconsistent", f"guard-{guard_status}-disagrees-with-lifecycle")
        return result(guard_status, f"guard-{guard_status}")
    if status in {"blocked", "escalated"}:
        return result("inconsistent", "missing-unresolved-guard")

    step = next((row for row in steps if row["status"] not in {"done", "skipped"}), None)
    if status == "completed":
        if step is not None or action not in {"archive", "archived"}:
            return result("inconsistent", "terminal-lifecycle-disagrees-with-checklist")
        return result("terminal", "workflow-archived" if action == "archived" else "workflow-complete")
    if step is None or not _safe_identifier(step["step_id"]):
        return result("inconsistent", "missing-or-invalid-open-step")
    if status == "awaiting-owner-approval":
        if (action, step["step_id"], step["status"]) != ("owner-approval", "human-approval", "in-progress"):
            return result("inconsistent", "approval-gate-disagrees-with-checklist")
        return result("approval-gate", "use spec approve <project> <task-id> --preview")

    if chat is None or chat["status"] == "awaiting-claim":
        if (status != "active" or action not in {"awaiting-socrates-chat", step["step_id"]}
                or (chat is not None and (chat["thread_id"] is not None or chat["client"] is not None))):
            return result("inconsistent", "unclaimed-binding-disagrees-with-lifecycle")
        return result("unclaimed", "separate-socrates-chat-required")
    if step["step_id"] == "human-approval":
        return result("inconsistent", "approval-gate-disagrees-with-lifecycle")
    if (status, action, step["status"]) != ("active", step["step_id"], "in-progress"):
        return result("inconsistent", "open-phase-disagrees-with-lifecycle")

    client, thread_id = chat["client"], chat["thread_id"]
    if chat["status"] != "claimed" or not _safe_identifier(thread_id) or client not in ("codex", "copilot", "claude"):
        return result("inconsistent", "invalid-or-clientless-claim")
    if connection.execute(
        "SELECT 1 FROM socrates_chats WHERE thread_id=? AND session_id<>? LIMIT 1", (thread_id, session_id),
    ).fetchone() is not None:
        return result("inconsistent", "conflicting-chat-binding")
    latest = connection.execute(
        "SELECT id, kind, actor, summary, evidence_json FROM records WHERE session_id=? "
        "AND kind IN ('socrates-chat-claimed', 'socrates-chat-transferred') ORDER BY id DESC LIMIT 1", (session_id,),
    ).fetchone()
    if latest is None:
        return result("inconsistent", "missing-claim-generation")
    if not _claim_record_matches(latest, session_id, client, thread_id):
        return result("inconsistent", "invalid-or-mismatched-latest-claim-record")
    # The canonical database path scopes this to its project; it does not
    # identify a replacement/rollback of the same database or authenticate a client.
    identity = [path.as_uri(), session_id, client, thread_id, latest["id"], step["step_id"]]
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode("utf-8")).hexdigest()
    return result("open-phase", "live-continuation-unavailable", key)


def _claim_record_matches(record: sqlite3.Row, session_id: str, client: str, thread_id: str) -> bool:
    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate ownership evidence field")
        return fields

    if type(record["id"]) is not int or record["id"] <= 0 or record["actor"] != "orchestrator" or record["summary"] != record["kind"]:
        return False
    try:
        evidence = json.loads(record["evidence_json"], object_pairs_hook=unique_fields)
    except (TypeError, ValueError, RecursionError):
        return False
    if not isinstance(evidence, dict) or evidence.get("client") != client or evidence.get("thread_id") != thread_id:
        return False
    if record["kind"] == "socrates-chat-claimed":
        return set(evidence) == {"client", "thread_id"}
    base_fields = {"session_id", "old_thread_id", "old_client", "thread_id", "client", "next_action", "status"}
    envelope_fields = {"project_root", "previewed_at", "artifacts", "work_sha256", "preview_sha256"}
    legacy_fields = base_fields | envelope_fields
    verified_fields = legacy_fields | {"verified_old_client", "source_client_verification"}
    attestation_fields = {"decision_reference", "approval_method", "source_quiescent", "destination_verified"}
    allowed_fields = (legacy_fields, verified_fields, legacy_fields | attestation_fields, verified_fields | attestation_fields)
    if (
        set(evidence) not in allowed_fields
        or evidence["session_id"] != session_id
        or client not in ("codex", "copilot")
        or not _safe_identifier(evidence["old_thread_id"])
        or evidence["old_thread_id"] == thread_id
        or evidence["old_client"] not in (None, "codex", "copilot", "claude")
        or not isinstance(evidence["project_root"], str)
        or type(evidence["previewed_at"]) is not int
        or not isinstance(evidence["artifacts"], dict)
        or not isinstance(evidence["work_sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", evidence["work_sha256"])
        or not isinstance(evidence["preview_sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", evidence["preview_sha256"])
    ):
        return False
    has_verified_fields = "verified_old_client" in evidence
    if has_verified_fields:
        verified_old_client = evidence["verified_old_client"]
        source_verification = evidence["source_client_verification"]
        if (not isinstance(verified_old_client, str) or verified_old_client not in ("codex", "copilot")
                or (evidence["old_client"] is not None and verified_old_client != evidence["old_client"])):
            return False
        if evidence["old_client"] is None:
            if (not isinstance(source_verification, dict)
                    or set(source_verification) != {"client", "reference"}
                    or source_verification.get("client") != verified_old_client
                    or not isinstance(source_verification.get("reference"), str)
                    or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/#-]{0,255}", source_verification["reference"])):
                return False
        elif source_verification is not None:
            if (not isinstance(source_verification, dict)
                    or set(source_verification) != {"client", "reference"}
                    or source_verification.get("client") != verified_old_client
                    or not isinstance(source_verification.get("reference"), str)
                    or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/#-]{0,255}", source_verification["reference"])):
                return False
    if "decision_reference" in evidence and (
        evidence["approval_method"] != "operator-attested-chat"
        or evidence["source_quiescent"] is not True
        or evidence["destination_verified"] is not True
        or not isinstance(evidence["decision_reference"], str)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/#-]{0,255}", evidence["decision_reference"])
    ):
        return False
    preview_payload = {
        key: value for key, value in evidence.items()
        if key not in {"preview_sha256", *attestation_fields}
    }
    try:
        computed_preview = hashlib.sha256(json.dumps(preview_payload, sort_keys=True).encode()).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return False
    if computed_preview != evidence["preview_sha256"]:
        return False
    # The transfer captures a historical lifecycle pair, not the current phase.
    status, action = evidence["status"], evidence["next_action"]
    if status == "active":
        return _safe_identifier(action) and action not in {
            "awaiting-socrates-chat", "human-approval", "owner-approval",
            "guard-blocked", "user-escalation", "archive", "archived",
        }
    return (status, action) in (
        ("awaiting-owner-approval", "owner-approval"),
        ("blocked", "guard-blocked"),
        ("escalated", "user-escalation"),
    )


def _approval_continuation(project_root: Path | None, session_id: str) -> dict[str, str]:
    try:
        delegated = project_root is not None and delegation_preview(project_root, session_id)["state"] == "active"
    except (ValueError, OSError):
        delegated = False
    if delegated:
        return {"kind": "await-root-approval", "reason": "root-approval-required", "recommended_action": "request-root-decision"}
    return {"kind": "await-owner-approval", "reason": "owner-approval-required", "recommended_action": "approve-reviewed-package"}


def _continuation_from_lifecycle(lifecycle: dict[str, Any], project_root: Path | None = None, session_id: str = "") -> dict[str, str]:
    """Explain a persisted lifecycle state without changing durable task data."""
    status = lifecycle.get("status")
    next_action = lifecycle.get("next_action")
    if status == "awaiting-owner-approval":
        return _approval_continuation(project_root, session_id)
    if status == "blocked":
        return {"kind": "blocked", "reason": "guard-blocked", "recommended_action": "resolve-guard-blocker"}
    if status == "escalated":
        return {"kind": "escalated", "reason": "guard-escalated", "recommended_action": "provide-owner-direction"}
    if status == "completed" and next_action == "archived":
        return {"kind": "archived", "reason": "workflow-archived", "recommended_action": "start-next-task"}
    if status == "completed":
        return {"kind": "completed", "reason": "workflow-complete", "recommended_action": "archive-task"}
    if next_action == "awaiting-socrates-chat":
        return {
            "kind": "await-socrates-claim",
            "reason": "separate-socrates-chat-required",
            "recommended_action": "claim-separate-socrates-chat",
        }
    return {"kind": "resume", "step_id": str(next_action)}


def _guard_retry_success_records(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Reject malformed reserved records instead of guessing recovery authority."""
    expected = {"session_id", "thread_id", "idempotency_key", "guard", "incident_id", "failure_key", "evidence_artifact", "evidence_sha256"}
    result = []
    for row in connection.execute("SELECT session_id, evidence_json FROM records WHERE kind='guard-retry-succeeded'"):
        try:
            value = json.loads(row["evidence_json"])
            valid = (isinstance(value, dict) and set(value) == expected
                     and all(_safe_identifier(value[name]) for name in ("session_id", "thread_id", "idempotency_key", "guard", "incident_id", "failure_key"))
                     and _safe_path_reference(value["evidence_artifact"])
                     and isinstance(value["evidence_sha256"], str)
                     and re.fullmatch(r"[0-9a-f]{64}", value["evidence_sha256"]) is not None
                     and value["session_id"] == row["session_id"])
        except (TypeError, ValueError, KeyError):
            valid = False
        if not valid:
            raise ValueError("Malformed Guard retry success record; manual recovery required")
        result.append(value)
    return result


def _guard_abandon_records(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Read strictly shaped, reserved abandonment tombstones."""
    expected = {"session_id", "thread_id", "idempotency_key", "guard", "incident_id", "failure_key", "grant_id", "grant_sha256", "decision_id", "decision_sha256", "evidence_artifact", "evidence_sha256"}
    found = []
    keys = set()
    incidents = set()
    for row in connection.execute("SELECT session_id, evidence_json FROM records WHERE kind='guard-retry-abandoned'"):
        try:
            value = json.loads(row["evidence_json"])
            valid = (isinstance(value, dict) and set(value) == expected and value["session_id"] == row["session_id"]
                     and all(_safe_identifier(value[k]) for k in ("session_id", "thread_id", "idempotency_key", "guard", "incident_id", "failure_key", "grant_id", "decision_id"))
                     and _safe_path_reference(value["evidence_artifact"])
                     and all(isinstance(value[k], str) and re.fullmatch(r"[0-9a-f]{64}", value[k]) for k in ("evidence_sha256", "grant_sha256", "decision_sha256")))
            key = value["idempotency_key"]
            incident = (value["session_id"], value["guard"], value["incident_id"])
            valid = valid and key not in keys and incident not in incidents
        except (TypeError, ValueError, KeyError):
            valid = False
        if not valid:
            raise ValueError("Malformed Guard abandonment record; manual recovery required")
        keys.add(key)
        incidents.add(incident)
        found.append(value)
    return found


def _persist_guard_failure(
    project_root: Path,
    session_id: str,
    idempotency_key: str,
    incident_id: str,
    taxonomy: str,
    guard: str,
    evidence_artifact: str,
    policy: str,
    *, thread_id: str | None = None,
) -> dict[str, Any]:
    """Private Socrates persistence primitive; public callers use socrates.py."""
    if (
        not all(_safe_identifier(value) for value in (session_id, idempotency_key, incident_id, taxonomy, guard))
        or not _safe_path_reference(evidence_artifact)
        or policy not in {"block", "retry-then-escalate"}
    ):
        raise ValueError("Guard failure is invalid")
    root = project_root.resolve()
    artifact_path = (root / evidence_artifact).resolve()
    if not artifact_path.is_file() or root not in artifact_path.parents:
        raise ValueError("Guard failure evidence artifact must exist below the project root")
    connection = connect(root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if thread_id is not None:
                _require_socrates_owner(connection, session_id, thread_id)
            existing = connection.execute(
                "SELECT failure.idempotency_key, failure.session_id, failure.incident_id, failure.taxonomy, failure.guard, failure.evidence_artifact, "
                "failure.policy, failure.status, outcome.idempotency_key AS outcome_key, outcome.outcome, outcome.attempt "
                "FROM guard_failures AS failure LEFT JOIN guard_outcomes AS outcome ON outcome.failure_key=failure.idempotency_key "
                "WHERE failure.idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if (existing["session_id"], existing["incident_id"], existing["taxonomy"], existing["guard"], existing["evidence_artifact"], existing["policy"]) != (session_id, incident_id, taxonomy, guard, evidence_artifact, policy):
                    raise ValueError("Guard failure idempotency key conflicts with an existing record")
                action = _derive_task_action(connection, session_id, project_root=root)
                connection.execute(
                    "UPDATE task_lifecycles SET next_action=?, status=? WHERE session_id=?",
                    (action["next_action"], action["status"], session_id),
                )
                return {"created": False, "failure": _guard_failure_payload(existing), **action}
            session = connection.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                raise KeyError(session_id)
            # Completed incidents remain reserved even after their active lock is removed.
            for completed in _guard_retry_success_records(connection):
                if (completed["session_id"], completed["guard"], completed["incident_id"]) == (session_id, guard, incident_id):
                    raise ValueError("a completed Guard incident id cannot be reused")
            for abandoned in _guard_abandon_records(connection):
                if (abandoned["session_id"], abandoned["guard"], abandoned["incident_id"]) == (session_id, guard, incident_id):
                    raise ValueError("an abandoned Guard incident id cannot be reused")
            previous_incident = connection.execute(
                "SELECT status FROM guard_incidents_v16 WHERE session_id=? AND guard=? AND incident_id=?",
                (session_id, guard, incident_id),
            ).fetchone()
            if previous_incident is not None and previous_incident["status"] != "retrying":
                raise ValueError("a terminal Guard incident id cannot be reused")
            active_incident = connection.execute(
                "SELECT incident_id FROM guard_incidents_v16 WHERE session_id=? AND guard=? AND status='retrying'",
                (session_id, guard),
            ).fetchone()
            if active_incident is not None and active_incident["incident_id"] != incident_id:
                raise ValueError("a retry must retain the active Guard incident id")
            prior_failures = connection.execute(
                "SELECT COUNT(*) FROM guard_failures WHERE session_id=? AND incident_id=? AND taxonomy=? AND guard=?",
                (session_id, incident_id, taxonomy, guard),
            ).fetchone()[0]
            attempt = int(prior_failures) + 1
            outcome = "block" if policy == "block" else ("retry" if attempt < 3 else "escalate")
            status = {"retry": "retrying", "block": "blocked", "escalate": "escalated"}[outcome]
            connection.execute(
                "INSERT INTO guard_failures(idempotency_key, session_id, incident_id, taxonomy, guard, evidence_artifact, policy, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (idempotency_key, session_id, incident_id, taxonomy, guard, evidence_artifact, policy, status),
            )
            outcome_key = f"{idempotency_key}.outcome"
            connection.execute(
                "INSERT INTO guard_outcomes(idempotency_key, failure_key, session_id, guard, outcome, attempt, evidence_artifact) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (outcome_key, idempotency_key, session_id, guard, outcome, attempt, evidence_artifact),
            )
            connection.execute(
                "INSERT INTO guard_incidents_v16(session_id, guard, incident_id, status) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(session_id, guard, incident_id) DO UPDATE SET status=excluded.status",
                (session_id, guard, incident_id, status),
            )
            connection.execute(
                "INSERT INTO guard_trace_outbox(failure_key, event_json) VALUES (?, ?)",
                (
                    idempotency_key,
                    json.dumps(
                        {"idempotency_key": idempotency_key, "kind": "guard-failure", "gate": guard,
                         "task_id": session_id, "status": status, "artifacts": [evidence_artifact]},
                        ensure_ascii=False, sort_keys=True,
                    ),
                ),
            )
            connection.execute("UPDATE sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
            action = _derive_task_action(connection, session_id, project_root=root)
            connection.execute(
                "UPDATE task_lifecycles SET next_action=?, status=? WHERE session_id=?",
                (action["next_action"], action["status"], session_id),
            )
            row = connection.execute(
                "SELECT failure.idempotency_key, failure.session_id, failure.incident_id, failure.taxonomy, failure.guard, failure.evidence_artifact, "
                "failure.policy, failure.status, outcome.idempotency_key AS outcome_key, outcome.outcome, outcome.attempt "
                "FROM guard_failures AS failure JOIN guard_outcomes AS outcome ON outcome.failure_key=failure.idempotency_key "
                "WHERE failure.idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return {"created": True, "failure": _guard_failure_payload(row), **action}
    finally:
        connection.close()


def record_guard_retry_success(
    project_root: Path, session_id: str, thread_id: str, idempotency_key: str,
    guard: str, incident_id: str, failure_key: str, evidence_artifact: str,
) -> dict[str, Any]:
    """Record one evidenced successful retry and release only its exact lock.

    The record is a durable tombstone in the existing records table. Old runtimes
    cannot enforce that tombstone and must not write a recovered database.
    """
    if not all(_safe_identifier(value) for value in (session_id, thread_id, idempotency_key, guard, incident_id, failure_key)):
        raise ValueError("Guard retry success identity is invalid")
    if not _safe_path_reference(evidence_artifact):
        raise ValueError("Guard retry success evidence is invalid")
    root = project_root.resolve()
    artifact = (root / evidence_artifact).resolve()
    if not artifact.is_file() or root not in artifact.parents:
        raise ValueError("Guard retry success evidence must exist below the project root")
    evidence = {"session_id": session_id, "thread_id": thread_id, "idempotency_key": idempotency_key,
                "guard": guard, "incident_id": incident_id, "failure_key": failure_key,
                "evidence_artifact": evidence_artifact, "evidence_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
    connection = connect(root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            chat = connection.execute("SELECT thread_id, status FROM socrates_chats WHERE session_id=?", (session_id,)).fetchone()
            if chat is None or chat["status"] != "claimed" or chat["thread_id"] != thread_id:
                raise PermissionError("Guard retry success requires the claimed Socrates chat")
            for previous in _guard_retry_success_records(connection):
                if previous["idempotency_key"] == idempotency_key:
                    if previous != evidence:
                        raise ValueError("Guard retry success idempotency key conflicts with an existing record")
                    return {"created": False, **previous}
                if (previous["session_id"], previous["guard"], previous["incident_id"]) == (session_id, guard, incident_id):
                    raise ValueError("Guard retry incident is already completed")
            for abandoned in _guard_abandon_records(connection):
                if (abandoned["session_id"], abandoned["guard"], abandoned["incident_id"]) == (session_id, guard, incident_id):
                    raise ValueError("an abandoned Guard incident cannot be marked successful")
            incident = connection.execute(
                "SELECT status FROM guard_incidents_v16 WHERE session_id=? AND guard=? AND incident_id=?",
                (session_id, guard, incident_id),
            ).fetchone()
            if incident is None or incident["status"] != "retrying":
                raise ValueError("Guard incident is not the active retrying incident")
            history = connection.execute(
                "SELECT failure.idempotency_key, failure.status, failure.taxonomy, failure.policy, failure.evidence_artifact, outcome.outcome "
                "FROM guard_failures AS failure LEFT JOIN guard_outcomes AS outcome ON outcome.failure_key=failure.idempotency_key "
                "WHERE failure.session_id=? AND failure.guard=? AND failure.incident_id=? ORDER BY failure.id",
                (session_id, guard, incident_id),
            ).fetchall()
            if (not history or history[-1]["idempotency_key"] != failure_key
                    or any(row["status"] != "retrying" or row["outcome"] != "retry" for row in history)
                    or len({(row["taxonomy"], row["policy"]) for row in history}) != 1):
                raise ValueError("Guard retry success requires an unambiguous latest retry failure")
            if evidence_artifact in {row["evidence_artifact"] for row in history}:
                raise ValueError("Guard retry success requires a fresh evidence artifact")
            connection.execute(
                "INSERT INTO records(session_id, kind, actor, summary, evidence_json) VALUES (?, 'guard-retry-succeeded', 'orchestrator', 'guard-retry-succeeded', ?)",
                (session_id, json.dumps(evidence, ensure_ascii=False, sort_keys=True)),
            )
            removed = connection.execute(
                "DELETE FROM guard_incidents_v16 WHERE session_id=? AND guard=? AND incident_id=? AND status='retrying'",
                (session_id, guard, incident_id),
            )
            if removed.rowcount != 1:
                raise ValueError("Guard retry lock changed before completion")
            connection.execute("UPDATE sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
        return {"created": True, **evidence}
    finally:
        connection.close()


def guard_retry_abandon(project_root: Path, action: str, data: dict[str, Any]) -> dict[str, Any]:
    """Attest incident-specific direction or atomically abandon its retry.

    Attestations are assertions of observed chat messages, not authentication.
    """
    common = {"session_id", "thread_id", "guard", "incident_id", "failure_key", "evidence_artifact", "evidence_sha256"}
    fields = {
        "grant": common | {"grant_id", "owner_chat_reference", "root_chat_reference", "issued_at", "expires_at"},
        "decision": common | {"decision_id", "grant_id", "grant_sha256", "root_chat_reference", "issued_at", "expires_at"},
        "revoke": common | {"event_id", "grant_id", "owner_chat_reference"},
        "apply": common | {"idempotency_key", "grant_id", "grant_sha256", "decision_id", "decision_sha256"},
    }
    if action not in fields or not isinstance(data, dict) or set(data) != fields[action]:
        raise ValueError("Invalid abandonment action fields")
    hash_fields = {"grant_sha256", "decision_sha256", "evidence_sha256"}
    time_fields = {"issued_at", "expires_at"}
    for key, value in data.items():
        if key in hash_fields:
            if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise ValueError("Invalid decision digest")
        elif key not in time_fields and key != "evidence_artifact" and not _safe_identifier(value):
            raise ValueError("Invalid abandonment identifier")
    if not _safe_path_reference(data["evidence_artifact"]):
        raise ValueError("Invalid evidence path")
    root = project_root.resolve()
    def evidence_digest(path: str) -> str:
        if not _safe_path_reference(path):
            raise ValueError("Invalid evidence path")
        artifact = (root / path).resolve()
        if not artifact.is_file() or root not in artifact.parents:
            raise ValueError("Abandonment evidence must exist below project root")
        return hashlib.sha256(artifact.read_bytes()).hexdigest()
    def digest(value: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    def moment(value: str) -> datetime:
        try:
            if not isinstance(value, str) or not value.endswith("Z"):
                raise ValueError()
            parsed = datetime.fromisoformat(value[:-1] + "+00:00")
            if parsed.utcoffset() != timedelta(0):
                raise ValueError()
            return parsed
        except (ValueError, TypeError):
            raise ValueError("Invalid UTC time") from None
    payload = dict(data)
    _reject_secret_fields(payload)
    connection = connect(root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if data["evidence_sha256"] != evidence_digest(data["evidence_artifact"]):
                raise ValueError("Abandonment evidence digest does not match")
            chat = connection.execute("SELECT thread_id, status FROM socrates_chats WHERE session_id=?", (data["session_id"],)).fetchone()
            if chat is None or chat["status"] != "claimed" or chat["thread_id"] != data["thread_id"]:
                raise PermissionError("Abandonment requires the claimed Socrates chat")
            kinds = {"grant": "guard-retry-abandon-grant", "decision": "guard-retry-abandon-decision", "revoke": "guard-retry-abandon-revoke", "apply": "guard-retry-abandoned"}
            id_fields = {"grant": "grant_id", "decision": "decision_id", "revoke": "event_id", "apply": "idempotency_key"}
            records = {key: [] for key in kinds}
            for key, kind in kinds.items():
                for row in connection.execute("SELECT session_id,evidence_json FROM records WHERE kind=?", (kind,)):
                    try:
                        record = json.loads(row["evidence_json"])
                        expected = fields[key] | {"evidence_sha256"}
                        if not isinstance(record, dict) or set(record) != expected or record["session_id"] != row["session_id"]:
                            raise ValueError()
                        if not all(isinstance(record[k], str) and re.fullmatch(r"[0-9a-f]{64}", record[k]) for k in (hash_fields & set(record)) | {"evidence_sha256"}):
                            raise ValueError()
                        if not _safe_path_reference(record["evidence_artifact"]) or not all(_safe_identifier(v) for k,v in record.items() if k not in hash_fields | time_fields | {"evidence_artifact", "evidence_sha256"}):
                            raise ValueError()
                        if any(existing[id_fields[key]] == record[id_fields[key]] for existing in records[key]):
                            raise ValueError()
                        records[key].append(record)
                    except (ValueError, TypeError, KeyError):
                        raise ValueError("Malformed reserved Guard abandonment record") from None
            for previous in records[action]:
                if previous[id_fields[action]] == data[id_fields[action]]:
                    if previous != payload:
                        raise ValueError("Abandonment id conflicts with existing record")
                    return {"created": False, "sha256": digest(previous), **previous}
            now = datetime.now(timezone.utc)
            if action in {"grant", "decision"}:
                issued, expires = moment(data["issued_at"]), moment(data["expires_at"])
                if issued > now or expires <= now or expires <= issued or expires - issued > timedelta(days=7 if action == "grant" else 1):
                    raise ValueError("Abandonment authority is expired or invalid")
            if action == "grant":
                for previous in records["grant"]:
                    same_incident = all(previous[k] == data[k] for k in ("session_id", "guard", "incident_id"))
                    revoked = any(r["grant_id"] == previous["grant_id"] for r in records["revoke"])
                    if same_incident and not revoked and moment(previous["expires_at"]) > now:
                        raise ValueError("An active grant already exists for this incident")
            grant = None
            if action != "grant":
                matches = [r for r in records["grant"] if r["grant_id"] == data["grant_id"]]
                if len(matches) != 1:
                    raise ValueError("Unknown abandonment grant")
                grant = matches[0]
                if any(grant[k] != data[k] for k in ("session_id", "thread_id", "guard", "incident_id", "failure_key")):
                    raise ValueError("Grant incident scope does not match")
                if action != "revoke" and (digest(grant) != data["grant_sha256"] or evidence_digest(grant["evidence_artifact"]) != grant["evidence_sha256"] or moment(grant["issued_at"]) > now or moment(grant["expires_at"]) <= now or any(r["grant_id"] == grant["grant_id"] for r in records["revoke"])):
                    raise ValueError("Grant is changed, expired, revoked or mismatched")
                if action == "revoke" and grant["owner_chat_reference"] != data["owner_chat_reference"]:
                    raise ValueError("Revocation owner does not match grant")
            if action == "decision":
                if data["decision_id"] == data["grant_id"]:
                    raise ValueError("Decision id must differ from grant id")
                if data["root_chat_reference"] != grant["root_chat_reference"] or moment(data["issued_at"]) < moment(grant["issued_at"]) or moment(data["expires_at"]) > moment(grant["expires_at"]) or data["evidence_artifact"] == grant["evidence_artifact"]:
                    raise ValueError("Decision does not match grant")
            if action == "apply":
                matches = [r for r in records["decision"] if r["decision_id"] == data["decision_id"]]
                if len(matches) != 1:
                    raise ValueError("Unknown abandonment decision")
                decision = matches[0]
                if (digest(decision) != data["decision_sha256"] or decision["grant_id"] != data["grant_id"] or decision["grant_sha256"] != data["grant_sha256"] or decision["root_chat_reference"] != grant["root_chat_reference"] or any(decision[k] != data[k] for k in ("session_id", "thread_id", "guard", "incident_id", "failure_key")) or moment(decision["issued_at"]) > now or moment(decision["expires_at"]) <= now or moment(decision["expires_at"]) > moment(grant["expires_at"]) or evidence_digest(decision["evidence_artifact"]) != decision["evidence_sha256"]):
                    raise ValueError("Decision is changed, expired or mismatched")
                for previous in _guard_abandon_records(connection):
                    if (previous["session_id"], previous["guard"], previous["incident_id"]) == (data["session_id"], data["guard"], data["incident_id"]):
                        raise ValueError("Incident already abandoned")
                for previous in _guard_retry_success_records(connection):
                    if (previous["session_id"], previous["guard"], previous["incident_id"]) == (data["session_id"], data["guard"], data["incident_id"]):
                        raise ValueError("Incident already succeeded")
                incident = connection.execute("SELECT status FROM guard_incidents_v16 WHERE session_id=? AND guard=? AND incident_id=?", (data["session_id"], data["guard"], data["incident_id"])).fetchone()
                history = connection.execute("SELECT f.idempotency_key,f.status,f.taxonomy,f.policy,f.evidence_artifact,o.outcome FROM guard_failures f LEFT JOIN guard_outcomes o ON o.failure_key=f.idempotency_key WHERE f.session_id=? AND f.guard=? AND f.incident_id=? ORDER BY f.id", (data["session_id"], data["guard"], data["incident_id"])).fetchall()
                if incident is None or incident["status"] != "retrying" or not history or history[-1]["idempotency_key"] != data["failure_key"] or any(r["status"] != "retrying" or r["outcome"] != "retry" for r in history) or len({(r["taxonomy"],r["policy"]) for r in history}) != 1:
                    raise ValueError("Incident has no unambiguous latest retry")
                if data["evidence_artifact"] in {r["evidence_artifact"] for r in history} | {grant["evidence_artifact"], decision["evidence_artifact"]}:
                    raise ValueError("Abandonment execution evidence must be fresh")
            connection.execute("INSERT INTO records(session_id,kind,actor,summary,evidence_json) VALUES (?,?,'orchestrator',?,?)", (data["session_id"], kinds[action], kinds[action], json.dumps(payload, sort_keys=True, ensure_ascii=False)))
            if action == "apply":
                removed = connection.execute("DELETE FROM guard_incidents_v16 WHERE session_id=? AND guard=? AND incident_id=? AND status='retrying'", (data["session_id"], data["guard"], data["incident_id"]))
                if removed.rowcount != 1:
                    raise ValueError("Incident lock changed")
        return {"created": True, "sha256": digest(payload), **payload}
    finally:
        connection.close()


def resolve_guard_failure(
    project_root: Path,
    session_id: str,
    failure_key: str,
    evidence_artifact: str,
    owner_direction: str,
    *, thread_id: str | None = None,
) -> dict[str, Any]:
    """Record an owner-authorized resolution and resume the preserved workflow step."""
    if not all(_safe_identifier(value) for value in (session_id, failure_key)):
        raise ValueError("Guard resolution is invalid")
    if not _safe_path_reference(evidence_artifact) or not isinstance(owner_direction, str) or not owner_direction.strip():
        raise ValueError("Guard resolution requires evidence and owner direction")
    _reject_secret_fields({"owner_direction": owner_direction})
    root = project_root.resolve()
    artifact_path = (root / evidence_artifact).resolve()
    if not artifact_path.is_file() or root not in artifact_path.parents:
        raise ValueError("Guard resolution evidence artifact must exist below the project root")
    connection = connect(root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            _require_socrates_owner(connection, session_id, thread_id)
            failure = connection.execute(
                "SELECT guard, incident_id, status FROM guard_failures WHERE idempotency_key=? AND session_id=?",
                (failure_key, session_id),
            ).fetchone()
            if failure is None:
                raise KeyError(failure_key)
            if failure["status"] not in {"blocked", "escalated"}:
                raise ValueError("Only blocked or escalated Guard failures may be resolved")
            existing = connection.execute(
                "SELECT 1 FROM guard_resolutions WHERE failure_key=?", (failure_key,)
            ).fetchone()
            created = existing is None
            if created:
                connection.execute(
                    "INSERT INTO guard_resolutions(failure_key, session_id, owner_direction, evidence_artifact) VALUES (?, ?, ?, ?)",
                    (failure_key, session_id, owner_direction.strip(), evidence_artifact),
                )
                connection.execute(
                    "INSERT INTO records(session_id, kind, actor, summary, evidence_json) VALUES (?, 'guard-resolved', 'orchestrator', 'guard-resolved', ?)",
                    (session_id, json.dumps({"failure_key": failure_key, "guard": failure["guard"], "incident_id": failure["incident_id"], "owner_direction": owner_direction.strip(), "evidence_artifact": evidence_artifact}, ensure_ascii=False, sort_keys=True)),
                )
                connection.execute("UPDATE sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
            action = _derive_task_action(connection, session_id, project_root=root)
            connection.execute(
                "UPDATE task_lifecycles SET next_action=?, status=? WHERE session_id=?",
                (action["next_action"], action["status"], session_id),
            )
        return {"created": created, "failure_key": failure_key, "evidence_artifact": evidence_artifact, **action}
    finally:
        connection.close()


def archive_completed_lifecycle(
    project_root: Path, session_id: str, reason: str, *,
    thread_id: str | None = None, move_package: Callable[[], Path] | None = None,
) -> dict[str, str]:
    """Record that a claimed Socrates task has moved to its recoverable archive."""
    if not _safe_identifier(session_id) or not isinstance(reason, str) or not reason.strip():
        raise ValueError("Task archive requires a session and reason")
    _reject_secret_fields({"reason": reason})
    connection = connect(project_root, create=False)
    result = {"session_id": session_id, "status": "archived"}
    try:
        _require_current_schema_connection(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            _assert_archiveable_lifecycle(connection, session_id, thread_id)
            if move_package is not None:
                result["package"] = str(move_package())
            existing = connection.execute(
                "SELECT 1 FROM records WHERE session_id=? AND kind='task-archived' LIMIT 1", (session_id,)
            ).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO records(session_id, kind, actor, summary, evidence_json) VALUES (?, 'task-archived', 'orchestrator', 'task-archived', ?)",
                    (session_id, json.dumps({"reason": reason.strip()}, ensure_ascii=False, sort_keys=True)),
                )
            connection.execute("UPDATE sessions SET status='archived', updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,))
            connection.execute("UPDATE task_lifecycles SET next_action='archived' WHERE session_id=?", (session_id,))
        return result
    finally:
        connection.close()


def _assert_archiveable_lifecycle(
    connection: sqlite3.Connection, session_id: str, thread_id: str | None,
) -> None:
    _require_socrates_owner(connection, session_id, thread_id)
    lifecycle = connection.execute("SELECT status FROM task_lifecycles WHERE session_id=?", (session_id,)).fetchone()
    if lifecycle is None or lifecycle["status"] != "completed":
        raise ValueError("Only a completed task lifecycle may be archived")


def _guard_failure_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "idempotency_key": row["idempotency_key"],
        "session_id": row["session_id"],
        "incident_id": row["incident_id"],
        "taxonomy": row["taxonomy"],
        "guard": row["guard"],
        "evidence_artifact": row["evidence_artifact"],
        "policy": row["policy"],
        "status": row["status"],
        "outcome": row["outcome"],
        "attempt": row["attempt"],
        "outcome_idempotency_key": row["outcome_key"],
    }


def pending_guard_traces(project_root: Path) -> list[dict[str, Any]]:
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        rows = connection.execute(
            "SELECT failure_key, event_json FROM guard_trace_outbox WHERE status='pending' ORDER BY created_at"
        ).fetchall()
        return [{"failure_key": row["failure_key"], "event": json.loads(row["event_json"])} for row in rows]
    finally:
        connection.close()


def mark_guard_trace_delivered(project_root: Path, failure_key: str) -> bool:
    if not _safe_identifier(failure_key):
        raise ValueError("Guard trace failure key must be safe")
    connection = connect(project_root, create=False)
    try:
        _require_current_schema_connection(connection)
        with connection:
            cursor = connection.execute(
                "UPDATE guard_trace_outbox SET status='delivered', delivered_at=CURRENT_TIMESTAMP "
                "WHERE failure_key=? AND status='pending'",
                (failure_key,),
            )
        return cursor.rowcount == 1
    finally:
        connection.close()


def _reject_secret_fields(value: Any) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = "".join(character for character in str(key).lower() if character.isalnum())
            if any(marker in normalized for marker in SECRET_FIELD_MARKERS):
                raise ValueError("memory payload must not contain a secret-like field")
            _reject_secret_fields(nested)
    elif isinstance(value, list):
        for item in value:
            _reject_secret_fields(item)
    elif isinstance(value, str) and any(pattern.search(value) for pattern in SECRET_VALUE_PATTERNS):
        raise ValueError("memory payload must not contain a secret-like value")


def _valid_result_items(result: dict[str, Any]) -> bool:
    artifacts = result["artifacts"]
    findings = result["findings"]
    decisions = result["decisions"]
    if not all(isinstance(items, list) for items in (artifacts, findings, decisions)):
        return False
    return (
        all(
            isinstance(item, dict) and set(item) in ({"path"}, {"path", "sha256"})
            and _safe_path_reference(item["path"])
            and ("sha256" not in item or isinstance(item["sha256"], str) and bool(re.fullmatch(r"[a-f0-9]{64}", item["sha256"])))
            for item in artifacts
        )
        and all(_valid_index_item(item) for item in findings)
        and all(_valid_index_item(item) for item in decisions)
    )


def _valid_request(request: Any) -> bool:
    required = {"idempotency_key", "session_id", "agent", "task_id", "scope_artifact", "input_artifacts", "required_outputs"}
    return (
        isinstance(request, dict)
        and set(request) == required
        and all(_safe_identifier(request[field]) for field in ("idempotency_key", "session_id", "task_id"))
        and _safe_path_reference(request["scope_artifact"])
        and request["agent"] in CANONICAL_AGENTS - {"orchestrator"}
        and all(isinstance(items, list) and len(items) == len(set(items)) and all(_safe_path_reference(item) for item in items) for items in (request["input_artifacts"], request["required_outputs"]))
    )


def _valid_index_item(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and set(item) == {"id", "status", "references"}
        and _safe_identifier(item["id"])
        and _safe_identifier(item["status"])
        and isinstance(item["references"], list)
        and len(item["references"]) == len(set(item["references"]))
        and all(_safe_path_reference(reference) for reference in item["references"])
    )


def _safe_identifier(value: Any) -> bool:
    return is_safe_identifier(value) and not any(pattern.search(value) for pattern in SECRET_VALUE_PATTERNS)


def _safe_path_reference(value: Any) -> bool:
    return isinstance(value, str) and bool(SAFE_PATH_REFERENCE.fullmatch(value)) and not any(pattern.search(value) for pattern in SECRET_VALUE_PATTERNS)
