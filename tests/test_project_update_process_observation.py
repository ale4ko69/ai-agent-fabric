"""Observe live Windows Python processes around the legacy update boundary."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ai_agent_fabric import project_processes, project_update
import test_project_update_phases as phases


@unittest.skipUnless(sys.platform == "win32", "Windows process observation scenario")
class UpdateProcessObservationTest(unittest.TestCase):
    def _spawn(self, project):
        launcher = project / ".agent-fabric/runtime/bin/ai-agent-fabric.py"
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", "import time; print('ready', flush=True); time.sleep(300)", str(launcher)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(child.stdout.readline().strip(), "ready")
        self.addCleanup(self._stop, child)
        return child

    @staticmethod
    def _stop(child):
        if getattr(child, "_fabric_test_stopped", False):
            return
        if child.poll() is None:
            child.terminate()
        child.communicate(timeout=10)
        child._fabric_test_stopped = True

    def test_observed_launcher_before_and_after_journal_blocks_update(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve() / "project"
            phases.UpdatePhaseInterruptionTest()._install_legacy(project)
            preview = project_update.project_update_preview(project, phases.SOURCE)
            before = self._spawn(project)
            self.assertIn(before.pid, project_processes.active_project_processes(project))
            with self.assertRaisesRegex(ValueError, "Observable Fabric launcher"):
                project_update.update_project_only(project, phases.SOURCE,
                    expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
            self._stop(before)
            self.assertFalse((project / project_update.UPDATE_JOURNAL).exists())
            self.assertEqual((project / "owner-data.txt").read_bytes(), b"owner data")

            preview = project_update.project_update_preview(project, phases.SOURCE)
            original, spawned = project_update._publish_journal, []
            def start_after_journal(*args, **kwargs):
                result = original(*args, **kwargs)
                spawned.append(self._spawn(project))
                self.assertIn(spawned[0].pid, project_processes.active_project_processes(project))
                return result
            with mock.patch.object(project_update, "_publish_journal", side_effect=start_after_journal):
                with self.assertRaisesRegex(ValueError, "Observable Fabric launcher"):
                    project_update.update_project_only(project, phases.SOURCE,
                        expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
            self._stop(spawned[0])
            self.assertTrue((project / project_update.UPDATE_JOURNAL).exists())
            self.assertEqual((project / "owner-data.txt").read_bytes(), b"owner data")
            pending = project_update.project_recovery_preview(project, phases.SOURCE)
            result = project_update.repair_project_only(project, phases.SOURCE,
                expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
            self.assertEqual(result["status"], "repaired")
