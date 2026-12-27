from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest import mock

from ai_agent_fabric.__main__ import main
from ai_agent_fabric.distribution import install_release, onboard_project
from ai_agent_fabric.entrypoints import archive_completed_task, observe_tasks, recover_task_metadata, recover_unicode_package, restore_picker, restore_task, start_preview, start_task, work_router
from ai_agent_fabric.harness import flush_guard_traces, record_checkpoint
from ai_agent_fabric.memory import MEMORY_SCHEMA_VERSION, acknowledge_result, attest_new_product_mvp_approval, claim_socrates_chat, initialize, migrate_connection, mark_request_dispatched, pending_requests, record, submit_request, submit_result
from ai_agent_fabric.project_update import _exclusive_memory, _memory_logical_digest, _memory_state
from ai_agent_fabric.release_journal import project_journal, release_notes
from ai_agent_fabric.socrates import record_guard_failure, record_harness_signal, resolve_guard, transition_step
from ai_agent_fabric.task_specs import approval_preview, attest_chat_approval, attest_root_delegation, attest_root_approval, revoke_root_delegation, create_task, implementation_readiness, new_product_mvp_preview, validate_task, workflow_steps


SOURCE_ROOT = Path(__file__).resolve().parents[1]


class TaskLifecycleAndGuardsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "fabric-home"
        install_release(SOURCE_ROOT, self.home, "test")
        onboard_project(self.project, "codex", self.home, "test")

    def tearDown(self) -> None:
        self.directory.cleanup()

    def _assert_observe_continuation(self, task_id: str, kind: str) -> None:
        database = self.project / ".agent-fabric/memory.db"
        before = database.read_bytes()
        first = observe_tasks(self.project, [task_id])["tasks"][0]
        second = observe_tasks(self.project, [task_id])["tasks"][0]
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["lifecycle"]["continuation"]["kind"], kind)
        self.assertEqual(database.read_bytes(), before)

    def test_missing_metadata_recovery_preserves_memory_and_claim(self) -> None:
        started = start_task(self.project, "Recover metadata", "planned")
        task_id = started["task_id"]
        package = Path(started["package"])
        claim_socrates_chat(self.project, task_id, "existing-chat-id")
        (package / "task.json").unlink()
        database = self.project / ".agent-fabric/memory.db"
        before = database.read_bytes()
        owner_values = {"tracker": {"provider": "none", "reference": None, "url": None}}
        preview = recover_task_metadata(self.project, task_id, owner_values=owner_values)
        self.assertTrue(preview["ready"])
        self.assertNotIn("existing-chat-id", json.dumps(preview))
        applied = recover_task_metadata(
            self.project, task_id, owner_values=owner_values, apply=True,
            reviewed_preview_sha256=preview["preview_sha256"],
        )
        self.assertTrue(applied["created"])
        self.assertEqual(database.read_bytes(), before)
        restored = restore_task(self.project, task_id)
        self.assertEqual(restored["memory"]["socrates_chat"]["thread_id"], "existing-chat-id")

    def test_recovery_cli_reports_malformed_owner_json_as_argument_error(self) -> None:
        started = start_task(self.project, "CLI recovery", "small-bug")
        stderr = io.StringIO()
        arguments = [
            "ai-agent-fabric", "spec", "recover-metadata", str(self.project), started["task_id"],
            "--home", str(self.home), "--owner-values", "{malformed", "--json",
        ]
        with redirect_stderr(stderr), mock.patch.object(sys, "argv", arguments):
            with self.assertRaises(SystemExit):
                main()
        self.assertIn("Invalid --owner-values JSON", stderr.getvalue())

    def test_recovery_cli_reports_recovery_failure_as_argument_error(self) -> None:
        stderr = io.StringIO()
        arguments = [
            "ai-agent-fabric", "spec", "recover-metadata", str(self.project), "missing-task",
            "--home", str(self.home), "--json",
        ]
        with redirect_stderr(stderr), mock.patch.object(sys, "argv", arguments):
            with self.assertRaises(SystemExit):
                main()
        self.assertIn("Task package does not exist", stderr.getvalue())

    def test_observe_reads_multiple_tasks_and_isolates_errors_without_writes(self) -> None:
        start_task(self.project, "One task", "planned")
        start_task(self.project, "Two task", "planned")
        claim_socrates_chat(self.project, "one-task", "chat-one")
        db = self.project / ".agent-fabric/memory.db"
        before = db.read_bytes()
        result = observe_tasks(self.project, ["one-task", "missing-task", "two-task"])
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(result["observer"], "inactive")
        self.assertEqual(result["client_status"], "unknown")
        one, missing, two = result["tasks"]
        self.assertEqual((one["status"], one["thread_id"], one["binding_status"]), ("ok", "chat-one", "claimed"))
        self.assertEqual(missing["status"], "error")
        self.assertEqual((two["thread_id"], two["binding_status"]), (None, "unavailable"))
        self.assertEqual(two["lifecycle"]["continuation"]["kind"], "await-socrates-claim")

    def test_observe_reports_duplicate_binding_conflict(self) -> None:
        def snapshot(_root, task_id):
            return {"task": {"id": task_id}, "memory": {"lifecycle": {"status": "active"},
                    "socrates_chat": {"status": "claimed", "thread_id": "shared-chat"}}}
        # The normal database rejects duplicate bindings; model inconsistent input
        # explicitly so observation still fails closed if external state is damaged.
        with mock.patch("ai_agent_fabric.entrypoints.restore_task", side_effect=snapshot):
            result = observe_tasks(self.project, ["one-task", "two-task", "one-task"])
        self.assertEqual([item["binding_status"] for item in result["tasks"]], ["conflict"] * 3)

    def test_observe_is_allowed_by_cli_and_rejects_no_task_ids(self) -> None:
        start_task(self.project, "One task", "planned")
        with mock.patch.object(sys, "argv", ["ai-agent-fabric", "observe", str(self.project), "one-task", "--home", str(self.home), "--json"]), redirect_stdout(io.StringIO()) as output:
            main()
        self.assertEqual(json.loads(output.getvalue())["tasks"][0]["task_id"], "one-task")
        with self.assertRaises(ValueError):
            observe_tasks(self.project, [])

    def test_legacy_approval_wait_is_read_only_and_rechecks_grant_and_readiness(self) -> None:
        result = start_task(self.project, "Delegated feature", "planned")
        task = result["task_id"]
        package = Path(result["package"])
        claim_socrates_chat(self.project, task, "socrates-chat")
        evidence = str((package / "spec.md").relative_to(self.project)).replace("\\", "/")
        with self.assertRaisesRegex(ValueError, "workflow order"):
            transition_step(self.project, task, "implementation", "done", evidence, "premature")
        for step in ("intake", "discovery", "plan", "kepler"):
            transition_step(self.project, task, step, "done", evidence, "reviewed")
        state = restore_task(self.project, task)["memory"]["lifecycle"]
        self.assertEqual(state["continuation"]["reason"], "owner-approval-required")
        self._assert_observe_continuation(task, "await-owner-approval")
        grant = attest_root_delegation(self.project, task, "owner-chat", "root-chat")
        db = self.project / ".agent-fabric/memory.db"
        before = db.read_bytes()
        state = restore_task(self.project, task)["memory"]["lifecycle"]
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(state["status"], "awaiting-owner-approval")
        self.assertEqual(state["continuation"]["reason"], "root-approval-required")
        self._assert_observe_continuation(task, "await-root-approval")
        with self.assertRaisesRegex(ValueError, "current approval"):
            transition_step(self.project, task, "human-approval", "done", evidence, "not proof")
        verdict_path = package / "kepler.json"
        verdict = json.loads(verdict_path.read_text(encoding="utf-8"))
        verdict["verdict"] = "advice"
        verdict_path.write_text(json.dumps(verdict), encoding="utf-8")
        preview = approval_preview(self.project, task)
        attest_root_approval(self.project, task, preview["kepler_verdict_sha256"], grant["grant_id"], grant["grant_sha256"], "root-chat")
        revoke_root_delegation(self.project, task, grant["grant_id"], "owner-chat")
        self.assertEqual(restore_task(self.project, task)["memory"]["lifecycle"]["continuation"]["reason"], "owner-approval-required")
        with self.assertRaisesRegex(ValueError, "current approval"):
            transition_step(self.project, task, "human-approval", "done", evidence, "revoked")
        replacement = attest_root_delegation(self.project, task, "owner-chat", "root-chat")
        preview = approval_preview(self.project, task)
        attest_root_approval(self.project, task, preview["kepler_verdict_sha256"], replacement["grant_id"], replacement["grant_sha256"], "root-chat")
        entered = transition_step(self.project, task, "human-approval", "done", evidence, "valid delegated decision")
        self.assertEqual(entered["next_action"], "implementation")
        revoke_root_delegation(self.project, task, replacement["grant_id"], "owner-chat")
        closed = transition_step(self.project, task, "implementation", "done", evidence, "implementation completed")
        self.assertEqual(closed["next_action"], "review")
        with closing(sqlite3.connect(db)) as connection:
            rows = connection.execute("SELECT step_id, status FROM task_steps WHERE session_id=? ORDER BY rowid", (task,)).fetchall()
            self.assertIn(("human-approval", "done"), rows)
            self.assertIn(("implementation", "done"), rows)
        reopened = restore_task(self.project, task)["memory"]["lifecycle"]
        self.assertEqual(reopened["continuation"]["step_id"], "review")

    def test_root_grant_does_not_approve_new_product_mvp(self) -> None:
        result = start_task(self.project, "New product", "planned", new_product=True)
        task = result["task_id"]
        package = Path(result["package"])
        claim_socrates_chat(self.project, task, "socrates-chat")
        attest_root_delegation(self.project, task, "owner-chat", "root-chat")
        (package / "mvp-scope.json").write_text(json.dumps({"schema_version": 1, "scope": ["first release"], "exclusions": [], "acceptance_criteria": ["works"], "constraints": []}), encoding="utf-8")
        evidence = str((package / "spec.md").relative_to(self.project)).replace("\\", "/")
        transition_step(self.project, task, "intake", "done", evidence, "classified")
        with self.assertRaisesRegex(PermissionError, "MVP owner approval"):
            transition_step(self.project, task, "discovery", "done", evidence, "grant alone is insufficient")

    def test_legacy_migration_keeps_exclusive_transaction_and_can_roll_back(self) -> None:
        database = self.project / ".agent-fabric/memory.db"
        shutil.copyfile(SOURCE_ROOT / "tests/fixtures/fabric-0.1.31-memory.sqlite", database)
        with closing(sqlite3.connect(database, timeout=0)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN EXCLUSIVE")
            migrate_connection(connection)
            self.assertTrue(connection.in_transaction)
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], MEMORY_SCHEMA_VERSION)
            with closing(sqlite3.connect(database, timeout=0)) as concurrent:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    concurrent.execute("SELECT * FROM sessions").fetchall()
            connection.rollback()
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 13)
            self.assertEqual(connection.execute("SELECT thread_id FROM socrates_chats WHERE session_id='legacy-task'").fetchone()[0], "legacy-socrates")

    def test_update_lock_is_held_after_migration_commit_until_close(self) -> None:
        database = self.project / ".agent-fabric/memory.db"
        shutil.copyfile(SOURCE_ROOT / "tests/fixtures/fabric-0.1.31-memory.sqlite", database)
        snapshot = _memory_state(self.project)
        with _exclusive_memory(self.project, snapshot) as connection:
            migrate_connection(connection)
            connection.commit()
            with closing(sqlite3.connect(database, timeout=0)) as concurrent:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    concurrent.execute("SELECT * FROM sessions").fetchall()
        with closing(sqlite3.connect(database, timeout=0)) as concurrent:
            self.assertEqual(concurrent.execute("PRAGMA user_version").fetchone()[0], MEMORY_SCHEMA_VERSION)

    def test_logical_digest_distinguishes_types_and_survives_rollback(self) -> None:
        database = self.project / ".agent-fabric/memory.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("CREATE TABLE digest_probe(value)")
            connection.execute("INSERT INTO digest_probe VALUES (?)", (1,))
            connection.commit()
            original = _memory_logical_digest(connection)
            connection.execute("BEGIN EXCLUSIVE")
            connection.execute("UPDATE digest_probe SET value=?", ("1",))
            self.assertNotEqual(_memory_logical_digest(connection), original)
            connection.rollback()
            self.assertEqual(_memory_logical_digest(connection), original)

    def test_legacy_orphan_migration_retries_with_the_same_journaled_timestamp(self) -> None:
        database = self.project / ".agent-fabric/memory.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("DROP TABLE result_outbox")
            connection.execute("CREATE TABLE result_outbox (id INTEGER PRIMARY KEY, idempotency_key TEXT, session_id TEXT, agent TEXT, payload_json TEXT, status TEXT, created_at TEXT, acknowledged_at TEXT, request_id TEXT)")
            connection.execute("INSERT INTO result_outbox VALUES (1, 'orphan', 'legacy', 'dev', '{}', 'pending', '2020-01-01 00:00:00', NULL, NULL)")
            connection.execute("PRAGMA user_version=13")
            connection.commit()
            timestamp = "2026-01-02 03:04:05"
            connection.execute("BEGIN EXCLUSIVE")
            migrate_connection(connection, migration_timestamp=timestamp)
            first = _memory_logical_digest(connection)
            self.assertEqual(connection.execute("SELECT quarantined_at FROM legacy_result_outbox WHERE original_id=1").fetchone()[0], timestamp)
            connection.rollback()
            connection.execute("BEGIN EXCLUSIVE")
            migrate_connection(connection, migration_timestamp=timestamp)
            self.assertEqual(_memory_logical_digest(connection), first)
            connection.rollback()

    def test_release_0131_database_upgrades_and_preserves_waiting_lifecycle(self) -> None:
        package = create_task(self.project, "Legacy task", "planned", "legacy-task")
        database = self.project / ".agent-fabric/memory.db"
        shutil.copyfile(SOURCE_ROOT / "tests/fixtures/fabric-0.1.31-memory.sqlite", database)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 13)
            original_steps = connection.execute("SELECT step_id, status FROM task_steps WHERE session_id='legacy-task' ORDER BY rowid").fetchall()
        initialize(self.project)
        state = restore_task(self.project, "legacy-task")["memory"]
        self.assertEqual(state["socrates_chat"]["thread_id"], "legacy-socrates")
        self.assertEqual(state["lifecycle"]["status"], "awaiting-owner-approval")
        self.assertEqual(state["lifecycle"]["continuation"]["reason"], "owner-approval-required")
        grant = attest_root_delegation(self.project, "legacy-task", "owner-chat", "root-chat")
        before = database.read_bytes()
        state = restore_task(self.project, "legacy-task")["memory"]
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(state["lifecycle"]["continuation"]["reason"], "root-approval-required")
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], MEMORY_SCHEMA_VERSION)
            self.assertEqual(connection.execute("SELECT step_id, status FROM task_steps WHERE session_id='legacy-task' ORDER BY rowid").fetchall(), original_steps)
        revoke_root_delegation(self.project, "legacy-task", grant["grant_id"], "owner-chat")
        self.assertEqual(restore_task(self.project, "legacy-task")["memory"]["lifecycle"]["continuation"]["reason"], "owner-approval-required")

    def test_new_product_preview_is_read_only_and_rejects_small_bug(self) -> None:
        before = (self.project / ".agent-fabric/memory.db").read_bytes()
        preview = start_preview(self.project, "New product", "planned", new_product=True)

        self.assertEqual(preview["mode"], "new-product")
        self.assertEqual(preview["work_class"], "planned")
        self.assertEqual(Path(preview["package"]), self.project / "docs/specs/active/new-product")
        self.assertFalse(Path(preview["package"]).exists())
        for operation in (start_preview, start_task, create_task):
            with self.assertRaisesRegex(ValueError, "requires planned"):
                operation(self.project, "New product", "small-bug", new_product=True)
        self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), before)
        self.assertFalse((self.project / "docs").exists())

    def test_new_product_uses_ordinary_planned_package_lifecycle_and_claim(self) -> None:
        ordinary = start_task(self.project, "Ordinary feature", "planned")
        result = start_task(self.project, "New product", "planned", new_product=True)
        package = Path(result["package"])
        ordinary_package = Path(ordinary["package"])
        request = result["socrates_chat_request"]

        self.assertEqual(
            {path.relative_to(package) for path in package.rglob("*")} - {Path("mvp-scope.json")},
            {path.relative_to(ordinary_package) for path in ordinary_package.rglob("*")},
        )
        self.assertEqual(validate_task(self.project, result["task_id"]), [])
        self.assertFalse((ordinary_package / "mvp-scope.json").exists())
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            new_product_mvp_preview(self.project, result["task_id"])
        self.assertEqual(
            set(json.loads((package / "task.json").read_text(encoding="utf-8"))),
            set(json.loads((ordinary_package / "task.json").read_text(encoding="utf-8"))),
        )
        self.assertEqual(result["mode"], "new-product")
        self.assertEqual(request["skill"], "agent-fabric-new-product")
        self.assertEqual(request["session_state"], "docs/specs/active/new-product/session-state.md")
        self.assertIn("first user", request["next_open_question"])
        restored = restore_task(self.project, result["task_id"])
        self.assertEqual(restored["socrates_chat_request"], request)
        self.assertEqual(restored["memory"]["session"]["status"], "awaiting-socrates-chat")
        self.assertEqual([step["step_id"] for step in restored["memory"]["steps"]], workflow_steps("planned"))
        with self.assertRaisesRegex(PermissionError, "claimed separate Socrates chat"):
            transition_step(self.project, result["task_id"], "intake", "in-progress")
        claimed = claim_socrates_chat(self.project, result["task_id"], "socrates-new-product")
        self.assertEqual(claimed["next_action"], "intake")
        with self.assertRaisesRegex(ValueError, "different Socrates chat"):
            claim_socrates_chat(self.project, result["task_id"], "another-thread")
        self.assertFalse(implementation_readiness(self.project, result["task_id"])["ready"])

        ordinary_restore = restore_task(self.project, ordinary["task_id"])
        self.assertEqual(set(ordinary), {"package", "task_id", "socrates_chat_request"})
        self.assertNotIn("mode", ordinary_restore)
        self.assertEqual(
            set(ordinary_restore["socrates_chat_request"]),
            {"owner", "task_id", "title", "action", "chat_title", "root_limit", "socrates_activation"},
        )
        self.assertNotIn("mode", start_preview(self.project, "Another ordinary feature", "planned"))
        self.assertEqual(
            (ordinary_package / "session-state.md").read_text(encoding="utf-8"),
            "# Session state\n\nStatus: PENDING\n\n## Progress\n\n- [ ] Task not started\n",
        )

    def test_new_product_restore_preserves_question_decisions_and_completed_intake(self) -> None:
        result = start_task(self.project, "New product", "planned", new_product=True)
        package = Path(result["package"])
        task_id = result["task_id"]
        claim_socrates_chat(self.project, task_id, "socrates-new-product")
        evidence = package / "evidence/intake.md"
        evidence.write_text("# Intake complete\n", encoding="utf-8")
        transition_step(
            self.project, task_id, "intake", "done",
            "docs/specs/active/new-product/evidence/intake.md", "intake-complete",
        )
        research = {
            "idempotency_key": "product-research",
            "session_id": task_id,
            "task_id": task_id,
            "agent": "explore",
            "scope_artifact": "docs/specs/active/new-product/spec.md",
            "input_artifacts": ["docs/specs/active/new-product/research.md"],
            "required_outputs": ["docs/specs/active/new-product/research.md"],
        }
        submit_request(self.project, research)
        mark_request_dispatched(self.project, research["idempotency_key"])
        submit_result(self.project, {
            "idempotency_key": "product-research-result",
            "request_id": research["idempotency_key"],
            "session_id": task_id,
            "agent": "explore",
            "summary": "product-research-complete",
            "artifacts": [{"path": "docs/specs/active/new-product/research.md"}],
            "findings": [],
            "decisions": [],
        })
        state = package / "session-state.md"
        question = "Which offline workflow should the MVP support?\nWhat observable result counts as success?"
        state.write_text(
            "# Session state\n\nMode: new-product\n\n## Progress\n\nIntake complete; discovery in progress.\n\n"
            f"## Next open question\n\n{question}\n\n"
            "## Discovery decisions\n\nPaper walkthrough chosen; research deferred.\n\n"
            "## MVP owner decision\n\nPending owner scope-and-acceptance approval.\n",
            encoding="utf-8",
        )
        before_files = {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()}

        restored = restore_task(self.project, task_id)
        again = restore_task(self.project, task_id)

        self.assertEqual(restored, again)
        self.assertEqual(restored["socrates_chat_request"]["next_open_question"], question)
        self.assertEqual(restored["memory"]["socrates_chat"]["thread_id"], "socrates-new-product")
        self.assertEqual(restored["memory"]["lifecycle"]["next_action"], "discovery")
        self.assertEqual(restored["memory"]["steps"][0]["status"], "done")
        self.assertEqual(restored["pending_requests"], [])
        self.assertEqual([item["idempotency_key"] for item in restored["pending_results"]], ["product-research-result"])
        self.assertEqual(
            {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()},
            before_files,
        )
        with self.assertRaisesRegex(ValueError, "only the orchestrator"):
            acknowledge_result(self.project, "product-research-result", actor="explore")
        self.assertTrue(acknowledge_result(self.project, "product-research-result"))
        self.assertFalse(acknowledge_result(self.project, "product-research-result"))
        self.assertEqual(restore_task(self.project, task_id)["pending_results"], [])
        self.assertFalse(implementation_readiness(self.project, task_id)["ready"])

    def test_new_product_restore_respects_custom_task_root_and_empty_question(self) -> None:
        profile_path = self.project / ".agent-fabric/profile.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        profile["task_specs"]["root"] = "design/tasks"
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
        result = start_task(self.project, "New product", "planned", new_product=True)
        state = Path(result["package"]) / "session-state.md"
        state.write_text(
            "# Session state\n\nMode: new-product\n\n## Next open question\n\n"
            "## MVP owner decision\n\nApproved exact scope and acceptance; source: owner-chat-1.\n",
            encoding="utf-8",
        )

        restored = restore_task(self.project, result["task_id"])

        self.assertEqual(restored["socrates_chat_request"]["session_state"], "design/tasks/active/new-product/session-state.md")
        self.assertEqual(restored["socrates_chat_request"]["next_open_question"], "")
        self.assertFalse((self.project / "docs/specs").exists())
        self.assertFalse(implementation_readiness(self.project, result["task_id"])["ready"])

    def test_new_product_restore_rejects_ambiguous_saved_question_without_writes(self) -> None:
        result = start_task(self.project, "New product", "planned", new_product=True)
        state = Path(result["package"]) / "session-state.md"
        for content in (
            "# Session state\n\nMode: new-product\n",
            "# Session state\n\nMode: new-product\n\n## Next open question\n\nFirst?\n\n## Next open question\n\nSecond?\n",
        ):
            state.write_text(content, encoding="utf-8")
            before = (self.project / ".agent-fabric/memory.db").read_bytes()
            with self.assertRaisesRegex(ValueError, "one Next open question"):
                restore_task(self.project, result["task_id"])
            self.assertEqual(state.read_text(encoding="utf-8"), content)
            self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), before)

    def test_new_product_cli_keeps_both_previews_separate_from_apply(self) -> None:
        project = self.project.parent / "empty-product"
        project.mkdir()
        init_arguments = [
            "ai-agent-fabric", "project", "init", str(project), "--client", "codex",
            "--home", str(self.home), "--require-empty",
        ]
        output = io.StringIO()
        with mock.patch.object(sys, "argv", init_arguments + ["--preview"]), redirect_stdout(output):
            main()
        self.assertIn(str(project / ".agent-fabric/profile.json"), output.getvalue())
        self.assertEqual(list(project.iterdir()), [])
        with mock.patch.object(sys, "argv", init_arguments), redirect_stdout(io.StringIO()):
            main()
        start_arguments = [
            "ai-agent-fabric", "start", str(project), "--title", "New product", "--type", "planned",
            "--new-product", "--home", str(self.home), "--json",
        ]
        output = io.StringIO()
        with mock.patch.object(sys, "argv", start_arguments), redirect_stdout(output):
            main()
        self.assertEqual(json.loads(output.getvalue())["mode"], "new-product")
        self.assertFalse((project / "docs").exists())
        output = io.StringIO()
        with mock.patch.object(sys, "argv", start_arguments + ["--apply"]), redirect_stdout(output):
            main()
        applied = json.loads(output.getvalue())
        self.assertEqual(applied["created"]["socrates_chat_request"]["mode"], "new-product")
        self.assertEqual(restore_task(project, applied["task_id"])["memory"]["session"]["status"], "awaiting-socrates-chat")

    def _write_mvp_scope(self, package: Path) -> None:
        """Для MVP-тестов заполнить только task-local контракт, отдельно от пояснений spec."""
        (package / "mvp-scope.json").write_text(json.dumps({
            "schema_version": 1,
            "scope": ["One offline checklist for one user."],
            "exclusions": ["Synchronization."],
            "acceptance_criteria": ["A saved checklist opens offline."],
            "constraints": [],
        }), encoding="utf-8")

    def _new_product_discovery(self, task_id: str = "new-product") -> tuple[Path, dict[str, object], str]:
        """Подготовить только fixture discovery; решение в memory намеренно ещё отсутствует."""
        result = start_task(self.project, "New product", "planned", task_id, new_product=True)
        package = Path(result["package"])
        claim_socrates_chat(self.project, task_id, f"socrates-{task_id}")
        self._write_mvp_scope(package)
        (package / "spec.md").write_text(
            "# MVP\n\n## Scope\n\nOne offline checklist for one user.\n\n"
            "## Non-Goals\n\nNo synchronization.\n\n## Acceptance Criteria\n\nA saved checklist opens offline.\n",
            encoding="utf-8",
        )
        intake = package / "evidence/intake.md"
        intake.write_text("# Intake complete\n", encoding="utf-8")
        transition_step(
            self.project, task_id, "intake", "done",
            str(intake.relative_to(self.project)).replace("\\", "/"), "intake-complete",
        )
        preview = new_product_mvp_preview(self.project, task_id)
        decision = package / "evidence/mvp-owner-decision.md"
        decision.write_text(
            "# Owner decision\n\nOwner explicitly approves this contract; source owner-chat-1.\n\n"
            + json.dumps(preview["scope"], indent=2) + "\n",
            encoding="utf-8",
        )
        return package, preview, str(decision.relative_to(self.project)).replace("\\", "/")

    def test_new_product_mvp_gate_rejects_prose_closure_skip_and_planning_request(self) -> None:
        package, preview, decision = self._new_product_discovery()
        source = self.project.parent / "historical-product-notes.md"
        source.write_text(
            "# Earlier MVP decision\n\nMVP approved for the earlier offline checklist proposal.\n",
            encoding="utf-8",
        )
        research = package / "research.md"
        research.write_text(
            research.read_text(encoding="utf-8")
            + "\n## Existing materials review\n\n"
            "historical-product-notes.md, Earlier MVP decision: says MVP approved historically, "
            "not a current owner decision on this scope and acceptance criteria.\n"
            "Next question: which earlier decisions still apply?\n",
            encoding="utf-8",
        )
        state = package / "session-state.md"
        state.write_text(state.read_text(encoding="utf-8").replace("Pending.", "Approved by owner."), encoding="utf-8")
        before = (self.project / ".agent-fabric/memory.db").read_bytes()
        for status in ("done", "skipped"):
            with self.assertRaisesRegex(PermissionError, "current MVP owner approval"):
                transition_step(self.project, "new-product", "discovery", status, decision, "discovery-complete")
        with self.assertRaisesRegex(PermissionError, "current MVP owner approval"):
            transition_step(self.project, "new-product", "plan", "in-progress")
        with self.assertRaisesRegex(PermissionError, "current MVP owner approval"):
            submit_request(self.project, {
                "idempotency_key": "unapproved-plan",
                "session_id": "new-product",
                "task_id": "new-product",
                "agent": "plan",
                "scope_artifact": preview["scope_artifact"],
                "input_artifacts": [preview["scope_artifact"]],
                "required_outputs": ["plan.md"],
            })
        restored = restore_task(self.project, "new-product")
        self.assertFalse(any(item["kind"] == "new-product-mvp-approved" for item in restored["memory"]["records"]))
        self.assertEqual(restored["memory"]["lifecycle"]["next_action"], "discovery")
        self.assertEqual(restored["memory"]["steps"][1]["status"], "in-progress")
        self.assertEqual(restored["memory"]["steps"][2]["status"], "pending")
        self.assertEqual(restored["pending_requests"], [])
        self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), before)

    def test_new_product_mvp_approval_survives_restore_and_unlocks_only_planning(self) -> None:
        package, preview, decision = self._new_product_discovery()
        before = (self.project / ".agent-fabric/memory.db").read_bytes()
        self.assertEqual(new_product_mvp_preview(self.project, "new-product"), preview)
        self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), before)

        approved = attest_new_product_mvp_approval(
            self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision,
            thread_id="socrates-new-product",
        )
        restored = restore_task(self.project, "new-product")
        approval_records = [item for item in restored["memory"]["records"] if item["kind"] == "new-product-mvp-approved"]
        self.assertEqual(approval_records[0]["evidence"], approved)
        self.assertEqual(approved["spec_sha256"], preview["spec_sha256"])
        self.assertEqual(approved["spec_revision"], preview["spec_revision"])
        self.assertEqual(approved["scope_sha256"], preview["scope_sha256"])
        self.assertEqual(approved["scope"], preview["scope"])
        self.assertEqual(approved["task_id"], "new-product")
        self.assertEqual(approved["approval_method"], "agent-attested-chat")
        self.assertEqual(restored["memory"]["lifecycle"]["next_action"], "discovery")
        result = transition_step(self.project, "new-product", "discovery", "done", decision, "mvp-approved")
        self.assertEqual(result["next_action"], "plan")
        self.assertEqual(restore_task(self.project, "new-product")["memory"]["steps"][2]["status"], "in-progress")
        self.assertFalse(implementation_readiness(self.project, "new-product")["ready"])
        self.assertFalse(json.loads((package / "approval.json").read_text(encoding="utf-8"))["approved"])

    def test_new_product_mvp_gate_rechecks_contract_and_exact_decision_evidence(self) -> None:
        for change in ("scope", "exclusions", "acceptance_criteria", "constraints", "decision"):
            with self.subTest(change=change):
                task_id = "product-" + change.replace("_", "-")
                package, preview, decision = self._new_product_discovery(task_id)
                attest_new_product_mvp_approval(
                    self.project, task_id, preview["scope_sha256"], "owner-chat-1", decision,
                    thread_id=f"socrates-{task_id}",
                )
                request = {
                    "idempotency_key": f"{task_id}-plan",
                    "session_id": task_id,
                    "task_id": task_id,
                    "agent": "plan",
                    "scope_artifact": preview["scope_artifact"],
                    "input_artifacts": [preview["scope_artifact"]],
                    "required_outputs": ["plan.md"],
                }
                submit_request(self.project, request)
                if change == "decision":
                    (self.project / decision).write_text("# Changed decision evidence\n", encoding="utf-8")
                else:
                    scope_path = package / "mvp-scope.json"
                    scope = json.loads(scope_path.read_text(encoding="utf-8"))
                    scope[change].append("Changed owner contract.")
                    scope_path.write_text(json.dumps(scope), encoding="utf-8")
                before = (self.project / ".agent-fabric/memory.db").read_bytes()
                with self.assertRaisesRegex(PermissionError, "current MVP owner approval"):
                    transition_step(self.project, task_id, "discovery", "done", decision, "mvp-approved")
                with self.assertRaises(PermissionError):
                    mark_request_dispatched(self.project, request["idempotency_key"])
                with self.assertRaisesRegex(PermissionError, "current MVP owner approval"):
                    submit_request(self.project, {**request, "idempotency_key": f"{task_id}-new-plan"})
                diagnostic = pending_requests(self.project, task_id)[0]["dispatch_guard"]
                self.assertEqual(diagnostic["state"], "blocked" if change == "decision" else "obsolete")
                self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), before)
                fresh = new_product_mvp_preview(self.project, task_id)
                new_decision = package / "evidence/mvp-owner-decision-2.md"
                new_decision.write_text(
                    "# Explicit owner-chat-2 decision\n\n" + json.dumps(fresh["scope"], indent=2) + "\n",
                    encoding="utf-8",
                )
                decision_reference = str(new_decision.relative_to(self.project)).replace("\\", "/")
                attest_new_product_mvp_approval(
                    self.project, task_id, fresh["scope_sha256"], "owner-chat-2", decision_reference,
                    thread_id=f"socrates-{task_id}",
                )
                self.assertEqual(transition_step(self.project, task_id, "discovery", "done", decision_reference, "mvp-reapproved")["next_action"], "plan")
                if change == "decision":
                    self.assertTrue(mark_request_dispatched(self.project, request["idempotency_key"]))
                else:
                    with self.assertRaisesRegex(PermissionError, "obsolete"):
                        mark_request_dispatched(self.project, request["idempotency_key"])
                    self.assertFalse(submit_request(self.project, request))
                    replacement = {**request, "idempotency_key": f"{task_id}-replacement-plan"}
                    self.assertTrue(submit_request(self.project, replacement))
                    self.assertTrue(mark_request_dispatched(self.project, replacement["idempotency_key"]))
                    self.assertEqual(pending_requests(self.project, task_id)[0]["dispatch_guard"], diagnostic)
                approvals = [item for item in restore_task(self.project, task_id)["memory"]["records"] if item["kind"] == "new-product-mvp-approved"]
                self.assertEqual(len(approvals), 2)

    def test_new_product_editorial_spec_and_revision_edits_preserve_semantic_approval(self) -> None:
        package, preview, decision = self._new_product_discovery()
        attest_new_product_mvp_approval(
            self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision,
            thread_id="socrates-new-product",
        )
        request = {
            "idempotency_key": "editorial-plan", "session_id": "new-product", "task_id": "new-product",
            "agent": "plan", "scope_artifact": preview["scope_artifact"],
            "input_artifacts": [preview["scope_artifact"]], "required_outputs": ["plan.md"],
        }
        self.assertTrue(submit_request(self.project, request))
        spec = package / "spec.md"
        spec.write_text(spec.read_text(encoding="utf-8") + "\n## Rationale\n\nEditorial clarification.\n", encoding="utf-8")
        metadata_path = package / "task.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["workflow"]["spec_revision"] += 1
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        scope_path = package / "mvp-scope.json"
        scope_path.write_text(
            json.dumps(dict(reversed(list(preview["scope"].items()))), indent=4) + "\n",
            encoding="utf-8",
        )
        before = (self.project / ".agent-fabric/memory.db").read_bytes()
        fresh = new_product_mvp_preview(self.project, "new-product")
        self.assertEqual(fresh["scope"], preview["scope"])
        self.assertEqual(fresh["scope_sha256"], preview["scope_sha256"])
        self.assertNotEqual(fresh["spec_sha256"], preview["spec_sha256"])
        self.assertEqual(fresh["spec_revision"], preview["spec_revision"] + 1)
        pending = pending_requests(self.project, "new-product")[0]
        self.assertEqual(pending["payload"], request)
        self.assertNotIn("dispatch_guard", pending)
        self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), before)
        self.assertTrue(mark_request_dispatched(self.project, request["idempotency_key"]))
        self.assertEqual(transition_step(
            self.project, "new-product", "discovery", "done", decision, "mvp-approved",
        )["next_action"], "plan")
        self.assertFalse(implementation_readiness(self.project, "new-product")["ready"])
        with self.assertRaisesRegex(ValueError, "workflow order"):
            transition_step(self.project, "new-product", "implementation", "in-progress")
        approvals = [item for item in restore_task(self.project, "new-product")["memory"]["records"] if item["kind"] == "new-product-mvp-approved"]
        self.assertEqual(len(approvals), 1)

    def test_new_product_semantic_approval_does_not_weaken_full_implementation_binding(self) -> None:
        package, preview, decision = self._new_product_discovery()
        attest_new_product_mvp_approval(
            self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision,
            thread_id="socrates-new-product",
        )
        kepler_path = package / "kepler.json"
        kepler = json.loads(kepler_path.read_text(encoding="utf-8"))
        kepler["verdict"] = "advice"
        kepler["artifact_digests"] = {
            name: hashlib.sha256((package / name).read_bytes()).hexdigest()
            for name in ("spec.md", "research.md", "plan.md")
        }
        kepler_path.write_text(json.dumps(kepler), encoding="utf-8")
        self.assertFalse(implementation_readiness(self.project, "new-product")["ready"])
        reviewed = approval_preview(self.project, "new-product")["kepler_verdict_sha256"]
        attest_chat_approval(self.project, "new-product", reviewed, "reviewed-package-owner-chat")
        self.assertTrue(implementation_readiness(self.project, "new-product")["ready"])
        spec = package / "spec.md"
        spec.write_text(spec.read_text(encoding="utf-8") + "\nEditorial explanation.\n", encoding="utf-8")
        metadata_path = package / "task.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["workflow"]["spec_revision"] += 1
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        self.assertEqual(new_product_mvp_preview(self.project, "new-product")["scope_sha256"], preview["scope_sha256"])
        self.assertEqual(transition_step(
            self.project, "new-product", "discovery", "done", decision, "mvp-still-approved",
        )["next_action"], "plan")
        readiness = implementation_readiness(self.project, "new-product")
        self.assertFalse(readiness["ready"])
        self.assertIn("Approval must apply to the current spec revision", readiness["reasons"])
        self.assertIn("Kepler verdict does not match the current spec, research, and plan content", readiness["reasons"])

    def test_new_product_scope_validation_rejects_ambiguous_or_incomplete_contract_read_only(self) -> None:
        package, preview, _ = self._new_product_discovery()
        scope_path = package / "mvp-scope.json"
        invalid = [
            "[]", "{",
            json.dumps({**preview["scope"], "schema_version": True}),
            json.dumps({**preview["scope"], "notes": "Not part of the contract"}),
            json.dumps({key: value for key, value in preview["scope"].items() if key != "exclusions"}),
            json.dumps({**preview["scope"], "scope": []}),
            json.dumps({**preview["scope"], "acceptance_criteria": [" "]}),
            json.dumps({**preview["scope"], "constraints": "Offline"}),
            json.dumps({**preview["scope"], "exclusions": [1]}),
            json.dumps(preview["scope"])[:-1] + ", \"scope\": [\"Ambiguous replacement\"]}",
        ]
        for content in invalid:
            with self.subTest(content=content):
                scope_path.write_text(content, encoding="utf-8")
                before = {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()}
                with self.assertRaisesRegex(ValueError, "mvp-scope.json"):
                    new_product_mvp_preview(self.project, "new-product")
                self.assertEqual(
                    {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()},
                    before,
                )

    def test_new_product_legacy_approval_and_unpinned_queue_fail_closed_without_migration(self) -> None:
        package, preview, decision = self._new_product_discovery()
        approved = attest_new_product_mvp_approval(
            self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision,
            thread_id="socrates-new-product",
        )
        legacy = {key: value for key, value in approved.items() if key not in {"scope", "scope_sha256"}}
        legacy["scope_artifact"] = str((package / "spec.md").relative_to(self.project)).replace("\\", "/")
        request = {
            "idempotency_key": "legacy-plan", "session_id": "new-product", "task_id": "new-product",
            "agent": "plan", "scope_artifact": preview["scope_artifact"],
            "input_artifacts": [preview["scope_artifact"]], "required_outputs": ["plan.md"],
        }
        # Исторические строки создаются только в изолированной fixture: прежний request
        # мог иметь даже правильный путь, но не имел внутреннего semantic pin.
        connection = sqlite3.connect(self.project / ".agent-fabric/memory.db")
        try:
            schema = connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
            connection.execute(
                "UPDATE records SET evidence_json=? WHERE kind='new-product-mvp-approved'",
                (json.dumps(legacy),),
            )
            connection.execute(
                "INSERT INTO delegation_requests(idempotency_key, session_id, agent, payload_json) VALUES (?, ?, ?, ?)",
                ("legacy-plan", "new-product", "plan", json.dumps(request)),
            )
            connection.commit()
        finally:
            connection.close()
        (package / "mvp-scope.json").unlink()
        with self.assertRaisesRegex(ValueError, "legacy spec-only approvals cannot authorize"):
            new_product_mvp_preview(self.project, "new-product")
        self.assertEqual(pending_requests(self.project, "new-product")[0]["dispatch_guard"]["reason"], "mvp-scope-unavailable")
        self._write_mvp_scope(package)
        before = (self.project / ".agent-fabric/memory.db").read_bytes()
        with self.assertRaisesRegex(PermissionError, "Legacy spec-only approval is insufficient"):
            transition_step(self.project, "new-product", "discovery", "done", decision, "legacy-approval")
        with self.assertRaisesRegex(PermissionError, "obsolete"):
            mark_request_dispatched(self.project, "legacy-plan")
        self.assertEqual(pending_requests(self.project, "new-product")[0]["dispatch_guard"], {
            "state": "obsolete", "reason": "mvp-scope-pin-mismatch", "recommended_action": "replace-plan-request",
        })
        self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), before)
        # Повторно фиксируется тот же явный owner-chat-1, без нового вопроса/решения.
        attest_new_product_mvp_approval(
            self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision,
            thread_id="socrates-new-product",
        )
        with self.assertRaisesRegex(PermissionError, "obsolete"):
            mark_request_dispatched(self.project, "legacy-plan")
        replacement = {**request, "idempotency_key": "replacement-plan"}
        self.assertTrue(submit_request(self.project, replacement))
        self.assertTrue(mark_request_dispatched(self.project, "replacement-plan"))
        connection = sqlite3.connect(self.project / ".agent-fabric/memory.db")
        try:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], MEMORY_SCHEMA_VERSION)
            self.assertEqual(connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall(), schema)
        finally:
            connection.close()

    def test_new_product_plan_scope_enforcement_preserves_progress_running_and_unrelated_work(self) -> None:
        package, preview, decision = self._new_product_discovery()
        attest_new_product_mvp_approval(
            self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision,
            thread_id="socrates-new-product",
        )
        request = {
            "idempotency_key": "running-plan", "session_id": "new-product", "task_id": "new-product",
            "agent": "plan", "scope_artifact": preview["scope_artifact"],
            "input_artifacts": [preview["scope_artifact"]], "required_outputs": ["plan.md"],
        }
        for invalid in (
            {**request, "scope_artifact": str((package / "spec.md").relative_to(self.project)).replace("\\", "/")},
            {**request, "task_id": "other-task"},
            {**request, "_new_product_mvp_scope_sha256": preview["scope_sha256"]},
        ):
            with self.assertRaises(ValueError):
                submit_request(self.project, invalid)
        transition_step(self.project, "new-product", "discovery", "done", decision, "mvp-approved")
        progress = restore_task(self.project, "new-product")["memory"]["steps"]
        self.assertTrue(submit_request(self.project, request))
        self.assertTrue(mark_request_dispatched(self.project, request["idempotency_key"]))
        self.assertTrue(submit_request(self.project, {**request, "idempotency_key": "queued-plan"}))
        unrelated = {**request, "agent": "explore", "idempotency_key": "unrelated-research"}
        self.assertTrue(submit_request(self.project, unrelated))
        changed = {**preview["scope"], "scope": ["Owner explicitly requests two offline checklists."]}
        (package / "mvp-scope.json").write_text(json.dumps(changed), encoding="utf-8")
        new_decision = package / "evidence/mvp-owner-decision-2.md"
        new_decision.write_text(
            "# Explicit owner-chat-2 decision\n\n" + json.dumps(changed, indent=2) + "\n",
            encoding="utf-8",
        )
        self.assertTrue(mark_request_dispatched(self.project, unrelated["idempotency_key"]))
        self.assertFalse(mark_request_dispatched(self.project, request["idempotency_key"]))
        attest_new_product_mvp_approval(
            self.project, "new-product", new_product_mvp_preview(self.project, "new-product")["scope_sha256"],
            "owner-chat-2", str(new_decision.relative_to(self.project)).replace("\\", "/"),
            thread_id="socrates-new-product",
        )
        with self.assertRaisesRegex(PermissionError, "obsolete"):
            mark_request_dispatched(self.project, "queued-plan")
        restored = restore_task(self.project, "new-product")
        self.assertEqual(restored["memory"]["steps"], progress)
        self.assertEqual(restored["memory"]["lifecycle"]["next_action"], "plan")
        research = next(item for item in restored["pending_requests"] if item["agent"] == "explore")
        self.assertEqual(research["payload"], unrelated)
        self.assertNotIn("dispatch_guard", research)
        running = next(item for item in restored["pending_requests"] if item["idempotency_key"] == "running-plan")
        self.assertNotIn("dispatch_guard", running)
        self.assertTrue(submit_result(self.project, {
            "idempotency_key": "running-plan-result", "request_id": "running-plan", "session_id": "new-product",
            "agent": "plan", "summary": "Existing dispatched work retained for reconciliation.",
            "artifacts": [], "findings": [], "decisions": [],
        }))

    def test_new_product_mvp_gate_preserves_owner_tags_and_decision_binding(self) -> None:
        _, preview, decision = self._new_product_discovery()
        approved = attest_new_product_mvp_approval(
            self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision,
            thread_id="socrates-new-product",
        )
        for field, value in (
            ("approved", 1), ("approved_by", "agent"), ("approval_method", "interactive-terminal"),
            ("chat_reference", " "), ("task_id", "other-task"), ("scope_sha256", "0" * 64),
            ("scope_artifact", "spec.md"), ("decision_artifact_sha256", "0" * 64),
        ):
            with self.subTest(field=field):
                connection = sqlite3.connect(self.project / ".agent-fabric/memory.db")
                try:
                    connection.execute(
                        "UPDATE records SET evidence_json=? WHERE kind='new-product-mvp-approved'",
                        (json.dumps({**approved, field: value}),),
                    )
                    connection.commit()
                finally:
                    connection.close()
                before = (self.project / ".agent-fabric/memory.db").read_bytes()
                with self.assertRaisesRegex(PermissionError, "current MVP owner approval"):
                    transition_step(self.project, "new-product", "discovery", "done", decision, "invalid-approval")
                self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), before)

    def test_new_product_mvp_attestation_requires_claim_current_preview_and_local_evidence(self) -> None:
        result = start_task(self.project, "New product", "planned", new_product=True)
        package = Path(result["package"])
        self._write_mvp_scope(package)
        preview = new_product_mvp_preview(self.project, "new-product")
        decision_path = package / "evidence/mvp.md"
        decision_path.write_text("# Explicit owner decision\n", encoding="utf-8")
        decision = str(decision_path.relative_to(self.project)).replace("\\", "/")
        arguments = (self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision)
        with self.assertRaisesRegex(PermissionError, "claimed separate Socrates chat"):
            attest_new_product_mvp_approval(*arguments, thread_id="socrates-new-product")
        with self.assertRaisesRegex(ValueError, "only the orchestrator"):
            attest_new_product_mvp_approval(*arguments, actor="explore", thread_id="socrates-new-product")
        claim_socrates_chat(self.project, "new-product", "socrates-new-product")
        with self.assertRaisesRegex(ValueError, "changed after preview"):
            attest_new_product_mvp_approval(
                self.project, "new-product", preview["spec_sha256"], "owner-chat-1", decision,
                thread_id="socrates-new-product",
            )
        scope_path = package / "mvp-scope.json"
        scope = json.loads(scope_path.read_text(encoding="utf-8"))
        scope["scope"].append("Changed scope.")
        scope_path.write_text(json.dumps(scope), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed after preview"):
            attest_new_product_mvp_approval(*arguments, thread_id="socrates-new-product")
        fresh = new_product_mvp_preview(self.project, "new-product")
        (self.project / "foreign.md").write_text("# Not task-local evidence\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "inside this task"):
            attest_new_product_mvp_approval(
                self.project, "new-product", fresh["scope_sha256"], "owner-chat-1", "foreign.md",
                thread_id="socrates-new-product",
            )
        with self.assertRaises((OSError, ValueError)):
            attest_new_product_mvp_approval(
                self.project, "new-product", fresh["scope_sha256"], "owner-chat-1",
                "docs/specs/active/new-product/evidence/missing.md",
                thread_id="socrates-new-product",
            )
        with self.assertRaisesRegex(ValueError, "claimed Socrates attestation"):
            record(self.project, "new-product", "new-product-mvp-approved", "orchestrator", "prose-approval", {})
        self.assertFalse(any(item["kind"] == "new-product-mvp-approved" for item in restore_task(self.project, "new-product")["memory"]["records"]))

    def test_new_product_mvp_attestation_rejects_absent_invalid_and_mismatched_thread_without_writes(self) -> None:
        _, preview, decision = self._new_product_discovery()
        other = start_task(self.project, "Other task", "small-bug")
        claim_socrates_chat(self.project, other["task_id"], "socrates-other-task")
        arguments = (self.project, "new-product", preview["scope_sha256"], "owner-chat-1", decision)
        before = {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()}

        with self.assertRaisesRegex(TypeError, "thread_id"):
            attest_new_product_mvp_approval(*arguments)
        self.assertEqual(
            {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()},
            before,
        )
        for thread_id, error, message in (
            (None, ValueError, "thread id must be safe"),
            ("", ValueError, "thread id must be safe"),
            ("unsafe thread", ValueError, "thread id must be safe"),
            ("another-thread", PermissionError, "does not match the claimed Socrates chat"),
            ("socrates-other-task", PermissionError, "does not match the claimed Socrates chat"),
            ("owner-chat-1", PermissionError, "does not match the claimed Socrates chat"),
        ):
            with self.subTest(thread_id=thread_id):
                with self.assertRaisesRegex(error, message):
                    attest_new_product_mvp_approval(*arguments, thread_id=thread_id)
                self.assertEqual(
                    {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()},
                    before,
                )

        approved = attest_new_product_mvp_approval(*arguments, thread_id="socrates-new-product")
        approvals = [item for item in restore_task(self.project, "new-product")["memory"]["records"] if item["kind"] == "new-product-mvp-approved"]
        self.assertEqual([item["evidence"] for item in approvals], [approved])
        self.assertEqual(approved["chat_reference"], "owner-chat-1")

    def test_new_product_task_start_audit_prevents_removing_mode_to_bypass_mvp_gate(self) -> None:
        package, preview, decision = self._new_product_discovery()
        state = package / "session-state.md"
        state.write_text(state.read_text(encoding="utf-8").replace("Mode: new-product\n", ""), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "saved New Product mode"):
            transition_step(self.project, "new-product", "discovery", "done", decision, "remove-marker")

    def test_new_product_mvp_cli_preview_and_attestation_keep_steps_separate(self) -> None:
        package, preview, decision = self._new_product_discovery()
        arguments = [
            "ai-agent-fabric", "socrates", "approve-mvp", str(self.project),
            "--session", "new-product", "--home", str(self.home), "--json",
        ]
        before = {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()}
        output = io.StringIO()
        with mock.patch.object(sys, "argv", arguments + ["--preview"]), redirect_stdout(output):
            main()
        self.assertEqual(json.loads(output.getvalue()), preview)
        self.assertEqual(
            {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()},
            before,
        )
        write_arguments = arguments + [
            "--reviewed-scope-sha256", preview["scope_sha256"],
            "--chat-reference", "owner-chat-1", "--artifact", decision,
        ]
        errors = io.StringIO()
        with mock.patch.object(sys, "argv", write_arguments), redirect_stdout(io.StringIO()), redirect_stderr(errors):
            with self.assertRaises(SystemExit) as rejected:
                main()
        self.assertEqual(rejected.exception.code, 2)
        self.assertIn("--thread-id", errors.getvalue())
        self.assertEqual(
            {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()},
            before,
        )
        with mock.patch.object(sys, "argv", write_arguments + ["--thread-id", "another-thread"]), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(PermissionError, "does not match the claimed Socrates chat"):
                main()
        self.assertEqual(
            {path.relative_to(self.project): path.read_bytes() for path in self.project.rglob("*") if path.is_file()},
            before,
        )
        output = io.StringIO()
        with mock.patch.object(sys, "argv", write_arguments + ["--thread-id", "socrates-new-product"]), redirect_stdout(output):
            main()
        self.assertTrue(json.loads(output.getvalue())["approved"])
        self.assertEqual(restore_task(self.project, "new-product")["memory"]["lifecycle"]["next_action"], "discovery")

    def test_new_product_v1_rejects_other_client_bindings_without_changing_normal_plumbing(self) -> None:
        for client in ("copilot", "claude"):
            with self.subTest(client=client):
                project = self.project.parent / f"project-{client}"
                project.mkdir()
                onboard_project(project, client, self.home, "test")
                before = (project / ".agent-fabric/memory.db").read_bytes()
                arguments = [
                    "ai-agent-fabric", "start", str(project), "--title", "New product", "--type", "planned",
                    "--new-product", "--home", str(self.home), "--json",
                ]
                for extra in ([], ["--apply"]):
                    with mock.patch.object(sys, "argv", arguments + extra), redirect_stdout(io.StringIO()):
                        with self.assertRaisesRegex(ValueError, "Codex-bound project"):
                            main()
                with self.assertRaisesRegex(ValueError, "Codex-bound project"):
                    create_task(project, "New product", "planned", new_product=True)
                self.assertFalse((project / "docs").exists())
                self.assertEqual((project / ".agent-fabric/memory.db").read_bytes(), before)
                ordinary = start_task(project, "Ordinary feature", "planned")
                self.assertNotIn("mode", ordinary)
                claim_socrates_chat(project, ordinary["task_id"], f"socrates-{client}")
                package = Path(ordinary["package"])
                for step in ("intake", "discovery"):
                    evidence = package / "evidence" / f"{step}.md"
                    evidence.write_text(f"# Ordinary {step}\n", encoding="utf-8")
                    result = transition_step(
                        project, ordinary["task_id"], step, "done",
                        str(evidence.relative_to(project)).replace("\\", "/"), f"{step}-complete",
                    )
                self.assertEqual(result["next_action"], "plan")
                request = {
                    "idempotency_key": f"ordinary-{client}-plan", "session_id": ordinary["task_id"],
                    "task_id": ordinary["task_id"], "agent": "plan",
                    "scope_artifact": str((package / "spec.md").relative_to(project)).replace("\\", "/"),
                    "input_artifacts": [], "required_outputs": ["plan.md"],
                }
                self.assertTrue(submit_request(project, request))
                pending = pending_requests(project, ordinary["task_id"])[0]
                self.assertEqual(set(pending), {"idempotency_key", "agent", "status", "payload", "created_at"})
                self.assertEqual(pending["payload"], request)
                self.assertTrue(mark_request_dispatched(project, request["idempotency_key"]))
                self.assertFalse(implementation_readiness(project, ordinary["task_id"])["ready"])

    def test_start_requires_a_separate_socrates_chat_claim(self) -> None:
        result = start_task(self.project, "Example task", "small-bug", "example-task")

        request = result["socrates_chat_request"]
        self.assertEqual(request["owner"], "root")
        self.assertEqual(request["action"], "create-separate-socrates-chat")
        self.assertNotIn("socrates_handoff", result)
        restored = restore_task(self.project, "example-task")
        self.assertEqual(restored["socrates_chat_request"], request)
        self.assertEqual(restored["socrates_chat_request"]["task_id"], "example-task")
        self.assertEqual(restored["memory"]["session"]["id"], "example-task")
        self.assertEqual(restored["memory"]["session"]["status"], "awaiting-socrates-chat")
        self.assertEqual(
            [record["kind"] for record in restored["memory"]["records"]],
            ["task-started"],
        )
        with self.assertRaisesRegex(PermissionError, "claimed separate Socrates chat"):
            transition_step(self.project, "example-task", "intake", "in-progress")
        claimed = claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        self.assertEqual(claimed["next_action"], "intake")
        self.assertEqual(claimed["thread_id"], "socrates-example-task")
        self.assertEqual(
            claim_socrates_chat(self.project, "example-task", "socrates-example-task"),
            claimed,
        )
        claimed_restore = restore_task(self.project, "example-task")
        self.assertEqual(claimed_restore["memory"]["session"]["status"], "active")
        self.assertEqual(claimed_restore["memory"]["socrates_chat"]["thread_id"], "socrates-example-task")

    def test_memory_migration_prepares_a_claim_for_an_existing_active_task(self) -> None:
        import sqlite3

        start_task(self.project, "Example task", "small-bug", "example-task")
        connection = sqlite3.connect(self.project / ".agent-fabric/memory.db")
        try:
            connection.execute("DELETE FROM socrates_chats WHERE session_id='example-task'")
            connection.execute("UPDATE sessions SET status='active' WHERE id='example-task'")
            connection.execute("PRAGMA user_version=9")
            connection.commit()
        finally:
            connection.close()

        initialize(self.project)

        restored = restore_task(self.project, "example-task")
        self.assertEqual(restored["memory"]["session"]["status"], "awaiting-socrates-chat")
        self.assertEqual(restored["memory"]["socrates_chat"]["status"], "awaiting-claim")

    def test_explicit_chat_binding_is_preserved_by_restore_and_cannot_be_substituted(self) -> None:
        # Fixture IDs проверяют guard, а не утверждают наличие реальных Desktop chat identities.
        start_task(self.project, "Manual transfer fixture", "small-bug", "manual-transfer")
        pending = restore_task(self.project, "manual-transfer")
        self.assertEqual(pending["memory"]["socrates_chat"]["status"], "awaiting-claim")
        self.assertIsNone(pending["memory"]["socrates_chat"]["thread_id"])
        with self.assertRaises(PermissionError):
            transition_step(self.project, "manual-transfer", "intake", "in-progress")
        claim_socrates_chat(self.project, "manual-transfer", "fixture-separate-chat")
        restored = restore_task(self.project, "manual-transfer")
        self.assertEqual(restored["memory"]["socrates_chat"]["thread_id"], "fixture-separate-chat")
        with self.assertRaisesRegex(ValueError, "different Socrates chat"):
            claim_socrates_chat(self.project, "manual-transfer", "fixture-native-subagent")
        self.assertEqual(restore_task(self.project, "manual-transfer")["memory"]["socrates_chat"]["thread_id"], "fixture-separate-chat")

    def test_russian_start_has_one_ascii_package_session_and_lifecycle(self) -> None:
        result = start_task(self.project, "Проверить и упорядочить каталог компонентов", "small-bug")
        task_id = "review-and-organize-component-catalog"
        self.assertEqual(result["task_id"], task_id)
        restored = restore_task(self.project, task_id)
        self.assertEqual(restored["memory"]["session"]["id"], task_id)
        self.assertEqual(len(restored["memory"]["steps"]), 7)

    def test_unicode_orphan_package_has_preview_and_safe_recovery(self) -> None:
        source = self.project / "docs/specs/active/Проверить-компоненты"
        source.mkdir(parents=True)
        (source / "evidence").mkdir()
        (source / "evidence/README.md").write_text("# Evidence\n", encoding="utf-8")
        (source / "tasks.md").write_text("# Tasks\n", encoding="utf-8")
        (source / "task.json").write_text(json.dumps({"schema_version": 1, "id": "Проверить-компоненты", "title": "Проверить и упорядочить каталог компонентов", "work_class": "small-bug", "status": "active", "tracker": {"provider": "none", "reference": None, "url": None}, "workflow": {"schema_version": 1, "spec_revision": 1, "plan_revision": 1}}), encoding="utf-8")
        preview = recover_unicode_package(self.project, source.name)
        self.assertTrue(source.exists())
        self.assertEqual(preview["task_id"], "review-and-organize-component-catalog")
        result = recover_unicode_package(self.project, source.name, apply=True)
        self.assertFalse(source.exists())
        self.assertTrue(Path(result["package"]).is_dir())
        self.assertEqual(restore_task(self.project, result["task_id"])["memory"]["session"]["id"], result["task_id"])

    def test_failed_start_leaves_no_published_package_or_task_memory(self) -> None:
        with mock.patch("ai_agent_fabric.entrypoints.activate_task_lifecycle", side_effect=RuntimeError("lifecycle failed")):
            with self.assertRaisesRegex(RuntimeError, "lifecycle failed"):
                start_task(self.project, "Will fail", "small-bug")
        self.assertFalse((self.project / "docs/specs/active/will-fail").exists())
        import sqlite3
        connection = sqlite3.connect(self.project / ".agent-fabric/memory.db")
        try:
            self.assertEqual(connection.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
        finally:
            connection.close()

    def test_restore_picker_lists_tasks_and_resolves_number_title_or_id(self) -> None:
        start_task(self.project, "First task", "small-bug", "first-task")
        start_task(self.project, "Second task", "small-bug", "second-task")

        picker = restore_picker(self.project)

        self.assertEqual([item["number"] for item in picker["tasks"]], [1, 2])
        self.assertEqual(restore_picker(self.project, "2")["task_id"], "second-task")
        self.assertEqual(restore_picker(self.project, "First task")["task_id"], "first-task")
        self.assertEqual(restore_picker(self.project, "second-task")["task_id"], "second-task")
        self.assertNotIn("socrates_handoff", picker)

    def test_incomplete_neighbor_does_not_block_restore_across_task_branches(self) -> None:
        start_task(self.project, "First task", "small-bug", "first-task")
        start_task(self.project, "Second task", "small-bug", "second-task")
        claim_socrates_chat(self.project, "first-task", "first-task-chat")
        claim_socrates_chat(self.project, "second-task", "second-task-chat")

        damaged = self.project / "docs/specs/active/damaged-neighbor"
        (damaged / "evidence").mkdir(parents=True)
        (damaged / "tasks.md").write_text("# Retained damaged package\n", encoding="utf-8")
        (damaged / "evidence/notes.md").write_text("Keep this content for owner-directed recovery.\n", encoding="utf-8")
        manifest = damaged / "task.json"
        self.assertFalse(manifest.exists())

        git = shutil.which("git")
        if git is None:
            self.fail("Git is required to verify task-branch switching")

        def run_git(*arguments: str) -> str:
            completed = subprocess.run(
                [git, *arguments], cwd=self.project, check=True, capture_output=True, text=True,
            )
            return completed.stdout.strip()

        run_git("init")
        run_git("config", "user.name", "AI Agent Fabric Test")
        run_git("config", "user.email", "fabric-test@example.invalid")
        branch_marker = self.project / "branch-marker.txt"
        branch_marker.write_text("base\n", encoding="utf-8")
        run_git("add", "branch-marker.txt")
        run_git("commit", "-m", "test branch base")
        default_branch = run_git("branch", "--show-current")
        run_git("checkout", "-b", "task-one")
        branch_marker.write_text("task one\n", encoding="utf-8")
        run_git("add", "branch-marker.txt")
        run_git("commit", "-m", "task one branch")
        run_git("checkout", default_branch)
        run_git("checkout", "-b", "task-two")
        branch_marker.write_text("task two\n", encoding="utf-8")
        run_git("add", "branch-marker.txt")
        run_git("commit", "-m", "task two branch")

        expected_claims = {
            "first-task": "first-task-chat",
            "second-task": "second-task-chat",
        }
        for branch in ("task-one", "task-two", "task-one"):
            run_git("checkout", branch)

            work = work_router(self.project)
            self.assertEqual(work["route"], "select-task")
            self.assertEqual({task["id"] for task in work["tasks"]}, set(expected_claims))
            self.assertEqual(len(work["diagnostics"]), 1)
            diagnostic = work["diagnostics"][0]
            self.assertEqual(diagnostic["task_id"], "damaged-neighbor")
            self.assertEqual(diagnostic["path"], str(manifest))
            self.assertEqual(diagnostic["reason"], "Missing task.json")
            self.assertIn("No supported automatic recovery command applies", diagnostic["guidance"])
            self.assertEqual(work_router(self.project, "damaged-neighbor")["route"], "incomplete-task")

            picker = restore_picker(self.project)
            self.assertEqual({task["id"] for task in picker["tasks"]}, set(expected_claims))
            self.assertEqual(len(picker["diagnostics"]), 1)
            for task_id, expected_thread in expected_claims.items():
                self.assertEqual(restore_picker(self.project, task_id)["task_id"], task_id)
                restored = restore_task(self.project, task_id)
                self.assertEqual(restored["memory"]["socrates_chat"]["thread_id"], expected_thread)

        def package_snapshot(package: Path) -> tuple[tuple[str, str, bytes | None], ...]:
            entries: list[tuple[str, str, bytes | None]] = []
            for path in sorted(package.rglob("*")):
                relative = str(path.relative_to(package)).replace("\\", "/")
                if path.is_dir():
                    entries.append((relative, "directory", None))
                elif path.is_file():
                    entries.append((relative, "file", path.read_bytes()))
                else:
                    entries.append((relative, "other", None))
            return tuple(entries)

        memory_path = self.project / ".agent-fabric/memory.db"
        task_ids = tuple(expected_claims) + ("damaged-neighbor",)

        def related_memory_snapshot() -> tuple[tuple[str, tuple[tuple[object, ...], ...]], ...]:
            placeholders = ",".join("?" for _ in task_ids)
            with closing(sqlite3.connect(memory_path)) as connection:
                return tuple(
                    (table, tuple(connection.execute(
                        f"SELECT * FROM {table} WHERE {key_column} IN ({placeholders}) ORDER BY 1", task_ids,
                    ).fetchall()))
                    for table, key_column in (
                        ("sessions", "id"), ("task_lifecycles", "session_id"),
                        ("socrates_chats", "session_id"), ("records", "session_id"),
                    )
                )

        package_before = package_snapshot(damaged)
        memory_before = related_memory_snapshot()
        with self.assertRaises(ValueError) as direct_error:
            restore_task(self.project, "damaged-neighbor")
        self.assertIn(str(manifest), str(direct_error.exception))
        self.assertIn("Missing task.json", str(direct_error.exception))
        self.assertIn("No supported automatic recovery command applies", str(direct_error.exception))
        with self.assertRaises(ValueError) as picker_error:
            restore_picker(self.project, "damaged-neighbor")
        self.assertIn(str(manifest), str(picker_error.exception))

        cli_error = io.StringIO()
        with mock.patch.object(
            sys, "argv", [
                "ai-agent-fabric", "restore", str(self.project), "damaged-neighbor",
                "--home", str(self.home), "--json",
            ],
        ), redirect_stdout(io.StringIO()), redirect_stderr(cli_error):
            with self.assertRaises(SystemExit) as cli_result:
                main()
        self.assertEqual(cli_result.exception.code, 2)
        self.assertIn(str(manifest), cli_error.getvalue())
        self.assertIn("Missing task.json", cli_error.getvalue())
        self.assertEqual(package_snapshot(damaged), package_before)
        self.assertEqual(related_memory_snapshot(), memory_before)
        self.assertFalse(manifest.exists())

    def test_codex_session_start_hook_is_read_only_and_returns_active_task_data(self) -> None:
        start_task(self.project, "Hook task", "small-bug", "hook-task")
        hook = SOURCE_ROOT / "hooks" / "codex_session_start.py"
        environment = os.environ.copy()
        environment["AI_AGENT_FABRIC_HOME"] = str(self.home)

        result = subprocess.run(
            [sys.executable, str(hook)],
            input=json.dumps({"cwd": str(self.project)}),
            capture_output=True,
            text=True,
            check=True,
            env=environment,
        )

        payload = json.loads(result.stdout)
        context = payload["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(payload["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("hook-task", context)
        self.assertIn("Hook task", context)
        self.assertIn("Restore an existing task only when it matches the user's current request", context)
        self.assertIn("an unrelated active task must not prevent new authorized work", context)
        self.assertIn("If the request is ambiguous, ask which task to continue", context)
        restored = restore_task(self.project, "hook-task")
        self.assertEqual([record["kind"] for record in restored["memory"]["records"]], ["task-started"])

    def test_codex_session_start_distinguishes_empty_picker_from_missing_dispatcher(self) -> None:
        hook = SOURCE_ROOT / "hooks" / "codex_session_start.py"

        def context(home):
            result = subprocess.run(
                [sys.executable, str(hook)], input=json.dumps({"cwd": str(self.project)}),
                capture_output=True, text=True, check=True,
                env={**os.environ, "AI_AGENT_FABRIC_HOME": str(home)},
            )
            return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]

        self.assertIn("no active task record visible", context(self.home))
        failure = context(self.home / "missing")
        self.assertIn("Task state is unknown", failure)
        self.assertNotIn("no active task", failure)
        (self.project / ".agent-fabric/fabric-binding.json").write_text("{", encoding="utf-8")
        self.assertEqual(context(self.home), failure)

    def test_guard_failure_is_durable_idempotent_and_distinct_from_harness_signals(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        evidence = self.project / "docs/specs/active/example-task/evidence"
        for name in ("test-1.md", "test-2.md", "test-3.md"):
            (evidence / name).write_text("# Guard evidence\n", encoding="utf-8")

        first = record_guard_failure(
            self.project,
            "example-task",
            "guard-failure-1",
            "command-incident",
            "command",
            "docs/specs/active/example-task/evidence/test-1.md",
            self.home,
        )
        duplicate = record_guard_failure(
            self.project,
            "example-task",
            "guard-failure-1",
            "command-incident",
            "command",
            "docs/specs/active/example-task/evidence/test-1.md",
            self.home,
        )
        second = record_guard_failure(
            self.project,
            "example-task",
            "guard-failure-2",
            "command-incident",
            "command",
            "docs/specs/active/example-task/evidence/test-2.md",
            self.home,
        )
        third = record_guard_failure(
            self.project,
            "example-task",
            "guard-failure-3",
            "command-incident",
            "command",
            "docs/specs/active/example-task/evidence/test-3.md",
            self.home,
        )

        self.assertTrue(first["created"])
        self.assertEqual(first["failure"]["outcome"], "retry")
        self.assertFalse(duplicate["created"])
        self.assertEqual(duplicate["failure"]["attempt"], 1)
        self.assertEqual(second["failure"]["attempt"], 2)
        self.assertEqual(second["failure"]["outcome"], "retry")
        self.assertEqual(third["failure"]["attempt"], 3)
        self.assertEqual(third["failure"]["outcome"], "escalate")

        separate_incident = record_guard_failure(
            self.project, "example-task", "guard-failure-new-incident", "new-incident", "command",
            "docs/specs/active/example-task/evidence/test-3.md", self.home,
        )
        self.assertEqual(separate_incident["failure"]["attempt"], 1)
        self.assertEqual(separate_incident["failure"]["outcome"], "retry")

        restored = restore_task(self.project, "example-task")
        self.assertEqual(len(restored["memory"]["guard_failures"]), 4)
        self.assertEqual(len(restored["memory"]["guard_outcomes"]), 4)

    def test_harness_signal_does_not_create_a_guard_failure(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        record_harness_signal(self.project, "user-correction", "example-task")

        restored = restore_task(self.project, "example-task")
        self.assertEqual(restored["memory"]["guard_failures"], [])
        signals = self.project / ".agent-fabric/harness/signals.jsonl"
        self.assertTrue(signals.is_file())

    def test_block_policy_stops_at_the_first_failure(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        evidence = self.project / "docs/specs/active/example-task/evidence/scope.md"
        evidence.write_text("# Guard evidence\n", encoding="utf-8")
        result = record_guard_failure(
            self.project,
            "example-task",
            "guard-failure-block",
            "checkpoint-incident",
            "checkpoint",
            "docs/specs/active/example-task/evidence/scope.md",
            self.home,
        )
        self.assertEqual(result["failure"]["status"], "blocked")
        self.assertEqual(result["failure"]["outcome"], "block")
        self.assertEqual(result["next_action"], "guard-blocked")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["continuation"],
            {"kind": "blocked", "reason": "guard-blocked", "recommended_action": "resolve-guard-blocker"},
        )

    def test_guards_command_records_trace_after_durable_failure(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        artifact = self.project / "docs/specs/active/example-task/evidence/guard.md"
        artifact.write_text("# Guard evidence\n", encoding="utf-8")
        output = io.StringIO()
        original_argv = sys.argv
        try:
            sys.argv = [
                "ai-agent-fabric", "guards", "failure", str(self.project),
                "--session", "example-task",
                "--idempotency-key", "guard-cli-failure-1",
                "--incident-id", "guard-cli-incident",
                "--guard", "checkpoint",
                "--artifact", "docs/specs/active/example-task/evidence/guard.md",
                "--home", str(self.home),
                "--json",
            ]
            with redirect_stdout(output):
                main()
        finally:
            sys.argv = original_argv

        result = json.loads(output.getvalue())
        self.assertEqual(result["failure"]["outcome"], "block")
        trace = self.project / ".agent-fabric/harness/trace.jsonl"
        self.assertTrue(trace.is_file())
        self.assertEqual(json.loads(trace.read_text(encoding="utf-8").strip())["kind"], "guard-failure")

    def test_guard_rejects_missing_evidence_artifact(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        with self.assertRaisesRegex(ValueError, "evidence artifact"):
            record_guard_failure(
                self.project,
                "example-task",
                "missing-evidence",
                "missing-incident",
                "command",
                "docs/specs/active/example-task/evidence/missing.md",
                self.home,
            )

    def test_restore_recovers_a_pending_guard_trace_once(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        artifact = self.project / "docs/specs/active/example-task/evidence/trace.md"
        artifact.write_text("# Guard evidence\n", encoding="utf-8")
        record_guard_failure(
            self.project,
            "example-task",
            "pending-trace-1",
            "trace-incident",
            "checkpoint",
            "docs/specs/active/example-task/evidence/trace.md",
            self.home,
        )
        trace = self.project / ".agent-fabric/harness/trace.jsonl"
        self.assertFalse(trace.exists())

        restore_task(self.project, "example-task")
        self.assertFalse(trace.exists(), "Root restore must not run Socrates recovery work")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        flush_guard_traces(self.project)

        events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([event["idempotency_key"] for event in events], ["pending-trace-1"])

    def test_failed_checkpoint_records_the_declared_checkpoint_guard(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        artifact = self.project / "docs/specs/active/example-task/evidence/checkpoint.md"
        artifact.write_text("# Failed checkpoint evidence\n", encoding="utf-8")
        output = io.StringIO()
        original_argv = sys.argv
        try:
            sys.argv = [
                "ai-agent-fabric", "harness", "checkpoint", str(self.project),
                "--gate", "intake",
                "--evidence", "[]",
                "--session", "example-task",
                "--failure-id", "checkpoint-failure-1",
                "--failure-artifact", "docs/specs/active/example-task/evidence/checkpoint.md",
                "--home", str(self.home),
                "--json",
            ]
            with redirect_stdout(output):
                main()
        finally:
            sys.argv = original_argv

        result = json.loads(output.getvalue())
        self.assertEqual(result["checkpoint"]["status"], "failed")
        self.assertEqual(result["failure"]["guard"], "checkpoint")
        self.assertEqual(result["failure"]["outcome"], "block")

    def test_runtime_checkpoint_api_records_only_gate_validation_failures(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        artifact = self.project / "docs/specs/active/example-task/evidence/checkpoint-api.md"
        artifact.write_text("# Failed checkpoint evidence\n", encoding="utf-8")

        result = record_checkpoint(
            self.project, "intake", [], self.home,
            session_id="example-task", failure_id="checkpoint-api-failure", failure_artifact="docs/specs/active/example-task/evidence/checkpoint-api.md",
        )

        self.assertEqual(result["checkpoint"]["status"], "failed")
        self.assertEqual(result["failure"]["guard"], "checkpoint")

    def test_socrates_transition_restores_completed_checklist_without_restart(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        evidence = self.project / "docs/specs/active/example-task/evidence/intake.md"
        evidence.write_text("# Intake complete\n", encoding="utf-8")
        transition_step(self.project, "example-task", "intake", "in-progress")
        transition_step(
            self.project, "example-task", "intake", "done",
            "docs/specs/active/example-task/evidence/intake.md", "intake-evidence-complete",
        )

        restored = restore_task(self.project, "example-task")

        self.assertEqual(restored["memory"]["lifecycle"]["next_action"], "evidence")
        self.assertEqual(
            restored["memory"]["steps"][0],
            {"step_id": "intake", "status": "done", "closure_artifact": "docs/specs/active/example-task/evidence/intake.md", "closure_reason": "intake-evidence-complete"},
        )
        with self.assertRaisesRegex(ValueError, "immutable"):
            transition_step(self.project, "example-task", "intake", "in-progress")

    def test_diagnose_reports_observed_state_without_advancing_it(self) -> None:
        from ai_agent_fabric.socrates import diagnose
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        before = restore_task(self.project, "example-task")["memory"]["steps"]
        report = diagnose(self.project, "example-task")
        after = restore_task(self.project, "example-task")["memory"]["steps"]
        self.assertEqual(report["reason"], "workflow-running")
        self.assertEqual(report["recommended_action"], "continue-current-step")
        self.assertEqual(report["observed"]["next_action"], "intake")
        self.assertEqual(before, after)

    def test_internal_closure_atomically_resumes_the_next_step(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        evidence = self.project / "docs/specs/active/example-task/evidence/intake.md"
        evidence.write_text("# Intake complete\n", encoding="utf-8")

        result = transition_step(
            self.project, "example-task", "intake", "done",
            "docs/specs/active/example-task/evidence/intake.md", "intake-evidence-complete",
        )

        self.assertEqual(result["next_action"], "evidence")
        self.assertEqual(result["status"], "active")
        self.assertEqual(result["continuation"], {"kind": "resume", "step_id": "evidence"})
        restored = restore_task(self.project, "example-task")
        self.assertEqual(restored["memory"]["steps"][1]["status"], "in-progress")

    def test_kepler_closure_waits_for_owner_with_actionable_reason(self) -> None:
        start_task(self.project, "Example task", "planned", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        evidence_root = self.project / "docs/specs/active/example-task/evidence"
        for step in ("intake", "discovery", "plan", "kepler"):
            artifact = evidence_root / f"{step}.md"
            artifact.write_text(f"# {step}\n", encoding="utf-8")
            result = transition_step(
                self.project, "example-task", step, "done",
                f"docs/specs/active/example-task/evidence/{step}.md", f"{step}-complete",
            )

        self.assertEqual(result["next_action"], "owner-approval")
        self.assertEqual(result["status"], "awaiting-owner-approval")
        self.assertEqual(
            result["continuation"],
            {
                "kind": "await-owner-approval",
                "reason": "owner-approval-required",
                "recommended_action": "approve-reviewed-package",
            },
        )
        restored = restore_task(self.project, "example-task")
        self.assertEqual(restored["memory"]["steps"][4]["status"], "in-progress")
        self.assertEqual(restored["memory"]["lifecycle"]["continuation"], result["continuation"])

    def _record_example_close_out_facts(self, evidence_root: Path) -> None:
        (evidence_root.parent / "close-out.json").write_text(json.dumps({
            "schema_version": 1,
            "changes": [{"summary": "Updated [example]", "evidence": ["evidence/implementation.md"]}],
            "checks": [{"name": "Suite", "outcome": "skipped", "reason": "Not requested", "evidence": []}],
        }), encoding="utf-8")

    def test_final_closure_is_actionable_completion(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        evidence_root = self.project / "docs/specs/active/example-task/evidence"
        for step in ("intake", "evidence", "implementation", "review", "validation", "close-out"):
            artifact = evidence_root / f"{step}.md"
            artifact.write_text(f"# {step}\n", encoding="utf-8")
            result = transition_step(
                self.project, "example-task", step, "done",
                f"docs/specs/active/example-task/evidence/{step}.md", f"{step}-complete",
            )

        self.assertEqual(result["next_action"], "rollout")
        self.assertEqual(result["continuation"], {"kind": "resume", "step_id": "rollout"})
        artifact = evidence_root / "rollout.md"
        artifact.write_text("# rollout\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "close-out.json"):
            transition_step(
                self.project, "example-task", "rollout", "done",
                "docs/specs/active/example-task/evidence/rollout.md", "rollout-complete",
            )
        self.assertEqual(project_journal(self.project), [])
        self._record_example_close_out_facts(evidence_root)
        result = transition_step(
            self.project, "example-task", "rollout", "done",
            "docs/specs/active/example-task/evidence/rollout.md", "rollout-complete",
        )

        self.assertEqual(result["next_action"], "archive")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            result["continuation"],
            {"kind": "completed", "reason": "workflow-complete", "recommended_action": "archive-task"},
        )
        self.assertFalse((self.project / ".agent-fabric/release-notes").exists())
        journal = project_journal(self.project)
        self.assertEqual(journal[0]["checks"][0]["outcome"], "skipped")
        self.assertEqual(journal[0]["participants"], [])
        first = release_notes(self.project, "V1.2.3", ["example-task"])
        self.assertFalse(first["replayed"])
        self.assertIn(r"Updated \[example\]", Path(first["path"]).read_text(encoding="utf-8"))
        self.assertTrue(release_notes(self.project, "v1.2.3", ["example-task"])["replayed"])
        with self.assertRaisesRegex(ValueError, "Unknown task"):
            release_notes(self.project, "v1.2.4", ["example-task", "unknown"])
        self.assertFalse((self.project / ".agent-fabric/release-notes/whats-new-v1.2.4.md").exists())

    def test_journal_only_credits_changed_declared_outputs_with_current_proof(self) -> None:
        task_id = "example-task"
        start_task(self.project, "Example task", "small-bug", task_id)
        claim_socrates_chat(self.project, task_id, "socrates-example-task")
        package = "docs/specs/active/example-task"
        evidence_root = self.project / package / "evidence"
        scope = f"{package}/evidence/scope.md"
        (self.project / scope).write_text("Example scope", encoding="utf-8")
        valid = f"{package}/evidence/verified.md"
        stale = f"{package}/evidence/stale.md"
        unchanged = f"{package}/evidence/unchanged.md"
        unrelated = f"{package}/evidence/unrelated.md"
        shared = f"{package}/evidence/shared.md"
        alias = f"{package}/evidence/alias.md"
        for path in (valid, stale, unchanged, unrelated, shared):
            (self.project / path).write_text("Initial", encoding="utf-8")
        os.link(self.project / shared, self.project / alias)
        cases = (
            ("dev", valid, valid, True, True),
            ("review", stale, stale, True, True),
            ("explore", scope, scope, False, True),
            ("opponent", unchanged, unrelated, False, True),
            ("plan", unchanged, unchanged, False, True),
            ("validation", unchanged, unchanged, False, False),
        )
        for role, output, citation, modify, bound_digest in cases:
            request = f"example-{role}"
            self.assertTrue(submit_request(self.project, {
                "idempotency_key": request, "session_id": task_id, "agent": role,
                "task_id": task_id, "scope_artifact": scope,
                "input_artifacts": [], "required_outputs": [output],
            }))
            self.assertTrue(mark_request_dispatched(self.project, request))
            if modify:
                (self.project / output).write_text("Specialist contribution", encoding="utf-8")
            self.assertFalse(mark_request_dispatched(self.project, request))
            artifact = {"path": citation}
            if bound_digest:
                artifact["sha256"] = hashlib.sha256((self.project / citation).read_bytes()).hexdigest()
            result_key = f"{request}-result"
            result = {
                "idempotency_key": result_key, "request_id": request, "session_id": task_id,
                "agent": role, "summary": "Completed result", "artifacts": [artifact],
                "findings": [], "decisions": [],
            }
            self.assertTrue(submit_result(self.project, result))
            self.assertTrue(acknowledge_result(self.project, result_key))
            self.assertFalse(acknowledge_result(self.project, result_key))
        (self.project / stale).write_text("Later overwrite", encoding="utf-8")
        for role, output in (("review", shared), ("opponent", shared), ("validation", alias)):
            request = f"shared-{role}"
            submit_request(self.project, {
                "idempotency_key": request, "session_id": task_id, "agent": role,
                "task_id": task_id, "scope_artifact": scope,
                "input_artifacts": [], "required_outputs": [output],
            })
            mark_request_dispatched(self.project, request)
        (self.project / shared).write_text("One shared write", encoding="utf-8")
        for role, output in (("review", shared), ("opponent", shared), ("validation", alias)):
            request = f"shared-{role}"
            result_key = f"{request}-result"
            submit_result(self.project, {
                "idempotency_key": result_key, "request_id": request, "session_id": task_id,
                "agent": role, "summary": "Claimed contribution",
                "artifacts": [{"path": output, "sha256": hashlib.sha256((self.project / output).read_bytes()).hexdigest()}],
                "findings": [], "decisions": [],
            })
            acknowledge_result(self.project, result_key)
        self._record_example_close_out_facts(evidence_root)
        for step in workflow_steps("small-bug"):
            artifact = f"{package}/evidence/{step}.md"
            (self.project / artifact).write_text(step, encoding="utf-8")
            transition_step(self.project, task_id, step, "done", artifact, f"{step}-complete")

        participants = project_journal(self.project)[0]["participants"]
        self.assertEqual([item["name"] for item in participants], ["Heracles"])
        self.assertEqual(participants[0]["result_id"], "example-dev-result")
        self.assertEqual(participants[0]["evidence"][0]["path"], "evidence/verified.md")

    def test_close_out_facts_cannot_cite_a_hard_link_to_themselves(self) -> None:
        task_id = "example-task"
        start_task(self.project, "Example task", "small-bug", task_id)
        claim_socrates_chat(self.project, task_id, "socrates-example-task")
        package = "docs/specs/active/example-task"
        evidence_root = self.project / package / "evidence"
        self._record_example_close_out_facts(evidence_root)
        os.link(self.project / package / "close-out.json", evidence_root / "implementation.md")
        for step in workflow_steps("small-bug")[:-1]:
            artifact = f"{package}/evidence/{step}.md"
            if step != "implementation":
                (self.project / artifact).write_text(step, encoding="utf-8")
            transition_step(self.project, task_id, step, "done", artifact, f"{step}-complete")
        artifact = f"{package}/evidence/rollout.md"
        (self.project / artifact).write_text("rollout", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "another existing package file"):
            transition_step(self.project, task_id, "rollout", "done", artifact, "rollout-complete")
        self.assertEqual(project_journal(self.project), [])

    def test_selected_release_concurrency_cleanup_and_legacy_diagnostic(self) -> None:
        for task_id in ("first-task", "second-task", "legacy-task"):
            start_task(self.project, "Example task", "small-bug", task_id)
            claim_socrates_chat(self.project, task_id, f"socrates-{task_id}")
            package = f"docs/specs/active/{task_id}"
            self._record_example_close_out_facts(self.project / package / "evidence")
            for step in workflow_steps("small-bug"):
                artifact = f"{package}/evidence/{step}.md"
                (self.project / artifact).write_text(step, encoding="utf-8")
                transition_step(self.project, task_id, step, "done", artifact, f"{step}-complete")
            archive_completed_task(self.project, task_id, "Completed example")
        # Represent the migrated state of a completed task predating snapshots.
        with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as connection:
            with connection:
                connection.execute("DELETE FROM project_journal WHERE session_id='legacy-task'")
        with self.assertRaisesRegex(ValueError, "no release-journal evidence"):
            release_notes(self.project, "v1", ["first-task", "legacy-task"])
        directory = self.project / ".agent-fabric/release-notes"
        self.assertFalse(directory.exists())

        with mock.patch("ai_agent_fabric.release_journal.os.link", side_effect=OSError("link denied")):
            with self.assertRaisesRegex(OSError, "link denied"):
                release_notes(self.project, "v1", ["first-task"])
        self.assertEqual(list(directory.iterdir()), [])

        link = os.link
        barrier = Barrier(2)

        def competing_link(source: Path, destination: Path) -> None:
            barrier.wait(timeout=10)
            link(source, destination)

        def publish(task: str) -> dict | None:
            try:
                return release_notes(self.project, "v1", [task])
            except ValueError as error:
                self.assertIn("different content", str(error))
                return None

        with mock.patch("ai_agent_fabric.release_journal.os.link", side_effect=competing_link):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(publish, ("first-task", "second-task")))
        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        winner = winners[0]["task_ids"][0]
        loser = "second-task" if winner == "first-task" else "first-task"
        notes = directory / "whats-new-v1.md"
        self.assertEqual(list(directory.iterdir()), [notes])
        content = notes.read_text(encoding="utf-8")
        self.assertIn(winner, content)
        self.assertNotIn(loser, content)
        self.assertNotIn("legacy-task", content)
        self.assertTrue(release_notes(self.project, "v1", [winner])["replayed"])

    def test_journal_capture_and_guard_resolution_commit_together(self) -> None:
        task_id = "example-task"
        start_task(self.project, "Example task", "small-bug", task_id)
        claim_socrates_chat(self.project, task_id, "socrates-example-task")
        package = "docs/specs/active/example-task"
        guard_artifact = f"{package}/evidence/guard.md"
        (self.project / guard_artifact).write_text("Guard evidence", encoding="utf-8")
        guard = record_guard_failure(
            self.project, task_id, "blocked-check", "incident", "checkpoint", guard_artifact, self.home,
        )
        self.assertEqual(guard["status"], "blocked")
        self._assert_observe_continuation(task_id, "blocked")
        for step in workflow_steps("small-bug"):
            artifact = f"{package}/evidence/{step}.md"
            (self.project / artifact).write_text(step, encoding="utf-8")
            transition_step(self.project, task_id, step, "done", artifact, f"{step}-complete")
        with self.assertRaisesRegex(ValueError, "close-out.json"):
            resolve_guard(self.project, task_id, "blocked-check", guard_artifact, "Owner approved recovery")
        self.assertEqual(restore_task(self.project, task_id)["memory"]["guard_resolutions"], [])
        self.assertEqual(project_journal(self.project), [])
        self._record_example_close_out_facts(self.project / package / "evidence")
        resolved = resolve_guard(self.project, task_id, "blocked-check", guard_artifact, "Owner approved recovery")
        self.assertEqual(resolved["status"], "completed")
        self.assertEqual(project_journal(self.project)[0]["task_id"], task_id)

    def test_owner_direction_resolves_an_escalated_guard_without_rewriting_history(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        evidence_root = self.project / "docs/specs/active/example-task/evidence"
        failure_keys = []
        for attempt in range(1, 4):
            artifact = evidence_root / f"command-{attempt}.md"
            artifact.write_text(f"# command attempt {attempt}\n", encoding="utf-8")
            failure_key = f"command-failure-{attempt}"
            failure_keys.append(failure_key)
            result = record_guard_failure(
                self.project, "example-task", failure_key, "command-incident", "command",
                f"docs/specs/active/example-task/evidence/command-{attempt}.md", self.home,
            )
        self.assertEqual(result["status"], "escalated")
        self._assert_observe_continuation("example-task", "escalated")
        resolution = evidence_root / "command-resolved.md"
        resolution.write_text("# Cause resolved\n", encoding="utf-8")

        resumed = resolve_guard(
            self.project, "example-task", failure_keys[-1],
            "docs/specs/active/example-task/evidence/command-resolved.md",
            "continue-after-repaired-command",
        )

        self.assertTrue(resumed["created"])
        self.assertEqual(resumed["status"], "active")
        self.assertEqual(resumed["next_action"], "intake")
        restored = restore_task(self.project, "example-task")
        self.assertEqual(restored["memory"]["guard_failures"][-1]["status"], "escalated")
        self.assertEqual(restored["memory"]["guard_resolutions"][0]["failure_key"], failure_keys[-1])
        self.assertEqual(restored["memory"]["lifecycle"]["continuation"], {"kind": "resume", "step_id": "intake"})

    def test_archive_completed_task_unblocks_new_task_routing(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        evidence_root = self.project / "docs/specs/active/example-task/evidence"
        self._record_example_close_out_facts(evidence_root)
        for step in ("intake", "evidence", "implementation", "review", "validation", "close-out", "rollout"):
            artifact = evidence_root / f"{step}.md"
            artifact.write_text(f"# {step}\n", encoding="utf-8")
            transition_step(
                self.project, "example-task", step, "done",
                f"docs/specs/active/example-task/evidence/{step}.md", f"{step}-complete",
            )

        self._assert_observe_continuation("example-task", "completed")
        with self.assertRaisesRegex(PermissionError, "current Socrates chat"):
            archive_completed_task(self.project, "example-task", "delivery-complete", thread_id="old-chat")
        self.assertTrue(evidence_root.is_dir())
        self.assertFalse((self.project / "docs/specs/archived/example-task").exists())
        archived = archive_completed_task(
            self.project, "example-task", "delivery-complete", thread_id="socrates-example-task",
        )
        self._assert_observe_continuation("example-task", "archived")

        # A duplicate package is ambiguous even if the memory record is complete.
        active = self.project / "docs/specs/active/example-task"
        active.mkdir(parents=True)
        self.assertEqual(observe_tasks(self.project, ["example-task"])["tasks"][0]["status"], "error")
        active.rmdir()

        self.assertEqual(archived["status"], "archived")
        self.assertFalse((self.project / "docs/specs/active/example-task").exists())
        self.assertTrue((self.project / "docs/specs/archived/example-task").is_dir())
        self.assertEqual(project_journal(self.project)[0]["task_id"], "example-task")
        self.assertEqual(work_router(self.project)["route"], "start")
        restored = initialize(self.project)
        self.assertEqual(restored, self.project / ".agent-fabric/memory.db")

    def test_archive_rejects_an_incomplete_task_without_moving_its_package(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        with self.assertRaisesRegex(PermissionError, "claimed separate Socrates chat"):
            archive_completed_task(self.project, "example-task", "not-complete")
        self.assertTrue((self.project / "docs/specs/active/example-task").is_dir())
        self.assertFalse((self.project / "docs/specs/archived/example-task").exists())

    def test_schema_migration_resumes_a_legacy_pending_internal_step(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        connection = sqlite3.connect(self.project / ".agent-fabric/memory.db")
        try:
            connection.execute("ALTER TABLE task_lifecycles RENAME TO task_lifecycles_current")
            connection.execute(
                "CREATE TABLE task_lifecycles (session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE, "
                "task_package TEXT NOT NULL, next_action TEXT NOT NULL, "
                "status TEXT NOT NULL CHECK(status IN ('active', 'blocked', 'escalated')), "
                "started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, resumed_at TEXT)"
            )
            connection.execute(
                "INSERT INTO task_lifecycles(session_id, task_package, next_action, status, started_at, resumed_at) "
                "SELECT session_id, task_package, 'evidence', 'active', started_at, resumed_at FROM task_lifecycles_current"
            )
            connection.execute("DROP TABLE task_lifecycles_current")
            connection.execute("UPDATE task_steps SET status='done' WHERE session_id='example-task' AND step_id='intake'")
            connection.execute("UPDATE task_steps SET status='pending' WHERE session_id='example-task' AND step_id='evidence'")
            connection.execute("PRAGMA user_version=10")
            connection.commit()
        finally:
            connection.close()

        initialize(self.project)

        restored = restore_task(self.project, "example-task")
        self.assertEqual(restored["memory"]["lifecycle"]["next_action"], "evidence")
        self.assertEqual(restored["memory"]["lifecycle"]["status"], "active")
        self.assertEqual(restored["memory"]["steps"][1]["status"], "in-progress")

    def test_schema_migration_adds_rollout_to_active_legacy_task(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        connection = sqlite3.connect(self.project / ".agent-fabric/memory.db")
        try:
            connection.execute("DELETE FROM task_steps WHERE session_id='example-task' AND step_id='rollout'")
            connection.execute("PRAGMA user_version=11")
            connection.commit()
        finally:
            connection.close()

        initialize(self.project)

        restored = restore_task(self.project, "example-task")
        self.assertEqual(restored["memory"]["steps"][-1]["step_id"], "rollout")
        self.assertEqual(restored["memory"]["steps"][-1]["status"], "pending")
        connection = sqlite3.connect(self.project / ".agent-fabric/memory.db")
        try:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], MEMORY_SCHEMA_VERSION)
            self.assertIsNotNone(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='guard_resolutions'").fetchone())
        finally:
            connection.close()

    def test_socrates_rejects_closing_a_step_without_evidence_and_reason(self) -> None:
        start_task(self.project, "Example task", "small-bug", "example-task")
        claim_socrates_chat(self.project, "example-task", "socrates-example-task")
        with self.assertRaisesRegex(ValueError, "evidence artifact and reason"):
            transition_step(self.project, "example-task", "intake", "done")

    def test_restore_rejects_missing_memory_instead_of_recreating_steps(self) -> None:
        package = self.project / "docs/specs/active/example-task"
        package.mkdir(parents=True)
        (package / "task.json").write_text(
            json.dumps({"id": "example-task", "title": "Example task", "work_class": "small-bug"}), encoding="utf-8"
        )
        memory_db = self.project / ".agent-fabric/memory.db"
        memory_db.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "memory is missing"):
            restore_task(self.project, "example-task")
