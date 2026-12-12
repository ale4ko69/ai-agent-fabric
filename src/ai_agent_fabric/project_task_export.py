"""Explicit project-local task export; never invoked by snapshot refresh."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .distribution import project_context
from .environment import detect_environment
from .project_data import _tasks
from .project_git import _git, _ignore_matches
from .task_export_contract import MAX_BYTES, collect
from .task_specs import task_root
from .windows_export_store import _close, identity, locked_store, project_state_handle, publish
from .windows_relative_export import open_relative, require_single_link


def _require_git_exclusion(root: Path, temporary_name: str | None = None) -> None:
    environment = detect_environment()
    if environment.bash_path is None:
        raise ValueError('Bash is required to verify project-local Git exclusion')
    directory = '.agent-fabric/task-export'
    candidates = [directory + '/' + name for name in ('lock', 'identity', 'snapshot.json')]
    if temporary_name is not None:
        if not temporary_name.startswith('temporary-') or len(temporary_name) != 42 or any(c not in '0123456789abcdef' for c in temporary_name[10:]):
            raise ValueError('invalid temporary export name')
        candidates.append(directory + '/' + temporary_name)
    ignored = _ignore_matches(root, environment, candidates)
    if any(not ignored[path][1] or ignored[path][1].startswith('!') for path in candidates):
        raise ValueError('task export state must be excluded from Git before exporting')
    if _git(root, environment, 'ls-files', '-z', '--', directory):
        raise ValueError('task export state must not be Git tracked')


def export_project(root: Path, home: Path | None = None) -> dict:
    """Explicitly collect and publish an export using this project's pinned runtime.

    This writes local coordination/export state and may delay SQLite writers.
    A busy timeout and progress callback are best effort, not hard I/O limits.
    """
    root = Path(root).absolute()
    context = project_context(root, home)
    release = Path(context['release_root']).resolve()
    if not Path(__file__).resolve().is_relative_to(release):
        raise ValueError('export must run from the project pinned runtime')
    _require_git_exclusion(root)
    packages = {row['id']: (task_root(root) / 'active' / row['id']).relative_to(root).as_posix() for row in _tasks(root)}
    with project_state_handle(root, write=True) as state:
        with locked_store(state) as (directory, descriptor):
            binding = identity(directory, descriptor)
            memory = open_relative(state, 'memory.db', directory=False, create=False,
                                   desired_access=0x80000000, sharing=3)
            try:
                require_single_link(memory)
                database = root / '.agent-fabric' / 'memory.db'
                with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1.0)) as connection:
                    collected = collect(connection, packages)
            finally:
                _close(memory)
            payload = {'schema_version': 1, 'binding_id': binding, **collected}
            encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            if len(encoded) > MAX_BYTES:
                raise ValueError('export size invalid')
            publish(directory, descriptor, encoded, verify_temp=lambda name: _require_git_exclusion(root, name))
            return {'status': 'exported', 'collection_completed_at': collected['collection_completed_at']}
