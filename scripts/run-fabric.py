"""Run the Fabric CLI directly from a development checkout.

Installed releases use their global launcher for normal operations. This helper is the
source-versioned installer entry point for first installation, reviewed cross-version
bootstrap and launcher delegation. It does not itself create state without an invoked
state-changing command.
"""

import sys


reviewed_updater_sha = None
if sys.argv[1:2] == ["--reviewed-updater-sha"]:
    if len(sys.argv) < 5 or sys.argv[3] != "project" or sys.argv[4] not in {"update", "recover"}:
        raise SystemExit("--reviewed-updater-sha is only for official project update or recover")
    reviewed_updater_sha = sys.argv[2]
    del sys.argv[1:3]

if sys.argv[1:2] == ["publish"]:
    raise SystemExit("Publish requires the installed ai-agent-fabric dispatcher in the official checkout")

PROJECT_BOOTSTRAP = sys.argv[1:2] == ["project"] and sys.argv[2:3] in (
    ["install"], ["git-cleanup"], ["update"], ["update-many"], ["recover"],
    ["codex-migrate"], ["codex-migration-recover"],
)
if PROJECT_BOOTSTRAP:
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit(f"project {sys.argv[2]} requires python -I -S -B scripts/run-fabric.py")

from pathlib import Path


def verify_updater_checkout(root, reviewed_sha):
    """Check raw checkout bytes before exposing src to Python's import machinery."""
    import hashlib
    import os
    import re
    import shutil
    import stat
    import subprocess

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def ordinary(path):
        info = path.lstat()
        require(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400,
                f"Updater checkout contains a link or reparse point: {path}")
        return info

    require(re.fullmatch(r"[0-9a-f]{40}", reviewed_sha), "Supply the independently reviewed full updater commit SHA")
    require(Path.cwd() == root, "Run the updater from the root of its external checkout")
    for directory in (*reversed(root.parents), root, root / ".git"):
        require(stat.S_ISDIR(ordinary(directory).st_mode), "Updater requires an ordinary separate Git checkout")
    git = shutil.which("git")
    require(git, "Git is required to verify the updater checkout")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull)

    def read(*args):
        try:
            result = subprocess.run([git, "--no-pager", *args], cwd=root, env=env,
                                    capture_output=True, timeout=30)
        except subprocess.TimeoutExpired:
            raise ValueError("Updater checkout verification timed out") from None
        require(result.returncode == 0, "Could not verify updater checkout Git metadata")
        return result.stdout

    require((root / ".git/HEAD").read_bytes().strip() == reviewed_sha.encode("ascii")
            and read("rev-parse", "--verify", "HEAD^{commit}").strip() == reviewed_sha.encode("ascii"),
            "Updater checkout must be detached at the independently reviewed SHA")
    require(not read("diff-index", "--cached", "--name-only", "-z", reviewed_sha, "--"),
            "Updater checkout has staged changes")
    files = {}
    directories = set()
    for row in read("ls-tree", "-rz", reviewed_sha).split(b"\0"):
        if not row:
            continue
        metadata, name = row.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        require(mode in {b"100644", b"100755"} and kind == b"blob",
                "Updater commit must contain ordinary tracked files only")
        path = root / name.decode("utf-8")
        files[path] = oid
        directories.update(parent for parent in path.parents if parent != root and parent.is_relative_to(root))

    def scan(directory):
        for path in directory.iterdir():
            if path == root / ".git":
                continue
            info = ordinary(path)
            if stat.S_ISDIR(info.st_mode) and path in directories:
                scan(path)
            else:
                require(path in files and stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                        f"Updater checkout contains an extra or non-ordinary entry: {path}")
                data = path.read_bytes()
                header = f"blob {len(data)}\0".encode("ascii")
                require(hashlib.sha1(header + data, usedforsecurity=False).hexdigest().encode("ascii") == files.pop(path),
                        f"Updater checkout bytes differ from the reviewed commit: {path}")

    scan(root)
    require(not files, "Updater checkout is missing tracked files")


ROOT = Path(__file__).absolute().parents[1] if reviewed_updater_sha is not None else Path(__file__).resolve().parents[1]
if reviewed_updater_sha is not None:
    try:
        verify_updater_checkout(ROOT, reviewed_updater_sha)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
# Project-only bootstrap читает .py напрямую: -B запрещает запись, но не чтение чужого .pyc.
if PROJECT_BOOTSTRAP:
    import stat
    from importlib.abc import MetaPathFinder
    from importlib.machinery import PathFinder, SourceFileLoader

    class SourceOnlyLoader(SourceFileLoader):
        def get_code(self, fullname):
            # Проверка до первого runtime-импорта: связанный src не должен успеть исполниться.
            origin = Path(self.path)
            for path in (*reversed(origin.parents), origin):
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ImportError("Fabric source imports cannot use links or reparse points")
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ImportError("Fabric source imports require regular, non-hard-linked files")
            return self.source_to_code(origin.read_bytes(), self.path)

    class FabricSourceFinder(MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "ai_agent_fabric" or fullname.startswith("ai_agent_fabric."):
                search = [str(ROOT / "src")] if reviewed_updater_sha is not None and path is None else path
                spec = PathFinder.find_spec(fullname, search)
                if spec is None and reviewed_updater_sha is not None:
                    raise ImportError(f"Missing module in reviewed updater: {fullname}")
                if spec is not None:
                    if not isinstance(spec.loader, SourceFileLoader):
                        raise ImportError("Fabric source imports require versioned Python source")
                    spec.loader = SourceOnlyLoader(fullname, spec.origin)
                return spec
            return None

    sys.meta_path.insert(0, FabricSourceFinder())
if reviewed_updater_sha is None:
    sys.path.insert(0, str(ROOT / "src"))

from ai_agent_fabric.__main__ import main


if __name__ == "__main__":
    main(project_bootstrap=PROJECT_BOOTSTRAP, reviewed_updater_root=ROOT if reviewed_updater_sha is not None else None)
