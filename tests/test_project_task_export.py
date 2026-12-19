from pathlib import Path
import os
import sqlite3
import tempfile
import unittest
import shutil
import subprocess
from unittest.mock import patch

from ai_agent_fabric.memory import MEMORY_SCHEMA_VERSION, SCHEMA
from ai_agent_fabric.project_task_export import export_project, _require_git_exclusion
from ai_agent_fabric.environment import detect_environment
from ai_agent_fabric.project_install import project_install_preview, install_project
from ai_agent_fabric.distribution import release_preview, install_release
import sys
from ai_agent_fabric.windows_export_store import project_state_handle, read_store
from ai_agent_fabric.task_export_adapter import parse_export
from ai_agent_fabric.project_data import project_data
from datetime import datetime, timezone


@unittest.skipUnless(os.name == 'nt', 'Windows export fixture')
class ProjectTaskExportTests(unittest.TestCase):
    def test_versioned_release_packages_export_and_ui(self):
        with tempfile.TemporaryDirectory() as folder:
            home, source = Path(folder) / 'fabric-home', Path(__file__).resolve().parents[1]
            preview = release_preview(source, home, 'test-task-export')
            self.assertTrue(preview)
            self.assertFalse(home.exists())
            release = Path(install_release(source, home, 'test-task-export'))
            for relative in ('src/ai_agent_fabric/project_task_export.py',
                             'src/ai_agent_fabric/windows_export_store.py',
                             'src/ai_agent_fabric/task_export_adapter.py', 'command-center/dist/app.js'):
                self.assertTrue((release / relative).is_file(), relative)

    def test_pinned_launcher_explicit_export(self):
        environment, git = detect_environment(), shutil.which('git')
        if not git or not environment.bash_path:
            self.skipTest('Git Bash unavailable')
        with tempfile.TemporaryDirectory() as folder:
            root, source = Path(folder), Path(__file__).resolve().parents[1]
            subprocess.run([environment.bash_path, '-c', 'exec "$@"', 'fabric', git, '-C', str(root), 'init', '-q'], check=True)
            (root / '.git/info/exclude').write_text('/.agent-fabric/task-export/\n', encoding='utf-8')
            preview = project_install_preview(root, source, 'codex')
            install_project(root, source, 'codex', expected_preview_sha256=preview['preview_sha256'])
            launcher = root / '.agent-fabric/runtime/bin/ai-agent-fabric.py'
            result = subprocess.run([sys.executable, '-I', '-S', '-B', str(launcher), 'project', 'export-tasks', str(root), '--json'],
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('exported', result.stdout)

    def test_git_exclusion_required(self):
        environment = detect_environment()
        git = shutil.which('git')
        if not git or not environment.bash_path:
            self.skipTest('Git Bash unavailable')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run([environment.bash_path, '-c', 'exec "$@"', 'fabric', git, '-C', str(root), 'init', '-q'], check=True)
            with self.assertRaises(ValueError):
                _require_git_exclusion(root)
            (root / '.git/info/exclude').write_text('\n'.join('/.agent-fabric/task-export/' + name for name in ('lock','identity','snapshot.json','temporary-check'))+'\n', encoding='utf-8')
            _require_git_exclusion(root)
            with self.assertRaises(ValueError):
                _require_git_exclusion(root, 'temporary-' + 'a'*32)
            (root / '.git/info/exclude').write_text('/.agent-fabric/task-export/\n', encoding='utf-8')
            _require_git_exclusion(root)
            _require_git_exclusion(root, 'temporary-' + 'a'*32)

    def test_explicit_export_then_read_without_source_connection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / '.agent-fabric'
            state.mkdir()
            db = sqlite3.connect(state / 'memory.db')
            db.executescript(SCHEMA)
            db.execute(f'PRAGMA user_version={MEMORY_SCHEMA_VERSION}')
            db.execute("INSERT INTO sessions(id,title) VALUES ('one','One')")
            db.execute("INSERT INTO task_lifecycles(session_id,task_package,status,next_action) VALUES ('one','specs/active/one','active','review')")
            db.execute("INSERT INTO socrates_chats(session_id,thread_id,status,client) VALUES ('one','private-chat-id','claimed','copilot')")
            db.commit()
            db.close()
            release = Path(__file__).resolve().parents[1]
            with patch('ai_agent_fabric.project_task_export.project_context', return_value={'release_root': str(release)}), \
                 patch('ai_agent_fabric.project_task_export._require_git_exclusion'), \
                 patch('ai_agent_fabric.project_task_export._tasks', return_value=[{'id':'one'}]), \
                 patch('ai_agent_fabric.project_task_export.task_root', return_value=root / 'specs'):
                report = export_project(root)
            self.assertEqual(report['status'], 'exported')
            with project_state_handle(root) as handle:
                binding, raw = read_store(handle)
            self.assertNotIn(b'private-chat-id', raw)
            parsed = parse_export(raw, binding, datetime.now(timezone.utc))
            self.assertEqual(parsed['lifecycle'][0]['next_action'], 'review')
            self.assertEqual(parsed['freshness'], 'fresh')
            profile = state / 'profile.json'
            profile.write_text('{"project_name":"Fixture"}', encoding='utf-8')
            context = {'release_root':str(release), 'project_contracts':{'profile':str(profile)},
                       'client':'codex', 'release':'fixture', 'update_available':False,
                       'shared_contracts':{'agent_profiles':str(release / 'core/agent-profiles.json')}}
            with patch('ai_agent_fabric.project_data.project_status', return_value={'status':'bound'}), \
                 patch('ai_agent_fabric.project_data.project_context', return_value=context), \
                 patch('ai_agent_fabric.project_data._tasks', return_value=[{'id':'one','title':'One','work_class':'planned'}]), \
                 patch('sqlite3.connect', side_effect=AssertionError('snapshot must not open SQLite')):
                snapshot = project_data(root)
            self.assertEqual(snapshot['sources']['lifecycle']['status'], 'available')
            self.assertEqual(snapshot['sources']['lifecycle']['data'][0]['next_action'], 'review')
            self.assertEqual(snapshot['sources']['lifecycle']['data'][0]['adapter'], 'copilot')


if __name__ == '__main__':
    unittest.main()
