import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys
from unittest.mock import patch

from ai_agent_fabric.windows_export_store import identity, locked_store, publish, read_store, project_state_handle


@unittest.skipUnless(os.name == 'nt', 'Windows store fixture')
class ExportStoreTests(unittest.TestCase):
    def test_concurrent_first_initialization_has_one_binding(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            script = ('from ai_agent_fabric.windows_export_store import project_state_handle, locked_store, identity\n'
                      'import sys\n'
                      'try:\n'
                      ' with project_state_handle(sys.argv[1], write=True) as state, locked_store(state) as (directory, descriptor):\n'
                      '  print(identity(directory, descriptor))\n'
                      'except BlockingIOError: print("locked")\n')
            workers = [subprocess.Popen([sys.executable, '-c', script, root], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
            answers = []
            for process in workers:
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, stderr)
                answers.append(stdout.strip())
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                binding = identity(directory, descriptor)
            self.assertTrue(any(answer == binding for answer in answers))
            self.assertTrue(all(answer in ('locked', binding) for answer in answers))

    def test_state_path_cannot_be_renamed_while_held(self):
        with tempfile.TemporaryDirectory() as root:
            state_path = Path(root) / '.agent-fabric'
            state_path.mkdir()
            with project_state_handle(root) as state:
                with self.assertRaises(OSError):
                    state_path.rename(Path(root) / 'moved')

    def test_reparse_state_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as target:
            try:
                os.symlink(target, Path(root) / '.agent-fabric', target_is_directory=True)
            except OSError:
                self.skipTest('directory symlink unavailable')
            with self.assertRaises((OSError, ValueError)):
                with project_state_handle(root):
                    pass

    def test_competing_process_fails_without_replacing_export(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                identity(directory, descriptor)
                publish(directory, descriptor, b'old', verify_temp=lambda name: None)
                script = ('from ai_agent_fabric.windows_export_store import project_state_handle, locked_store\n'
                          'import sys\n'
                          'try:\n'
                          ' with project_state_handle(sys.argv[1], write=True) as state, locked_store(state): pass\n'
                          'except BlockingIOError:\n print("locked")\n')
                child = subprocess.run([sys.executable, '-c', script, root], capture_output=True, text=True, timeout=10)
                self.assertEqual(child.returncode, 0, child.stderr)
                self.assertIn('locked', child.stdout)
            with project_state_handle(root) as state:
                self.assertEqual(read_store(state)[1], b'old')

    def test_failed_replace_retains_previous_export(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                identity(directory, descriptor)
                publish(directory, descriptor, b'old', verify_temp=lambda name: None)
                with patch('ai_agent_fabric.windows_export_store.replace_relative', side_effect=OSError('fixture failure')):
                    with self.assertRaises(OSError):
                        publish(directory, descriptor, b'new', verify_temp=lambda name: None)
            self.assertEqual((Path(root) / '.agent-fabric/task-export/snapshot.json').read_bytes(), b'old')
            self.assertFalse(list((Path(root) / '.agent-fabric/task-export').glob('temporary-*')))

    def test_rejected_actual_temporary_name_is_never_created(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            seen = []
            def reject(name):
                seen.append(name)
                raise ValueError('not excluded')
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                identity(directory, descriptor)
                publish(directory, descriptor, b'old', verify_temp=lambda name: None)
                with self.assertRaises(ValueError):
                    publish(directory, descriptor, b'private', verify_temp=reject)
            self.assertEqual(len(seen), 1)
            self.assertFalse(list((Path(root) / '.agent-fabric/task-export').glob('temporary-*')))
            self.assertEqual((Path(root) / '.agent-fabric/task-export/snapshot.json').read_bytes(), b'old')

    def test_missing_identity_with_existing_export_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                identity(directory, descriptor)
                publish(directory, descriptor, b'old', verify_temp=lambda name: None)
            (Path(root) / '.agent-fabric/task-export/identity').unlink()
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                with self.assertRaises(ValueError):
                    identity(directory, descriptor)

    def test_flush_failure_after_replace_reports_uncertain_new_file(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                identity(directory, descriptor)
                publish(directory, descriptor, b'old', verify_temp=lambda name: None)
                with patch('ai_agent_fabric.windows_export_store.flush_directory', side_effect=OSError('durability uncertain')):
                    with self.assertRaisesRegex(OSError, 'durability uncertain'):
                        publish(directory, descriptor, b'new', verify_temp=lambda name: None)
            self.assertEqual((Path(root) / '.agent-fabric/task-export/snapshot.json').read_bytes(), b'new')

    def test_reader_rejects_hardlinked_snapshot(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                identity(directory, descriptor)
                publish(directory, descriptor, b'data', verify_temp=lambda name: None)
            os.link(Path(root) / '.agent-fabric/task-export/snapshot.json', Path(root) / 'alias')
            with project_state_handle(root) as state:
                with self.assertRaises(ValueError):
                    read_store(state)

    def test_crashed_exporter_releases_lock_and_old_export_survives(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                original = identity(directory, descriptor)
                publish(directory, descriptor, b'old', verify_temp=lambda name: None)
            script = ('from ai_agent_fabric.windows_export_store import project_state_handle, locked_store, _new\n'
                      'from ai_agent_fabric.windows_relative_export import write_and_flush\n'
                      'import os,sys\n'
                      'with project_state_handle(sys.argv[1], write=True) as state, locked_store(state) as (directory, descriptor):\n'
                      ' h=_new(directory,"temporary-orphan",descriptor,delete=True)\n'
                      ' write_and_flush(h,b"orphan")\n'
                      ' os._exit(0)\n')
            result = subprocess.run([sys.executable, '-c', script, root], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            with project_state_handle(root, write=True) as state, locked_store(state) as (directory, descriptor):
                self.assertEqual(identity(directory, descriptor), original)
            with project_state_handle(root) as state:
                self.assertEqual(read_store(state)[1], b'old')
            self.assertTrue((Path(root) / '.agent-fabric/task-export/temporary-orphan').exists())

    def test_open_project_ancestors_by_handle(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / '.agent-fabric').mkdir()
            with project_state_handle(root, write=True) as state:
                with locked_store(state) as (directory, descriptor):
                    binding = identity(directory, descriptor)
                    publish(directory, descriptor, b'fixture', verify_temp=lambda name: None)
            with project_state_handle(root) as state:
                self.assertEqual(read_store(state), (binding, b'fixture'))

    def test_binding_stable_and_replaces_existing_export(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        with tempfile.TemporaryDirectory() as root:
            handle = kernel.CreateFileW(root, 0xc0000000, 3, None, 3, 0x02000000, None)
            try:
                with locked_store(handle) as (directory, descriptor):
                    first = identity(directory, descriptor)
                    publish(directory, descriptor, b'old', verify_temp=lambda name: None)
                with locked_store(handle) as (directory, descriptor):
                    self.assertEqual(identity(directory, descriptor), first)
                    publish(directory, descriptor, b'new', verify_temp=lambda name: None)
                self.assertEqual(read_store(handle), (first, b'new'))
                self.assertEqual((Path(root) / 'task-export' / 'snapshot.json').read_bytes(), b'new')
            finally:
                kernel.CloseHandle(handle)


if __name__ == '__main__':
    unittest.main()
