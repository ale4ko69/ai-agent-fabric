"""Project update scenarios; no real installation or global state is touched."""

from contextlib import closing
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from ai_agent_fabric import codex_project, copilot_project, distribution, memory, project_install, project_update


SOURCE = Path(__file__).resolve().parents[1]


class ProjectOnlyUpdateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name).resolve() / "project"
        self.project.mkdir()
        # Simulate the 0.1.31 launcher and receipt while using the real 0.1.31
        # database fixture. This is not a complete historical release fixture.
        launcher = project_install._launcher
        with (mock.patch.object(distribution, "_source_version", return_value="0.1.31"),
              mock.patch.object(project_install, "MEMORY_SCHEMA_VERSION", 13),
              mock.patch.object(project_install, "_launcher",
                                side_effect=lambda project, release, digest: launcher(project, release, digest, transaction_guard=False))):
            preview = project_install.project_install_preview(self.project, SOURCE, "codex")
            project_install.install_project(self.project, SOURCE, "codex", expected_preview_sha256=preview["preview_sha256"])
        self.database = self.project / ".agent-fabric/memory.db"
        shutil.copyfile(SOURCE / "tests/fixtures/fabric-0.1.31-memory.sqlite", self.database)
        self.sentinel = self.project / "owner-data.txt"
        self.sentinel.write_bytes(b"owner data")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _preview(self):
        return project_update.project_update_preview(self.project, SOURCE)

    def _apply(self, preview):
        with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
            return project_update.update_project_only(self.project, SOURCE,
                expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)

    def test_preview_is_read_only_and_stale_preview_fails(self) -> None:
        before = self.database.read_bytes()
        preview = self._preview()
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse((self.project / project_update.UPDATE_JOURNAL).exists())
        self.assertEqual(preview["from_release"], "0.1.31")
        self.assertEqual(preview["to_release"], distribution._source_version(SOURCE))
        self.assertEqual(preview["memory"]["schema_version"], 13)
        with self.assertRaisesRegex(ValueError, "preview changed"):
            project_update.update_project_only(self.project, SOURCE, expected_preview_sha256="0" * 64, offline_confirmed=True)

    def test_locked_update_record_remains_readable(self) -> None:
        with project_update._exclusive_update_lock(self.project):
            project_update._observe_lock(self.project)
            self.assertEqual((self.project / project_update.UPDATE_LOCK).read_bytes(), project_update._lock_bytes(self.project))

    def test_memory_preview_and_exclusion_probe_close_connections(self) -> None:
        connection = mock.Mock()
        connection.execute.side_effect = [mock.Mock(fetchone=mock.Mock(return_value=(13,))),
                                          mock.Mock(fetchone=mock.Mock(return_value=("delete",)))]
        with mock.patch.object(project_update.sqlite3, "connect", return_value=connection):
            project_update._memory_state(self.project)
        connection.close.assert_called_once_with()
        probe = mock.Mock()
        probe.execute.side_effect = sqlite3.OperationalError("database is locked")
        with mock.patch.object(project_update.sqlite3, "connect", return_value=probe):
            project_update._assert_exclusion_retained(self.project)
        probe.close.assert_called_once_with()

    def test_update_preserves_project_data_and_migrates_fixture(self) -> None:
        result = self._apply(self._preview())
        self.assertEqual(result["status"], "updated")
        self.assertEqual(self.sentinel.read_bytes(), b"owner data")
        self.assertEqual(project_install.load_project_installation(self.project)["fabric_release"], distribution._source_version(SOURCE))
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], memory.MEMORY_SCHEMA_VERSION)
            self.assertEqual(connection.execute("SELECT thread_id FROM socrates_chats WHERE session_id='legacy-task'").fetchone()[0], "legacy-socrates")
            self.assertIsNone(connection.execute("SELECT client FROM socrates_chats WHERE session_id='legacy-task'").fetchone()[0])
        self.assertFalse((self.project / project_update.UPDATE_JOURNAL).exists())

    def test_update_preserves_binding_and_refreshes_managed_copilot_agents(self) -> None:
        preview = copilot_project.copilot_project_preview(self.project)
        copilot_project.install_copilot_project(self.project, expected_preview_sha256=preview["preview_sha256"])
        agent = self.project / ".github/agents/socrates.agent.md"
        original = agent.read_bytes()
        agent.write_bytes(original + b"\nUser edit\n")
        with self.assertRaisesRegex(ValueError, r"Managed Copilot.*socrates\.agent\.md.*back up.*replaces"):
            self._preview()
        self.assertTrue(agent.read_bytes().endswith(b"User edit\n"))
        agent.write_bytes(original)
        render = copilot_project.render_project_agents

        def new_agents(*args):
            return {name: content + b"\nNew release.\n" for name, content in render(*args).items()}

        with mock.patch.object(copilot_project, "render_project_agents", side_effect=new_agents):
            self._apply(self._preview())
        self.assertEqual(agent.read_bytes(), original + b"\nNew release.\n")
        active = copilot_project.copilot_project_preview(self.project)
        self.assertEqual(active["clients"], ["codex", "copilot"])
        self.assertEqual(active["fabric_release"], distribution._source_version(SOURCE))
        self.assertEqual(active["status"], "installed")

    def test_interruption_before_switch_can_repair_or_roll_back(self) -> None:
        preview = self._preview()
        with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
              mock.patch.object(project_update, "_switch_record", side_effect=OSError("interrupted"))):
            with self.assertRaisesRegex(OSError, "interrupted"):
                project_update.update_project_only(self.project, SOURCE, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
        pending = project_update.project_recovery_preview(self.project, SOURCE)
        with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
            result = project_update.rollback_project_only(self.project, SOURCE,
                expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
        self.assertEqual(result["status"], "rolled-back")
        self.assertEqual(project_install.load_project_installation(self.project)["fabric_release"], "0.1.31")
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 13)

    def test_offline_confirmation_is_required(self) -> None:
        preview = self._preview()
        with self.assertRaisesRegex(ValueError, "offline"):
            project_update.update_project_only(self.project, SOURCE,
                expected_preview_sha256=preview["preview_sha256"], offline_confirmed=False)
        self.assertFalse((self.project / project_update.UPDATE_JOURNAL).exists())

    def test_repair_after_memory_commit_and_rollback_refusal(self) -> None:
        preview = self._preview()
        with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
              mock.patch.object(project_update, "_write_marker", side_effect=OSError("interrupted after commit"))):
            with self.assertRaisesRegex(OSError, "after commit"):
                project_update.update_project_only(self.project, SOURCE, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
        pending = project_update.project_recovery_preview(self.project, SOURCE)
        with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
            with self.assertRaisesRegex(ValueError, "pre-update state"):
                project_update.rollback_project_only(self.project, SOURCE, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
            pending = project_update.project_recovery_preview(self.project, SOURCE)
            result = project_update.repair_project_only(self.project, SOURCE, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
        self.assertEqual(result["status"], "repaired")
        self.assertEqual(self.sentinel.read_bytes(), b"owner data")

    def test_repair_resumes_owned_staged_prefix(self) -> None:
        preview = self._preview()
        with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
              mock.patch.object(project_update, "_switch_record", side_effect=OSError("interrupted"))):
            with self.assertRaisesRegex(OSError, "interrupted"):
                project_update.update_project_only(self.project, SOURCE, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
        name = next(name for name, digest in preview["files"].items() if (self.project / name).stat().st_size > 8)
        path = self.project / name
        path.write_bytes(path.read_bytes()[:8])
        pending = project_update.project_recovery_preview(self.project, SOURCE)
        with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
            result = project_update.repair_project_only(self.project, SOURCE,
                expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
        self.assertEqual(result["status"], "repaired")

    def test_unexpected_record_change_fails_closed(self) -> None:
        preview = self._preview()
        with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
              mock.patch.object(project_update, "_switch_record", side_effect=OSError("interrupted"))):
            with self.assertRaisesRegex(OSError, "interrupted"):
                project_update.update_project_only(self.project, SOURCE, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
        binding = self.project / ".agent-fabric/fabric-binding.json"
        binding.write_bytes(b"owner edit")
        with self.assertRaisesRegex(ValueError, "changed outside"):
            project_update.project_recovery_preview(self.project, SOURCE)
        self.assertEqual(binding.read_bytes(), b"owner edit")

    def test_update_preserves_owned_codex_adapter(self) -> None:
        adapter = codex_project.codex_project_preview(self.project)
        try:
            codex_project.install_codex_project(self.project, expected_preview_sha256=adapter["preview_sha256"])
        except OSError as error:
            self.skipTest(f"Native directory symlinks are unavailable: {error}")
        self._apply(self._preview())
        status = codex_project.codex_project_status(self.project)
        self.assertEqual(status["file_installation"], "installed")
        self.assertEqual(status["desktop_discovery"], "unverified")

    def test_update_legacy_receipt_preserves_new_persona_collision(self) -> None:
        adapter = codex_project.codex_project_preview(self.project)
        try:
            codex_project.install_codex_project(self.project, expected_preview_sha256=adapter["preview_sha256"])
        except OSError as error:
            self.skipTest(f"Native directory symlinks are unavailable: {error}")
        receipt = self.project / codex_project.RECEIPT
        record = json.loads(receipt.read_bytes())
        record["files"] = [entry for entry in record["files"] if not entry["path"].endswith("daedalus.toml")]
        receipt.write_bytes(project_install._json_bytes(record))
        persona = self.project / ".codex/agents/daedalus.toml"
        persona.write_bytes(b"owner agent")
        preview = self._preview()
        entry = next(item for item in preview["adapter"]["agent_files"] if item["path"].endswith("daedalus.toml"))
        self.assertIsNotNone(entry["backup"])
        self._apply(preview)
        self.assertEqual((self.project / entry["backup"]).read_bytes(), b"owner agent")
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "installed")

    def test_equal_memory_cleanup_crash_cannot_roll_back_removed_release(self) -> None:
        project = Path(self.temp.name).resolve() / "same-schema-project"
        project.mkdir()
        launcher = project_install._launcher
        with (mock.patch.object(distribution, "_source_version", return_value="0.1.31"),
              mock.patch.object(project_install, "_launcher",
                                side_effect=lambda root, release, digest: launcher(root, release, digest, transaction_guard=False))):
            preview = project_install.project_install_preview(project, SOURCE, "codex")
            project_install.install_project(project, SOURCE, "codex", expected_preview_sha256=preview["preview_sha256"])
        plan = project_update.project_update_preview(project, SOURCE)
        self.assertFalse(plan["memory"]["migration_required"])
        def interrupted_cleanup(target, payload, files, old_records, journal):
            old_root = target / project_install.RUNTIME_DIRECTORY / "releases" / "0.1.31"
            victim = next(path for path in old_root.rglob("*") if path.is_file() and path.name != "release-manifest.json")
            victim.unlink()
            raise OSError("cleanup interrupted")
        with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
              mock.patch.object(project_update, "_cleanup_committed", side_effect=interrupted_cleanup)):
            with self.assertRaisesRegex(OSError, "cleanup interrupted"):
                project_update.update_project_only(project, SOURCE, expected_preview_sha256=plan["preview_sha256"], offline_confirmed=True)
        binding = (project / ".agent-fabric/fabric-binding.json").read_bytes()
        pending = project_update.project_recovery_preview(project, SOURCE)
        with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
            with self.assertRaisesRegex(ValueError, "Committed"):
                project_update.rollback_project_only(project, SOURCE, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
            self.assertEqual((project / ".agent-fabric/fabric-binding.json").read_bytes(), binding)
            pending = project_update.project_recovery_preview(project, SOURCE)
            result = project_update.repair_project_only(project, SOURCE, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
        self.assertEqual(result["status"], "repaired")

    def test_marker_cleanup_after_journal_removal_is_recoverable(self) -> None:
        original = project_update._sync_directory
        def crash_after_journal_removal(directory):
            original(directory)
            if ((self.project / project_update.UPDATE_CLEAN).exists() and
                    not (self.project / project_update.UPDATE_JOURNAL).exists()):
                raise OSError("crash after journal removal")
        with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
              mock.patch.object(project_update, "_sync_directory", side_effect=crash_after_journal_removal)):
            plan = self._preview()
            with self.assertRaisesRegex(OSError, "journal removal"):
                project_update.update_project_only(self.project, SOURCE, expected_preview_sha256=plan["preview_sha256"], offline_confirmed=True)
        pending = project_update.project_recovery_preview(self.project, SOURCE)
        self.assertEqual(pending["mode"], "project-runtime-cleanup")
        with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
            result = project_update.repair_project_only(self.project, SOURCE, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
        self.assertEqual(result["status"], "cleanup-complete")

    def test_repair_after_committed_cleanup_boundaries(self) -> None:
        old_root = self.project / project_install.RUNTIME_DIRECTORY / "releases" / "0.1.31"
        evidence_root = self.project / project_update.UPDATE_DIRECTORY
        terminal = {self.project / name for name in (
            project_update.UPDATE_JOURNAL, project_update.UPDATE_COMMITTED, project_update.UPDATE_CLEAN)}
        removed = []
        faults = ["old release manifest", "staging evidence file", "committed marker"]
        original_unlink, original_rmdir = Path.unlink, Path.rmdir

        def is_cleanup(path):
            return path == old_root or path.is_relative_to(old_root) or path == evidence_root or path.is_relative_to(evidence_root) or path in terminal

        def unlink(path, *args, **kwargs):
            original_unlink(path, *args, **kwargs)
            if is_cleanup(path):
                removed.append(path.relative_to(self.project).as_posix())
            if path == old_root / "release-manifest.json":
                fault = "old release manifest"
            elif path.parent == evidence_root:
                fault = "staging evidence file"
            elif path == self.project / project_update.UPDATE_COMMITTED:
                fault = "committed marker"
            else:
                return
            if faults and fault == faults[0]:
                faults.pop(0)
                raise OSError(f"injected after deleting {fault}")

        def rmdir(path, *args, **kwargs):
            original_rmdir(path, *args, **kwargs)
            if is_cleanup(path):
                removed.append(path.relative_to(self.project).as_posix() + "/")

        preview = self._preview()
        original_tree = {p.relative_to(self.project).as_posix() for p in old_root.rglob("*")}
        original_tree.add(old_root.relative_to(self.project).as_posix())
        with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
              mock.patch.object(Path, "unlink", unlink), mock.patch.object(Path, "rmdir", rmdir)):
            with self.assertRaisesRegex(OSError, "injected after deleting old release manifest"):
                project_update.update_project_only(self.project, SOURCE,
                    expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
            for fault in ("staging evidence file", "committed marker"):
                self.assertEqual(self.sentinel.read_bytes(), b"owner data")
                pending = project_update.project_recovery_preview(self.project, SOURCE)
                with self.assertRaisesRegex(OSError, f"injected after deleting {fault}"):
                    project_update.repair_project_only(self.project, SOURCE,
                        expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
            pending = project_update.project_recovery_preview(self.project, SOURCE)
            result = project_update.repair_project_only(self.project, SOURCE,
                expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
        self.assertEqual(result["status"], "cleanup-complete")
        self.assertFalse(any(path.exists() for path in terminal | {old_root, evidence_root}))
        self.assertEqual(len(removed), len(set(removed)))
        self.assertTrue(original_tree.issubset({name.rstrip("/") for name in removed}))
        self.assertEqual(sum(name.startswith(project_update.UPDATE_DIRECTORY + "/") and not name.endswith("/") for name in removed), len(preview["files"]))
        self.assertTrue({p.relative_to(self.project).as_posix() for p in terminal}.issubset(set(removed)))
        self.assertEqual(self.sentinel.read_bytes(), b"owner data")
        self.assertEqual(project_install.load_project_installation(self.project)["fabric_release"], distribution._source_version(SOURCE))
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], memory.MEMORY_SCHEMA_VERSION)
            self.assertEqual(connection.execute("SELECT thread_id FROM socrates_chats WHERE session_id='legacy-task'").fetchone()[0], "legacy-socrates")


class HistoricalProjectOnlyUpdateTest(unittest.TestCase):
    def test_update_from_historical_0131_source_tree(self) -> None:
        """Exercise an actual pre-PR-23 source tree when its Git object is available."""
        if not shutil.which("git"):
            self.skipTest("Git is unavailable")
        archive = subprocess.run(["git", "-C", str(SOURCE), "archive", "bf7c715"], capture_output=True, check=False)
        if archive.returncode:
            self.skipTest("Historical 0.1.31 source object is unavailable in this checkout")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            old_source = root / "old-source"
            project = root / "project"
            old_source.mkdir()
            project.mkdir()
            with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as bundle:
                for member in bundle.getmembers():
                    destination = (old_source / member.name).resolve()
                    if not destination.is_relative_to(old_source) or member.issym() or member.islnk():
                        self.fail("Unsafe historical fixture archive")
                bundle.extractall(old_source)
            runner = [sys.executable, "-I", "-S", "-B", str(old_source / "scripts/run-fabric.py"),
                      "project", "install", str(project), "--source", str(old_source), "--client", "codex"]
            preview = subprocess.run([*runner, "--preview", "--json"], capture_output=True, text=True, check=True)
            digest = json.loads(preview.stdout)["preview_sha256"]
            subprocess.run([*runner, "--apply", "--expected-preview-sha256", digest, "--json"],
                           capture_output=True, text=True, check=True)
            database = project / ".agent-fabric/memory.db"
            shutil.copyfile(SOURCE / "tests/fixtures/fabric-0.1.31-memory.sqlite", database)
            plan = project_update.project_update_preview(project, SOURCE)
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                result = project_update.update_project_only(project, SOURCE,
                    expected_preview_sha256=plan["preview_sha256"], offline_confirmed=True)
            self.assertEqual(result["status"], "updated")
            self.assertEqual(project_install.load_project_installation(project)["fabric_release"], distribution._source_version(SOURCE))
