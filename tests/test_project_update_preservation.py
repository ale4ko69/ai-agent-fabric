"""Adapter receipt recovery and data-preservation checks for project-only update."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from ai_agent_fabric import codex_project, distribution, project_install, project_update
import test_project_update_phases as phases


def memory_snapshot(database):
    with closing(sqlite3.connect(database)) as connection:
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        result = {}
        for name in tables:
            escaped = '"' + name.replace('"', '""') + '"'
            columns = tuple(row[1] for row in connection.execute(f"PRAGMA table_info({escaped})"))
            rows = sorted(connection.execute(f"SELECT * FROM {escaped}").fetchall(), key=repr)
            result[name] = (columns, rows)
        return result


def existing_table_rows(database, columns):
    with closing(sqlite3.connect(database)) as connection:
        result = {}
        for name, names in columns.items():
            table = '"' + name.replace('"', '""') + '"'
            selected = ','.join('"' + column.replace('"', '""') + '"' for column in names)
            result[name] = sorted(connection.execute(f"SELECT {selected} FROM {table}").fetchall(), key=repr)
        return result


def owner_files(project):
    result = {}
    excluded = {project_install.PROJECT_RECEIPT, codex_project.RECEIPT,
                ".agent-fabric/fabric-binding.json", ".agent-fabric/memory.db"}
    for path in project.rglob("*"):
        name = path.relative_to(project).as_posix()
        if (path.is_symlink() or not path.is_file() or name in excluded or
                name.startswith((".git/", project_install.RUNTIME_DIRECTORY + "/"))):
            continue
        result[name] = path.read_bytes()
    return result


class AdapterReceiptPreservationTest(unittest.TestCase):
    def test_repair_immediately_after_sqlite_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve() / "project"
            phases.UpdatePhaseInterruptionTest()._install_legacy(project)
            database = project / ".agent-fabric/memory.db"
            files_before, memory_before = owner_files(project), memory_snapshot(database)
            preview = project_update.project_update_preview(project, phases.SOURCE)
            with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
                  mock.patch.object(project_update, "_assert_exclusion_retained", side_effect=OSError("after commit before exclusion check")) as interrupted):
                with self.assertRaisesRegex(OSError, "after commit before exclusion check"):
                    project_update.update_project_only(project, phases.SOURCE,
                        expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
            interrupted.assert_called_once_with(project)
            self.assertTrue((project / project_update.UPDATE_JOURNAL).is_file())
            self.assertFalse((project / project_update.UPDATE_COMMITTED).exists())
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 15)
            pending = project_update.project_recovery_preview(project, phases.SOURCE)
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                with self.assertRaisesRegex(ValueError, "pre-update state"):
                    project_update.rollback_project_only(project, phases.SOURCE,
                        expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
                pending = project_update.project_recovery_preview(project, phases.SOURCE)
                result = project_update.repair_project_only(project, phases.SOURCE,
                    expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
            self.assertEqual(result["status"], "repaired")
            for name, content in files_before.items():
                self.assertEqual((project / name).read_bytes(), content, name)
            current = existing_table_rows(database, {name: columns for name, (columns, _) in memory_before.items()})
            self.assertEqual(current, {name: rows for name, (_, rows) in memory_before.items()})

    def test_receipt_switch_then_repair_and_rollback_preserve_all_fixture_data(self):
        for mode in ("repair", "rollback"):
            print(f"adapter-receipt recovery={mode}", flush=True)
            with self.subTest(recovery=mode), tempfile.TemporaryDirectory() as directory:
                project = Path(directory).resolve() / "project"
                phases.UpdatePhaseInterruptionTest()._install_legacy(project)
                custom = project / "owner-files"
                custom.mkdir()
                (custom / "data.bin").write_bytes(bytes(range(256)))
                adapter = codex_project.codex_project_preview(project)
                try:
                    codex_project.install_codex_project(project, expected_preview_sha256=adapter["preview_sha256"])
                except OSError as error:
                    self.skipTest(f"Native directory symlinks unavailable: {error}")
                files_before = owner_files(project)
                database = project / ".agent-fabric/memory.db"
                memory_before = memory_snapshot(database)
                preview = project_update.project_update_preview(project, phases.SOURCE)
                original, hit = project_update._switch_record, []
                def interrupt(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[1] == codex_project.RECEIPT:
                        hit.append(args[1])
                        raise OSError("injected after adapter receipt")
                    return result
                with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
                      mock.patch.object(project_update, "_switch_record", side_effect=interrupt)):
                    with self.assertRaisesRegex(OSError, "adapter receipt"):
                        project_update.update_project_only(project, phases.SOURCE,
                            expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                self.assertEqual(hit, [codex_project.RECEIPT])
                pending = project_update.project_recovery_preview(project, phases.SOURCE)
                with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                    action = project_update.repair_project_only if mode == "repair" else project_update.rollback_project_only
                    result = action(project, phases.SOURCE, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
                self.assertEqual(result["status"], "repaired" if mode == "repair" else "rolled-back")
                self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")
                for name, content in files_before.items():
                    self.assertEqual((project / name).read_bytes(), content, name)
                current = existing_table_rows(database, {name: columns for name, (columns, _) in memory_before.items()})
                self.assertEqual(current, {name: rows for name, (_, rows) in memory_before.items()})

    def test_repair_after_clean_marker_before_journal_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve() / "project"
            phases.UpdatePhaseInterruptionTest()._install_legacy(project)
            files_before = owner_files(project)
            database = project / ".agent-fabric/memory.db"
            memory_before = memory_snapshot(database)
            preview = project_update.project_update_preview(project, phases.SOURCE)
            original, hit = project_update._write_marker, []
            def interrupt(*args, **kwargs):
                result = original(*args, **kwargs)
                if args[1] == project_update.UPDATE_CLEAN:
                    hit.append(args[1])
                    raise OSError("injected after clean marker")
                return result
            with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
                  mock.patch.object(project_update, "_write_marker", side_effect=interrupt)):
                with self.assertRaisesRegex(OSError, "after clean marker"):
                    project_update.update_project_only(project, phases.SOURCE,
                        expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
            self.assertEqual(hit, [project_update.UPDATE_CLEAN])
            self.assertTrue((project / project_update.UPDATE_CLEAN).is_file())
            self.assertTrue((project / project_update.UPDATE_JOURNAL).is_file())
            pending = project_update.project_recovery_preview(project, phases.SOURCE)
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                result = project_update.repair_project_only(project, phases.SOURCE,
                    expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
            self.assertEqual(result["status"], "repaired")
            self.assertFalse((project / project_update.UPDATE_JOURNAL).exists())
            self.assertFalse((project / project_update.UPDATE_CLEAN).exists())
            self.assertEqual(project_install.load_project_installation(project)["fabric_release"], distribution._source_version(phases.SOURCE))
            for name, content in files_before.items():
                self.assertEqual((project / name).read_bytes(), content, name)
            current = existing_table_rows(database, {name: columns for name, (columns, _) in memory_before.items()})
            self.assertEqual(current, {name: rows for name, (_, rows) in memory_before.items()})
