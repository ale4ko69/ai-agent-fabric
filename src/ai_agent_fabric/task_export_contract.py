"""Bounded collection contract for an explicit project-local task export.

This module does not publish or open a project database. Publication requires
separate secure locking and ownership checks in the explicit export command.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
import time

from .identifiers import require_task_id
from .memory import SCHEMA

LIFECYCLE_STATUS = frozenset(('active', 'awaiting-owner-approval', 'blocked', 'escalated', 'completed'))
TASK_ADAPTERS = frozenset(('codex', 'copilot', 'claude'))
NEXT_ACTION = frozenset(('intake', 'evidence', 'discovery', 'plan', 'kepler', 'human-approval', 'implementation',
                         'review', 'validation', 'close-out', 'rollout', 'awaiting-socrates-chat',
                         'user-escalation', 'guard-blocked', 'owner-approval', 'archive', 'archived'))
GUARD_STATUS = {'failure': frozenset(('open', 'retrying', 'blocked', 'escalated')),
                'outcome': frozenset(('retry', 'block', 'escalate'))}
MAX_BYTES = 4 * 1024 * 1024
MAX_TASKS = 1000
MAX_GUARDS = 10000
_COLUMNS = {
    'task_lifecycles': ('session_id', 'task_package', 'next_action', 'status', 'started_at', 'resumed_at'),
    'guard_failures': ('id', 'idempotency_key', 'session_id', 'incident_id', 'taxonomy', 'guard', 'evidence_artifact', 'policy', 'status', 'created_at'),
    'guard_outcomes': ('id', 'idempotency_key', 'failure_key', 'session_id', 'guard', 'outcome', 'attempt', 'evidence_artifact', 'created_at'),
    'guard_resolutions': ('failure_key', 'session_id', 'owner_direction', 'evidence_artifact', 'resolved_at'),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _time(value: object) -> str:
    if not isinstance(value, str) or len(value.encode('utf-8')) > 256:
        raise ValueError('invalid source timestamp')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError('invalid source timestamp') from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def collect(connection: sqlite3.Connection, packages: dict[str, str]) -> dict:
    """Collect one consistent SQLite read transaction, without publishing.

    The caller validates package paths, serializes exporters, opens an existing
    database in read-only mode, and closes it before publication.  Timeout is
    best effort: SQLite progress callbacks cannot guarantee bounded disk I/O.
    """
    if len(packages) > MAX_TASKS:
        raise ValueError('too many active tasks')
    for identifier, package in packages.items():
        if require_task_id(identifier) != identifier or len(identifier.encode('utf-8')) > 256 or not isinstance(package, str) or not package:
            raise ValueError('invalid task binding')
    connection.execute('PRAGMA busy_timeout=1000')
    connection.execute('PRAGMA trusted_schema=OFF')
    connection.execute('PRAGMA query_only=ON')
    deadline = time.monotonic() + 2.0
    connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        connection.execute('BEGIN')
        start = _now()
        # The first SELECT, not BEGIN, establishes the read snapshot.
        connection.execute('SELECT count(*) FROM sqlite_master').fetchone()
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version not in (14, 15, 16, 17, 18, 19):
            raise ValueError('unsupported memory version')
        columns = dict(_COLUMNS)
        if version >= 17:
            columns['socrates_chats'] = ('session_id', 'thread_id', 'status', 'created_at', 'claimed_at', 'client')
        for table, expected in columns.items():
            row = connection.execute('SELECT type,sql FROM sqlite_master WHERE name=?', (table,)).fetchone()
            expected_sql = re.search(r'CREATE TABLE IF NOT EXISTS ' + table + r' \(.*?\n\);', SCHEMA, re.S)
            normalize = lambda sql: re.sub(r'\s+', '', sql).replace('IFNOTEXISTS', '').removesuffix(';')
            if not row or row[0] != 'table' or not isinstance(row[1], str) or not expected_sql or normalize(row[1]) != normalize(expected_sql.group()):
                raise ValueError('unsupported memory schema')
            actual = tuple(row[1] for row in connection.execute(f'PRAGMA table_info({table})'))
            if actual != expected:
                raise ValueError('unsupported memory schema')
        if version >= 17:
            rows = connection.execute(
                "SELECT lifecycle.session_id, task_package, lifecycle.status, next_action, chat.client "
                "FROM task_lifecycles AS lifecycle LEFT JOIN socrates_chats AS chat "
                "ON chat.session_id=lifecycle.session_id AND chat.status='claimed' AND chat.thread_id IS NOT NULL "
                "LIMIT ?", (MAX_TASKS + 1,),
            ).fetchall()
        else:
            rows = connection.execute(
                'SELECT session_id,task_package,status,next_action,NULL FROM task_lifecycles LIMIT ?', (MAX_TASKS + 1,),
            ).fetchall()
        if len(rows) > MAX_TASKS:
            raise ValueError('too many lifecycles')
        lifecycle, guards, seen = [], [], set()
        for session, package, status, action, adapter in rows:
            if session not in packages:
                continue
            if session in seen or package != packages[session]:
                raise ValueError('ambiguous task binding')
            seen.add(session)
            lifecycle.append({'task_id': session, 'status': status if status in LIFECYCLE_STATUS else None,
                              'next_action': action if action in NEXT_ACTION else None, 'recorded_at': None,
                              'adapter': adapter if adapter in TASK_ADAPTERS else None})
        total_records = 0
        for table, kind, field, timestamp in (
            ('guard_failures', 'failure', 'status', 'created_at'),
            ('guard_outcomes', 'outcome', 'outcome', 'created_at'),
            ('guard_resolutions', 'resolution', None, 'resolved_at'),
        ):
            records = connection.execute(f'SELECT session_id,{field or "NULL"},{timestamp} FROM {table} LIMIT ?', (MAX_GUARDS + 1,)).fetchall()
            total_records += len(records)
            if total_records > MAX_GUARDS:
                raise ValueError('too many guards')
            for session, status, recorded in records:
                if session not in packages:
                    continue
                if session not in seen:
                    raise ValueError('guard without lifecycle')
                permitted = GUARD_STATUS.get(kind, frozenset())
                guards.append({'task_id': session, 'kind': kind,
                               'status': 'resolved' if kind == 'resolution' else status if status in permitted else None,
                               'recorded_at': _time(recorded)})
        end = _now()
        result = {'collection_started_at': start, 'collection_completed_at': end,
                  'lifecycle': lifecycle, 'guards': guards}
        if len(json.dumps(result, ensure_ascii=False).encode('utf-8')) > MAX_BYTES:
            raise ValueError('export too large')
        connection.rollback()  # End the read transaction before any publication.
        return result
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.set_progress_handler(None, 0)
