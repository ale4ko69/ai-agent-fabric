from pathlib import Path
from datetime import datetime, timedelta, timezone
from contextlib import closing
import hashlib
import json
import os
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from unittest import mock
import sqlite3
import subprocess
import unittest

from ai_agent_fabric import memory
from test_guard_retry_success import GuardRetrySuccessTest


class GuardRetryAbandonTest(GuardRetrySuccessTest):
    def authority(self, failure="fail-1"):
        evidence = "docs/specs/active/retry-task/evidence/"
        for name in ("grant.md", "decision.md", "apply.md"):
            (self.project / (evidence + name)).write_text(name, encoding="utf-8")
        ev = lambda name: dict(evidence_artifact=evidence+name, evidence_sha256=hashlib.sha256((self.project / (evidence+name)).read_bytes()).hexdigest())
        now = datetime.now(timezone.utc)
        stamp = lambda delta: (now + delta).isoformat().replace("+00:00", "Z")
        common = dict(session_id="retry-task", thread_id="chat", guard="command", incident_id="incident-1", failure_key=failure)
        grant = memory.guard_retry_abandon(self.project, "grant", dict(common, **ev("grant.md"), grant_id="grant-1", owner_chat_reference="owner", root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(hours=2))))
        decision = memory.guard_retry_abandon(self.project, "decision", dict(common, **ev("decision.md"), decision_id="decision-1", grant_id="grant-1", grant_sha256=grant["sha256"], root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(hours=1))))
        return dict(common, **ev("apply.md"), idempotency_key="abandon-1", grant_id="grant-1", grant_sha256=grant["sha256"], decision_id="decision-1", decision_sha256=decision["sha256"])

    def test_abandon_preserves_history_reserves_identity_and_is_idempotent(self):
        self.record_failure()
        evidence = "docs/specs/active/retry-task/evidence/"
        for name in ("grant.md", "decision.md", "abandon.md", "revoke.md"):
            (self.project / (evidence + name)).write_text(name, encoding="utf-8")
        now = datetime.now(timezone.utc)
        stamp = lambda delta: (now + delta).isoformat().replace("+00:00", "Z")
        common = dict(session_id="retry-task", thread_id="chat", guard="command", incident_id="incident-1", failure_key="fail-1")
        sha = lambda name: hashlib.sha256((self.project / (evidence + name)).read_bytes()).hexdigest()
        grant = memory.guard_retry_abandon(self.project, "grant", dict(common, grant_id="grant-1", owner_chat_reference="owner", root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(days=1)), evidence_sha256=sha("grant.md"), evidence_artifact=evidence+"grant.md"))
        decision = memory.guard_retry_abandon(self.project, "decision", dict(common, decision_id="decision-1", grant_id="grant-1", grant_sha256=grant["sha256"], root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(hours=1)), evidence_sha256=sha("decision.md"), evidence_artifact=evidence+"decision.md"))
        request = dict(common, idempotency_key="abandon-1", grant_id="grant-1", grant_sha256=grant["sha256"], decision_id="decision-1", decision_sha256=decision["sha256"], evidence_sha256=sha("abandon.md"), evidence_artifact=evidence+"abandon.md")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: memory.guard_retry_abandon(self.project, "apply", request), range(2)))
        self.assertEqual(sorted(result["created"] for result in results), [False, True])
        self.assertEqual(self.record_failure("fail-2", "incident-2")["failure"]["attempt"], 1)
        memory.guard_retry_abandon(self.project, "revoke", dict(common, event_id="revoke-1", grant_id="grant-1", owner_chat_reference="owner", evidence_sha256=sha("revoke.md"), evidence_artifact=evidence+"revoke.md"))
        self.assertFalse(memory.guard_retry_abandon(self.project, "apply", request)["created"])
        with self.assertRaises(ValueError): self.record_failure("fail-3", "incident-1")
        with self.assertRaises(ValueError): self.success()
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT incident_id FROM guard_incidents_v16 WHERE status='retrying'").fetchall(), [("incident-2",)])
            self.assertEqual(db.execute("SELECT count(*) FROM guard_failures").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='guard-retry-succeeded'").fetchone()[0], 0)

    def test_paused_real_legacy_writer_cannot_mutate_migrated_incident(self):
        self.record_failure()
        database = self.project / ".agent-fabric/memory.db"
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP VIEW guard_incidents")
            db.execute("DROP VIEW guard_incidents_v15")
            db.execute("DROP INDEX guard_incidents_v16_active")
            db.execute("ALTER TABLE guard_incidents_v16 RENAME TO guard_incidents_v15")
            db.execute("CREATE UNIQUE INDEX guard_incidents_v15_active ON guard_incidents_v15(session_id,guard) WHERE status='retrying'")
            db.execute("CREATE VIEW guard_incidents AS SELECT session_id,guard,incident_id,status FROM guard_incidents_v15")
            db.execute("PRAGMA user_version=15")
            db.commit()
        historical = (Path(__file__).parent / "fixtures/memory-0.1.35.py").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(hashlib.sha256(historical).hexdigest(), "fe34edc5fe6a288c4ac3937fd16c0339fa19d1f84b0761ff20e83ce72de29f65")
        old = types.ModuleType("ai_agent_fabric.historical_guard_memory")
        old.__package__ = "ai_agent_fabric"
        exec(compile(historical, "historical-memory.py", "exec"), old.__dict__)
        checked, resume = threading.Event(), threading.Event()
        check = old._require_current_schema_connection
        def pause(connection):
            check(connection)
            checked.set()
            if not resume.wait(10):
                raise RuntimeError("migration coordination timed out")
        with mock.patch.object(old, "_require_current_schema_connection", side_effect=pause), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(old._persist_guard_failure, self.project, "retry-task", "legacy-fail-2", "incident-1", "command-failure", "command", self.failure_evidence, "retry-then-escalate")
            self.assertTrue(checked.wait(10))
            try:
                memory.initialize(self.project)
            finally:
                resume.set()
            with self.assertRaises(sqlite3.OperationalError):
                future.result(timeout=10)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM guard_failures").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT incident_id FROM guard_incidents_v16").fetchone()[0], "incident-1")
            self.assertEqual(db.execute("SELECT type FROM sqlite_master WHERE name='guard_incidents_v15'").fetchone()[0], "view")
            db.execute("UPDATE task_lifecycles SET status='blocked' WHERE session_id='retry-task'")
            db.commit()
        # A writer that already passed the version check can take this replay path
        # without touching the view, including the lifecycle update.
        with mock.patch.object(old, "_require_current_schema_connection", return_value=None):
            replay = old._persist_guard_failure(self.project, "retry-task", "fail-1", "incident-1", "command-failure", "command", self.failure_evidence, "retry-then-escalate")
        self.assertFalse(replay["created"])
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT status FROM task_lifecycles WHERE session_id='retry-task'").fetchone()[0], "active")
            self.assertEqual(db.execute("SELECT count(*) FROM guard_failures").fetchone()[0], 1)
        old_db = old.connect(self.project, create=False)
        try:
            with self.assertRaises(ValueError): old._require_current_schema_connection(old_db)
            old_db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(ValueError): old.migrate_connection(old_db)
            old_db.rollback()
        finally:
            old_db.close()

    def test_revocation_and_failed_delete_leave_history_and_lock_intact(self):
        self.record_failure()
        evidence = "docs/specs/active/retry-task/evidence/"
        for name in ("grant.md", "decision.md", "apply.md", "revoke.md"):
            (self.project / (evidence + name)).write_text(name, encoding="utf-8")
        ev = lambda name: dict(evidence_artifact=evidence+name, evidence_sha256=hashlib.sha256((self.project / (evidence+name)).read_bytes()).hexdigest())
        now = datetime.now(timezone.utc)
        stamp = lambda delta: (now + delta).isoformat().replace("+00:00", "Z")
        common = dict(session_id="retry-task", thread_id="chat", guard="command", incident_id="incident-1", failure_key="fail-1")
        grant = memory.guard_retry_abandon(self.project, "grant", dict(common, **ev("grant.md"), grant_id="grant-1", owner_chat_reference="owner", root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(days=1))))
        decision = memory.guard_retry_abandon(self.project, "decision", dict(common, **ev("decision.md"), decision_id="decision-1", grant_id="grant-1", grant_sha256=grant["sha256"], root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(hours=1))))
        request = dict(common, **ev("apply.md"), idempotency_key="abandon-1", grant_id="grant-1", grant_sha256=grant["sha256"], decision_id="decision-1", decision_sha256=decision["sha256"])
        attempting = threading.Event()
        real_connect = memory.connect
        def observed_connect(*args, **kwargs):
            db = real_connect(*args, **kwargs)
            db.set_trace_callback(lambda statement: attempting.set() if statement == "BEGIN IMMEDIATE" else None)
            return db
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            with mock.patch.object(memory, "connect", side_effect=observed_connect), ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(memory.guard_retry_abandon, self.project, "apply", request)
                self.assertTrue(attempting.wait(5))
                (self.project / (evidence + "apply.md")).write_text("changed while waiting", encoding="utf-8")
                blocker.commit()
                with self.assertRaisesRegex(ValueError, "digest"):
                    future.result(timeout=5)
        (self.project / (evidence + "apply.md")).write_text("apply.md", encoding="utf-8")
        for field, value in (("thread_id", "other"), ("failure_key", "stale"), ("incident_id", "other"), ("decision_sha256", "0" * 64), ("grant_sha256", "0" * 64)):
            changed = dict(request, **{field: value})
            with self.assertRaises((ValueError, PermissionError)):
                memory.guard_retry_abandon(self.project, "apply", changed)
        (self.project / (evidence + "grant.md")).write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError): memory.guard_retry_abandon(self.project, "apply", request)
        (self.project / (evidence + "grant.md")).write_text("grant.md", encoding="utf-8")
        (self.project / (evidence + "decision.md")).write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError): memory.guard_retry_abandon(self.project, "apply", request)
        (self.project / (evidence + "decision.md")).write_text("decision.md", encoding="utf-8")
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            db.execute("CREATE TRIGGER fail_abandon_insert BEFORE INSERT ON records WHEN NEW.kind='guard-retry-abandoned' BEGIN SELECT RAISE(ABORT, 'injected'); END")
            db.commit()
        with self.assertRaises(sqlite3.IntegrityError): memory.guard_retry_abandon(self.project, "apply", request)
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM guard_incidents_v16").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='guard-retry-abandoned'").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_abandon_insert")
            db.execute("CREATE TRIGGER fail_abandon BEFORE DELETE ON guard_incidents_v16 BEGIN SELECT RAISE(ABORT, 'injected'); END")
            db.commit()
        with self.assertRaises(sqlite3.IntegrityError): memory.guard_retry_abandon(self.project, "apply", request)
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM guard_incidents_v16").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='guard-retry-abandoned'").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_abandon")
            db.commit()
        memory.guard_retry_abandon(self.project, "revoke", dict(common, **ev("revoke.md"), event_id="revoke-1", grant_id="grant-1", owner_chat_reference="owner"))
        with self.assertRaises(ValueError): memory.guard_retry_abandon(self.project, "apply", request)
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM guard_incidents_v16").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM guard_failures").fetchone()[0], 1)

    def test_paused_legacy_success_rolls_back_after_migration(self):
        self.record_failure()
        database = self.project / ".agent-fabric/memory.db"
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP VIEW guard_incidents")
            db.execute("DROP VIEW guard_incidents_v15")
            db.execute("DROP INDEX guard_incidents_v16_active")
            db.execute("ALTER TABLE guard_incidents_v16 RENAME TO guard_incidents_v15")
            db.execute("CREATE UNIQUE INDEX guard_incidents_v15_active ON guard_incidents_v15(session_id,guard) WHERE status='retrying'")
            db.execute("CREATE VIEW guard_incidents AS SELECT session_id,guard,incident_id,status FROM guard_incidents_v15")
            db.execute("PRAGMA user_version=15")
            db.commit()
        historical = (Path(__file__).parent / "fixtures/memory-0.1.35.py").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(hashlib.sha256(historical).hexdigest(), "fe34edc5fe6a288c4ac3937fd16c0339fa19d1f84b0761ff20e83ce72de29f65")
        old = types.ModuleType("ai_agent_fabric.historical_guard_memory")
        old.__package__ = "ai_agent_fabric"
        exec(compile(historical, "historical-memory.py", "exec"), old.__dict__)
        checked, resume = threading.Event(), threading.Event()
        check = old._require_current_schema_connection
        def pause(connection):
            check(connection)
            checked.set()
            if not resume.wait(10): raise RuntimeError("migration coordination timed out")
        with mock.patch.object(old, "_require_current_schema_connection", side_effect=pause), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(old.record_guard_retry_success, self.project, "retry-task", "chat", "legacy-success", "command", "incident-1", "fail-1", self.evidence)
            self.assertTrue(checked.wait(10))
            try:
                memory.initialize(self.project)
            finally:
                resume.set()
            with self.assertRaises(sqlite3.OperationalError): future.result(timeout=10)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='guard-retry-succeeded'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT incident_id FROM guard_incidents_v16").fetchone()[0], "incident-1")

    def test_concurrent_revoke_and_apply_serialize(self):
        self.record_failure()
        evidence = "docs/specs/active/retry-task/evidence/"
        for name in ("grant.md", "decision.md", "apply.md", "revoke.md"):
            (self.project / (evidence + name)).write_text(name, encoding="utf-8")
        ev = lambda name: dict(evidence_artifact=evidence+name, evidence_sha256=hashlib.sha256((self.project / (evidence+name)).read_bytes()).hexdigest())
        now = datetime.now(timezone.utc)
        stamp = lambda delta: (now + delta).isoformat().replace("+00:00", "Z")
        common = dict(session_id="retry-task", thread_id="chat", guard="command", incident_id="incident-1", failure_key="fail-1")
        grant = memory.guard_retry_abandon(self.project, "grant", dict(common, **ev("grant.md"), grant_id="grant-1", owner_chat_reference="owner", root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(days=1))))
        decision = memory.guard_retry_abandon(self.project, "decision", dict(common, **ev("decision.md"), decision_id="decision-1", grant_id="grant-1", grant_sha256=grant["sha256"], root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(hours=1))))
        apply = dict(common, **ev("apply.md"), idempotency_key="abandon-1", grant_id="grant-1", grant_sha256=grant["sha256"], decision_id="decision-1", decision_sha256=decision["sha256"])
        revoke = dict(common, **ev("revoke.md"), event_id="revoke-1", grant_id="grant-1", owner_chat_reference="owner")
        def run(action, request):
            try: return memory.guard_retry_abandon(self.project, action, request)["created"]
            except ValueError: return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_apply = pool.submit(run, "apply", apply)
            f_revoke = pool.submit(run, "revoke", revoke)
            applied, revoked = f_apply.result(), f_revoke.result()
        self.assertTrue(revoked)
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='guard-retry-abandoned'").fetchone()[0], int(applied))
            self.assertEqual(db.execute("SELECT count(*) FROM guard_incidents_v16 WHERE status='retrying'").fetchone()[0], int(not applied))
        if applied:
            self.assertFalse(memory.guard_retry_abandon(self.project, "apply", apply)["created"])
        else:
            with self.assertRaises(ValueError): memory.guard_retry_abandon(self.project, "apply", apply)

    def test_grant_rejects_invalid_time_digest_and_unclaimed_identity(self):
        evidence = "docs/specs/active/retry-task/evidence/grant.md"
        (self.project / evidence).write_text("grant", encoding="utf-8")
        now = datetime.now(timezone.utc)
        stamp = lambda delta: (now + delta).isoformat().replace("+00:00", "Z")
        request = dict(session_id="retry-task", thread_id="chat", guard="command", incident_id="incident-1", failure_key="fail-1", grant_id="grant-1", owner_chat_reference="owner", root_chat_reference="root", issued_at=stamp(timedelta(seconds=-2)), expires_at=stamp(timedelta(days=1)), evidence_artifact=evidence, evidence_sha256=hashlib.sha256(b"grant").hexdigest())
        for field, value in (("issued_at", stamp(timedelta(minutes=1))), ("expires_at", stamp(timedelta(seconds=-1))), ("expires_at", stamp(timedelta(days=8))), ("thread_id", "other"), ("evidence_sha256", "0" * 64), ("evidence_artifact", "../outside")):
            with self.subTest(field=field, value=value), self.assertRaises((ValueError, PermissionError)):
                memory.guard_retry_abandon(self.project, "grant", dict(request, **{field: value}))
        grant = memory.guard_retry_abandon(self.project, "grant", request)
        self.assertTrue(grant["created"])
        decision_evidence = "docs/specs/active/retry-task/evidence/decision.md"
        (self.project / decision_evidence).write_text("decision", encoding="utf-8")
        decision = dict(session_id="retry-task", thread_id="chat", guard="command", incident_id="incident-1", failure_key="fail-1", decision_id="decision-1", grant_id="grant-1", grant_sha256=grant["sha256"], root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(hours=1)), evidence_artifact=decision_evidence, evidence_sha256=hashlib.sha256(b"decision").hexdigest())
        for field, value in (("root_chat_reference", "other"), ("grant_sha256", "0" * 64), ("expires_at", stamp(timedelta(seconds=-1))), ("expires_at", stamp(timedelta(days=2))), ("decision_id", "grant-1")):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                memory.guard_retry_abandon(self.project, "decision", dict(decision, **{field: value}))
        self.assertTrue(memory.guard_retry_abandon(self.project, "decision", decision)["created"])

    def test_cli_grant_accepts_bound_json_request(self):
        evidence = "docs/specs/active/retry-task/evidence/grant.md"
        (self.project / evidence).write_text("grant", encoding="utf-8")
        now = datetime.now(timezone.utc)
        stamp = lambda delta: (now + delta).isoformat().replace("+00:00", "Z")
        request = dict(session_id="retry-task", thread_id="chat", guard="command", incident_id="incident-1", failure_key="fail-1", grant_id="grant-1", owner_chat_reference="owner", root_chat_reference="root", issued_at=stamp(timedelta(seconds=-2)), expires_at=stamp(timedelta(days=1)), evidence_artifact=evidence, evidence_sha256=hashlib.sha256(b"grant").hexdigest())
        source = Path(__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=str(source / "src"))
        result = subprocess.run([sys.executable, "-m", "ai_agent_fabric", "socrates", "guard-retry-abandon", str(self.project), "grant", "--request", json.dumps(request), "--home", str(self.home), "--json"], cwd=source, env=env, capture_output=True, text=True, encoding="utf-8", check=True)
        self.assertTrue(json.loads(result.stdout)["created"])

    def test_concurrent_retry_and_abandon_are_serialized(self):
        self.record_failure()
        evidence = "docs/specs/active/retry-task/evidence/"
        for name in ("grant.md", "decision.md", "apply.md"):
            (self.project / (evidence + name)).write_text(name, encoding="utf-8")
        ev = lambda name: dict(evidence_artifact=evidence+name, evidence_sha256=hashlib.sha256((self.project / (evidence+name)).read_bytes()).hexdigest())
        now = datetime.now(timezone.utc)
        stamp = lambda delta: (now + delta).isoformat().replace("+00:00", "Z")
        common = dict(session_id="retry-task", thread_id="chat", guard="command", incident_id="incident-1", failure_key="fail-1")
        grant = memory.guard_retry_abandon(self.project, "grant", dict(common, **ev("grant.md"), grant_id="grant-1", owner_chat_reference="owner", root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(days=1))))
        decision = memory.guard_retry_abandon(self.project, "decision", dict(common, **ev("decision.md"), decision_id="decision-1", grant_id="grant-1", grant_sha256=grant["sha256"], root_chat_reference="root", issued_at=stamp(timedelta(seconds=-1)), expires_at=stamp(timedelta(hours=1))))
        request = dict(common, **ev("apply.md"), idempotency_key="abandon-1", grant_id="grant-1", grant_sha256=grant["sha256"], decision_id="decision-1", decision_sha256=decision["sha256"])
        def attempt(fn):
            try:
                fn()
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            abandon = pool.submit(attempt, lambda: memory.guard_retry_abandon(self.project, "apply", request))
            retry = pool.submit(attempt, lambda: self.record_failure("fail-2"))
            applied, retried = abandon.result(), retry.result()
        self.assertNotEqual(applied, retried)
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM guard_incidents_v16 WHERE status='retrying'").fetchone()[0], int(retried))
            self.assertEqual(db.execute("SELECT count(*) FROM guard_failures").fetchone()[0], 1 + int(retried))

    def test_forged_reserved_records_block_and_old_memory_migration_rejects_them(self):
        with self.assertRaises(ValueError):
            memory.record(self.project, "retry-task", "guard-retry-abandoned", "orchestrator", "forged", {})
        database = self.project / ".agent-fabric/memory.db"
        with closing(sqlite3.connect(database)) as db:
            db.execute("INSERT INTO records(session_id,kind,actor,summary,evidence_json) VALUES ('retry-task','guard-retry-abandoned','orchestrator','bad','{}')")
            db.commit()
        with self.assertRaisesRegex(ValueError, "Malformed"):
            self.record_failure()
        with closing(sqlite3.connect(database)) as db:
            db.execute("PRAGMA user_version=15")
            db.commit()
        with self.assertRaisesRegex(ValueError, "untrusted"):
            memory.initialize(self.project)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)

    def test_apply_rejects_expired_decision_and_grant(self):
        self.record_failure()
        request = self.authority()
        actual = datetime
        for delta in (timedelta(minutes=90), timedelta(hours=3)):
            class Future(actual):
                @classmethod
                def now(cls, tz=None): return actual.now(tz) + delta
            with mock.patch.object(memory, "datetime", Future), self.assertRaises(ValueError):
                memory.guard_retry_abandon(self.project, "apply", request)
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM guard_incidents_v16").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='guard-retry-abandoned'").fetchone()[0], 0)

    def test_exact_replay_after_expiry_and_conflicting_replays(self):
        self.record_failure()
        request = self.authority()
        self.assertTrue(memory.guard_retry_abandon(self.project, "apply", request)["created"])
        actual = datetime
        class Future(actual):
            @classmethod
            def now(cls, tz=None): return actual.now(tz) + timedelta(days=2)
        with mock.patch.object(memory, "datetime", Future):
            self.assertFalse(memory.guard_retry_abandon(self.project, "apply", request)["created"])
            for field, value in (("failure_key", "other"), ("decision_sha256", "0"*64), ("incident_id", "other")):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    memory.guard_retry_abandon(self.project, "apply", dict(request, **{field: value}))
            (self.project / request["evidence_artifact"]).write_text("changed", encoding="utf-8")
            with self.assertRaises(ValueError): memory.guard_retry_abandon(self.project, "apply", request)

    def test_terminal_and_ambiguous_histories_rejected(self):
        self.record_failure()
        self.record_failure("fail-2")
        request = self.authority(failure="fail-2")
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            db.execute("UPDATE guard_failures SET taxonomy='other' WHERE idempotency_key='fail-1'")
            db.commit()
        with self.assertRaises(ValueError): memory.guard_retry_abandon(self.project, "apply", request)
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            db.execute("UPDATE guard_failures SET taxonomy='command-failure' WHERE idempotency_key='fail-1'")
            db.commit()
        self.record_failure("fail-3")
        with self.assertRaises(ValueError): memory.guard_retry_abandon(self.project, "apply", request)

    def test_succeeded_incident_cannot_be_abandoned(self):
        self.record_failure()
        request = self.authority()
        self.success()
        with self.assertRaises(ValueError): memory.guard_retry_abandon(self.project, "apply", request)
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='guard-retry-abandoned'").fetchone()[0], 0)

    def test_active_legacy_write_finishes_before_migration(self):
        self.record_failure()
        database = self.project / ".agent-fabric/memory.db"
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP VIEW guard_incidents")
            db.execute("DROP VIEW guard_incidents_v15")
            db.execute("DROP INDEX guard_incidents_v16_active")
            db.execute("ALTER TABLE guard_incidents_v16 RENAME TO guard_incidents_v15")
            db.execute("CREATE UNIQUE INDEX guard_incidents_v15_active ON guard_incidents_v15(session_id,guard) WHERE status='retrying'")
            db.execute("CREATE VIEW guard_incidents AS SELECT session_id,guard,incident_id,status FROM guard_incidents_v15")
            db.execute("PRAGMA user_version=15")
            db.commit()
        historical = (Path(__file__).parent / "fixtures/memory-0.1.35.py").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(hashlib.sha256(historical).hexdigest(), "fe34edc5fe6a288c4ac3937fd16c0339fa19d1f84b0761ff20e83ce72de29f65")
        old = types.ModuleType("ai_agent_fabric.historical_guard_memory")
        old.__package__ = "ai_agent_fabric"
        exec(compile(historical, "historical-memory.py", "exec"), old.__dict__)
        locked, resume = threading.Event(), threading.Event()
        check = old._guard_retry_success_records
        def pause(connection):
            locked.set()
            if not resume.wait(10): raise RuntimeError("migration coordination timed out")
            return check(connection)
        with mock.patch.object(old, "_guard_retry_success_records", side_effect=pause), ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(old._persist_guard_failure, self.project, "retry-task", "legacy-fail-2", "incident-1", "command-failure", "command", self.failure_evidence, "retry-then-escalate")
            self.assertTrue(locked.wait(10))
            migration = pool.submit(memory.initialize, self.project)
            try:
                with self.assertRaises(TimeoutError): migration.result(timeout=0.2)
            finally:
                resume.set()
            self.assertTrue(writer.result(timeout=10)["created"])
            migration.result(timeout=10)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], memory.MEMORY_SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT count(*) FROM guard_failures").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT incident_id FROM guard_incidents_v16").fetchone()[0], "incident-1")
