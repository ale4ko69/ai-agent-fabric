"""Faults after real update phases, using isolated project-only installations."""

from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_agent_fabric import codex_project, distribution, project_install, project_update

SOURCE = Path(__file__).resolve().parents[1]


class UpdatePhaseInterruptionTest(unittest.TestCase):
    def _install_legacy(self, project):
        project.mkdir()
        subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True)
        launcher = project_install._launcher
        with (mock.patch.object(distribution, "_source_version", return_value="0.1.31"),
              mock.patch.object(project_install, "MEMORY_SCHEMA_VERSION", 13),
              mock.patch.object(project_install, "_launcher", side_effect=lambda root, release, digest:
                  launcher(root, release, digest, transaction_guard=False))):
            preview = project_install.project_install_preview(project, SOURCE, "codex")
            project_install.install_project(project, SOURCE, "codex", expected_preview_sha256=preview["preview_sha256"])
        shutil.copyfile(SOURCE / "tests/fixtures/fabric-0.1.31-memory.sqlite", project / ".agent-fabric/memory.db")
        (project / "owner-data.txt").write_bytes(b"owner data")

    def test_recover_after_each_forward_phase(self):
        cases = [
            ("journal", "_publish_journal", None, False),
            ("git", "_switch_git_exclusions", None, False),
            ("staging", "_stage_release", None, False),
            ("launcher", "_switch_record", project_install.LAUNCHER, False),
            ("binding", "_switch_record", ".agent-fabric/fabric-binding.json", False),
            ("registry", "_switch_record", f"{project_install.RUNTIME_DIRECTORY}/installation.json", False),
            ("receipt", "_switch_record", project_install.PROJECT_RECEIPT, False),
            ("database-commit", "_assert_exclusion_retained", None, True),
            ("committed-marker", "_write_marker", project_update.UPDATE_COMMITTED, True),
        ]
        for label, name, match, committed in cases:
            for mode in (("repair",) if committed else ("repair", "rollback")):
                print(f"phase={label} recovery={mode}", flush=True)
                with self.subTest(phase=label, recovery=mode), tempfile.TemporaryDirectory() as directory:
                    project = Path(directory).resolve() / "project"
                    self._install_legacy(project)
                    preview = project_update.project_update_preview(project, SOURCE)
                    original = getattr(project_update, name)
                    hit = []
                    def interrupt(*args, **kwargs):
                        result = original(*args, **kwargs)
                        if match is None or args[1] == match:
                            hit.append(label)
                            raise OSError("injected after " + label)
                        return result
                    with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
                          mock.patch.object(project_update, name, side_effect=interrupt)):
                        with self.assertRaisesRegex(OSError, "injected after"):
                            project_update.update_project_only(project, SOURCE,
                                expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                    self.assertEqual(hit, [label])
                    pending = project_update.project_recovery_preview(project, SOURCE)
                    with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                        if mode == "rollback":
                            result = project_update.rollback_project_only(project, SOURCE,
                                expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
                            self.assertEqual(result["status"], "rolled-back")
                        else:
                            result = project_update.repair_project_only(project, SOURCE,
                                expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
                            self.assertEqual(result["status"], "repaired")
                    self.assertEqual((project / "owner-data.txt").read_bytes(), b"owner data")
                    expected_release, expected_schema = (("0.1.31", 13) if mode == "rollback" else ("0.1.36", 16))
                    self.assertEqual(project_install.load_project_installation(project)["fabric_release"], expected_release)
                    with closing(sqlite3.connect(project / ".agent-fabric/memory.db")) as connection:
                        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], expected_schema)
                        self.assertEqual(connection.execute("SELECT thread_id FROM socrates_chats WHERE session_id='legacy-task'").fetchone()[0], "legacy-socrates")

    def test_recover_after_each_owned_adapter_link(self):
        # Discover the installed adapter's actual owned links from its preview.
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve() / "project"
            self._install_legacy(project)
            link_count = len(codex_project.codex_project_preview(project)["links"])
            self.assertEqual(link_count, 2)  # v2 uses files for agents and two skill links
        for index in range(link_count):
            for mode in ("repair", "rollback"):
                print(f"adapter-link={index} recovery={mode}", flush=True)
                with self.subTest(link=index, recovery=mode), tempfile.TemporaryDirectory() as directory:
                    project = Path(directory).resolve() / "project"
                    self._install_legacy(project)
                    adapter = codex_project.codex_project_preview(project)
                    try:
                        codex_project.install_codex_project(project, expected_preview_sha256=adapter["preview_sha256"])
                    except OSError as error:
                        self.skipTest(f"Native directory symlinks are unavailable: {error}")
                    preview = project_update.project_update_preview(project, SOURCE)
                    original, hit = project_update._switch_link, []
                    def interrupt(*args, **kwargs):
                        result = original(*args, **kwargs)
                        hit.append(args[1]["path"])
                        if len(hit) == index + 1:
                            raise OSError("injected after adapter link")
                        return result
                    with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
                          mock.patch.object(project_update, "_switch_link", side_effect=interrupt)):
                        with self.assertRaisesRegex(OSError, "adapter link"):
                            project_update.update_project_only(project, SOURCE,
                                expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                    self.assertEqual(len(hit), index + 1)
                    pending = project_update.project_recovery_preview(project, SOURCE)
                    with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                        action = project_update.repair_project_only if mode == "repair" else project_update.rollback_project_only
                        result = action(project, SOURCE, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
                    self.assertEqual(result["status"], "repaired" if mode == "repair" else "rolled-back")
                    self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")
                    self.assertEqual((project / "owner-data.txt").read_bytes(), b"owner data")
