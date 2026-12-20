from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import types
import tempfile
import unittest
from unittest import mock

from ai_agent_fabric import memory
from ai_agent_fabric.distribution import install_release, onboard_project
from ai_agent_fabric.entrypoints import start_task
from ai_agent_fabric.memory import claim_socrates_chat, migrate_connection, record, record_guard_retry_success
from ai_agent_fabric.socrates import record_guard_failure

SOURCE = Path(__file__).resolve().parents[1]


class GuardRetrySuccessTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "home"
        install_release(SOURCE, self.home, "test")
        onboard_project(self.project, "codex", self.home, "test")
        start_task(self.project, "Retry task", "small-bug", "retry-task")
        claim_socrates_chat(self.project, "retry-task", "chat")
        self.evidence = "docs/specs/active/retry-task/evidence/success.md"
        (self.project / self.evidence).write_text("successful retry", encoding="utf-8")
        self.failure_evidence = "docs/specs/active/retry-task/evidence/failure.md"
        (self.project / self.failure_evidence).write_text("failed command", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def record_failure(self, key="fail-1", incident="incident-1"):
        return record_guard_failure(self.project, "retry-task", key, incident, "command", self.failure_evidence, self.home)

    def success(self, key="success-1", incident="incident-1", failure="fail-1", thread="chat", guard="command"):
        return record_guard_retry_success(self.project, "retry-task", thread, key, guard, incident, failure, self.evidence)

    def test_success_replay_preserves_new_lock_and_reserves_incident(self):
        self.record_failure()
        self.assertTrue(self.success()["created"])
        self.assertEqual(self.record_failure("fail-2", "incident-2")["failure"]["attempt"], 1)
        self.assertFalse(self.success()["created"])
        with self.assertRaises(ValueError):
            self.record_failure("fail-3", "incident-1")
        with self.assertRaises(ValueError):
            self.record_failure("fail-4", "incident-3")
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT incident_id FROM guard_incidents_v15 WHERE status='retrying'").fetchall(), [("incident-2",)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guard_failures").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guard_outcomes").fetchone()[0], 2)

    def test_rejects_wrong_identity_stale_failure_and_conflicting_replay(self):
        self.record_failure()
        self.record_failure("fail-2")
        for kwargs in ({"thread": "wrong"}, {"guard": "checkpoint"}, {"failure": "fail-1"}, {"incident": "other"}):
            with self.assertRaises((ValueError, PermissionError)):
                self.success(**kwargs)
        self.success(failure="fail-2")
        with self.assertRaises(ValueError):
            self.success(incident="other", failure="fail-2")
        (self.project / self.evidence).write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.success(failure="fail-2")

    def test_racing_exact_requests_create_one_record(self):
        self.record_failure()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.success(), range(2)))
        self.assertEqual(sorted(result["created"] for result in results), [False, True])
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind='guard-retry-succeeded'").fetchone()[0], 1)

    def test_transaction_failure_preserves_lock_and_history(self):
        self.record_failure()
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            db.execute("CREATE TRIGGER abort_retry_delete BEFORE DELETE ON guard_incidents_v16 BEGIN SELECT RAISE(ABORT, 'injected'); END")
            db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.success()
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guard_incidents_v15 WHERE status='retrying'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind='guard-retry-succeeded'").fetchone()[0], 0)

    def test_terminal_incident_rejected(self):
        self.record_failure()
        self.record_failure("fail-2")
        self.record_failure("fail-3")
        with self.assertRaises(ValueError):
            self.success(failure="fail-3")
        with self.assertRaises(ValueError):
            self.record_failure("fail-4")

    def test_reserved_record_rejected_and_malformed_history_fails_closed(self):
        with self.assertRaises(ValueError):
            record(self.project, "retry-task", "guard-retry-succeeded", "orchestrator", "forged", {})
        self.record_failure()
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            db.execute("INSERT INTO records(session_id, kind, actor, summary, evidence_json) VALUES ('retry-task', 'guard-retry-succeeded', 'orchestrator', 'bad', '{}')")
            db.commit()
        with self.assertRaisesRegex(ValueError, "Malformed"):
            self.success()
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guard_incidents_v15").fetchone()[0], 1)

    def test_legacy_schema_migration_barrier_and_transaction_rollback(self):
        self.record_failure()
        database = self.project / ".agent-fabric/memory.db"
        with closing(sqlite3.connect(database)) as db:
            # Model the old persistent table and active retry at schema 14.
            db.execute("DROP VIEW guard_incidents")
            db.execute("DROP VIEW guard_incidents_v15")
            db.execute("DROP INDEX guard_incidents_v16_active")
            db.execute("ALTER TABLE guard_incidents_v16 RENAME TO guard_incidents")
            db.execute("CREATE UNIQUE INDEX guard_incidents_active ON guard_incidents(session_id, guard) WHERE status='retrying'")
            db.execute("PRAGMA user_version=14")
            db.commit()
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            migrate_connection(db)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], memory.MEMORY_SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT incident_id FROM guard_incidents_v15").fetchone()[0], "incident-1")
            db.rollback()
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 14)
            self.assertEqual(db.execute("SELECT type FROM sqlite_master WHERE name='guard_incidents'").fetchone()[0], "table")
            db.execute("BEGIN IMMEDIATE")
            migrate_connection(db)
            db.commit()
            # Previous _require_current_schema_connection only accepts tables.
            old_tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("guard_incidents", old_tables)
            self.assertEqual(db.execute("SELECT incident_id FROM guard_incidents").fetchone()[0], "incident-1")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO guard_incidents VALUES ('retry-task', 'command', 'other', 'retrying')")
            # Legacy initializer's CREATE INDEX cannot attach to a view.
            db.execute("CREATE TABLE IF NOT EXISTS guard_incidents (session_id TEXT, guard TEXT, incident_id TEXT, status TEXT)")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS guard_incidents_active ON guard_incidents(session_id, guard) WHERE status='retrying'")
        self.assertTrue(self.success()["created"])

    def test_actual_previous_release_rejects_upgraded_memory(self):
        try:
            result = subprocess.run(["git", "show", "0.1.34:src/ai_agent_fabric/memory.py"],
                                    cwd=SOURCE, capture_output=True, text=True, encoding="utf-8", check=True)
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("previous release source not available")
        old = types.ModuleType("ai_agent_fabric.historical_memory")
        old.__package__ = "ai_agent_fabric"
        exec(compile(result.stdout, "historical-memory.py", "exec"), old.__dict__)
        db = old.connect(self.project, create=False)
        try:
            with self.assertRaises(ValueError):
                old._require_current_schema_connection(db)
            db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                old.migrate_connection(db)
            db.rollback()
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], memory.MEMORY_SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT type FROM sqlite_master WHERE name='guard_incidents'").fetchone()[0], "view")
        finally:
            db.close()

    def test_initialize_rolls_back_failed_ddl_migration(self):
        self.record_failure()
        database = self.project / ".agent-fabric/memory.db"
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP VIEW guard_incidents")
            db.execute("DROP VIEW guard_incidents_v15")
            db.execute("DROP INDEX guard_incidents_v16_active")
            db.execute("ALTER TABLE guard_incidents_v16 RENAME TO guard_incidents")
            db.execute("CREATE UNIQUE INDEX guard_incidents_active ON guard_incidents(session_id, guard) WHERE status='retrying'")
            db.execute("PRAGMA user_version=14")
            db.commit()
        real_migration = memory.migrate_connection
        def fail_after_ddl(connection):
            real_migration(connection)
            raise RuntimeError("injected after schema migration")
        with mock.patch.object(memory, "migrate_connection", side_effect=fail_after_ddl):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                memory.initialize(self.project)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 14)
            self.assertEqual(db.execute("SELECT type FROM sqlite_master WHERE name='guard_incidents'").fetchone()[0], "table")
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='guard_incidents_v15'").fetchone())
            self.assertEqual(db.execute("SELECT incident_id FROM guard_incidents").fetchone()[0], "incident-1")
