from pathlib import Path
import os
import unittest
from unittest import mock

from ai_agent_fabric.project_processes import _matches, _validate_linux_visibility, active_project_processes


class ProjectProcessInspectionTest(unittest.TestCase):
    def test_relative_fabric_launcher_is_a_conservative_match(self) -> None:
        project = Path(os.path.abspath("project"))
        self.assertTrue(_matches(["python", "-I", "-S", "-B", ".agent-fabric/runtime/bin/ai-agent-fabric.py"], project))
        self.assertTrue(_matches(["python", "scripts/run-fabric.py"], project))
        self.assertFalse(_matches(["python", "unrelated.py"], project))

    def test_unsupported_host_fails_closed(self) -> None:
        with mock.patch("ai_agent_fabric.project_processes.os.name", "unsupported"):
            with self.assertRaisesRegex(ValueError, "unavailable"):
                active_project_processes(Path("project"))

    def test_filtered_procfs_and_pid_namespaces_fail_closed(self) -> None:
        initial = 0xEFFFFFFC
        full = "20 1 0:5 / /proc rw,nosuid - proc proc rw\n"
        _validate_linux_visibility(full, "NSpid:\t42\n", initial, initial)
        with self.assertRaisesRegex(ValueError, "Filtered"):
            _validate_linux_visibility(full.replace("proc proc rw", "proc proc rw,hidepid=2"), "NSpid:\t42\n", initial, initial)
        with self.assertRaisesRegex(ValueError, "namespace"):
            _validate_linux_visibility(full, "NSpid:\t42\n", initial + 1, initial + 1)
        with self.assertRaisesRegex(ValueError, "mapping"):
            _validate_linux_visibility(full, "NSpid:\t42 1\n", initial, initial)
        with self.assertRaisesRegex(ValueError, "unique"):
            _validate_linux_visibility("", "NSpid:\t42\n", initial, initial)
