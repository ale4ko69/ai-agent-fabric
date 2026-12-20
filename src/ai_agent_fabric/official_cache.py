"""Private official cache; all mutations are relative to held directory handles."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import stat
from uuid import uuid4

from .official_release import require
from .project_install import _portable_component, checked_directory


def _profile_home():
    if os.name == "nt":
        from .windows_official_cache import profile_home
        return profile_home()
    import pwd
    return Path(pwd.getpwuid(os.geteuid()).pw_dir)


def require_anchored_cache():
    if os.name == "nt":
        return  # Native backend verifies fixed NTFS, ownership, and durability when opening.
    require(os.name == "posix" and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and
            {os.open, os.mkdir, os.rename, os.unlink, os.rmdir, os.stat} <= os.supports_dir_fd and
            os.listdir in os.supports_fd,
            "Official release operations require an anchored private cache; this host is unsupported")


def _name(name):
    require(_portable_component(name) and "/" not in name, "Invalid official cache path component")
    return name


def check_private(path, info):
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            f"Official cache entry is not private: {path}")


class Directory:
    def __init__(self, path, fd, *, parent=None, private=False):
        self.path, self.fd, self.parent = path, fd, parent
        self.private = private
        self.protection = parent.protection if parent else None
        self.durable = parent.durable if parent else True
        self.identity = os.fstat(fd)
        self.object_id = (self.identity.st_dev, self.identity.st_ino)

    def _before_write(self):
        if self.protection:
            self.protection(self)
        else:
            self.verify()

    def verify(self):
        if self.parent is not None:
            self.parent.verify()
            current = os.stat(self.path.name, dir_fd=self.parent.fd, follow_symlinks=False)
        else:
            current = self.path.lstat()
        require(os.path.samestat(self.identity, current) and stat.S_ISDIR(current.st_mode),
                "Official cache ancestor was replaced")
        if self.private:
            check_private(self.path, current)

    @contextmanager
    def child(self, name, *, create=False, exclusive=False, private=True):
        name = _name(name)
        self.verify()
        if create:
            self._before_write()
            try:
                os.mkdir(name, mode=0o700, dir_fd=self.fd)
            except FileExistsError:
                if exclusive:
                    raise
            else:
                self.sync()
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
        try:
            child = Directory(self.path / name, fd, parent=self, private=private)
            if private:
                check_private(child.path, child.identity)
            elif private is False:
                info = child.identity
                require(info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022,
                        f"Unsafe official cache ancestor: {child.path}")
            child.verify()
            yield child
        finally:
            os.close(fd)

    def exists(self, name):
        self.verify()
        try:
            os.stat(_name(name), dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True

    @contextmanager
    def file(self, name, flags, mode):
        self.verify()
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            self._before_write()
        fd = os.open(_name(name), flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.fd)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unsafe official cache file")
            check_private(self.path / name, info)
            self.verify()
            with os.fdopen(fd, mode, closefd=False) as stream:
                yield stream
        finally:
            os.close(fd)

    def read_record(self, name, limit):
        with self.file(name, os.O_RDONLY, "rb") as file:
            result = file.read(limit + 1)
        require(len(result) <= limit, "Official cache record exceeds its bound")
        return result

    def write_record(self, name, data):
        name = _name(name)
        if self.exists(name):
            with self.file(name, os.O_RDONLY, "rb"):
                pass
        temp = ".record-" + uuid4().hex
        with self.file(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            self.promote(temp, self, name, replace=True, expected=os.fstat(file.fileno()))

    @contextmanager
    def member(self, name):
        class Writer:
            def write(_, data):
                self._before_write()
                return file.write(data)

        with self.file(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, "wb") as file:
            yield Writer()
            file.flush()
            if self.durable:
                os.fsync(file.fileno())

    def sync(self):
        self.verify()
        if self.durable:
            os.fsync(self.fd)

    def fence_send(self):
        self._before_write()
        # Each directory entry is made durable by its parent, including the
        # entry for the user profile. Flush the entire held chain leaf-first.
        for directory in _chain(self):
            directory.sync()
        self._before_write()

    def promote_source(self, name, destination, final, expected):
        self.promote(name, destination, final, expected=expected)

    def promote(self, name, destination, final, *, expected, replace=False):
        self._before_write()
        destination._before_write()
        require(replace or not destination.exists(final), "Official cache destination already exists")
        require(os.path.samestat(expected, os.stat(_name(name), dir_fd=self.fd, follow_symlinks=False)),
                "Official cache staging entry was replaced")
        os.rename(_name(name), _name(final), src_dir_fd=self.fd, dst_dir_fd=destination.fd)
        os.fsync(destination.fd)
        if self is not destination:
            os.fsync(self.fd)

    @contextmanager
    def locked(self):
        import fcntl
        with self.file("lock", os.O_RDWR | os.O_CREAT, "r+b") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another official operation holds the private cache lock; no action sent") from None
            require(os.path.samestat(os.fstat(lock.fileno()),
                                      os.stat("lock", dir_fd=self.fd, follow_symlinks=False)),
                    "Official cache lock was replaced")
            yield

    def _remove_contents(self):
        self.verify()
        for name in os.listdir(self.fd):
            info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                with self.child(name) as child:
                    child._remove_contents()
                self._before_write()
                os.rmdir(name, dir_fd=self.fd)
            else:
                self._before_write()
                os.unlink(name, dir_fd=self.fd)

    @contextmanager
    def scratch(self, prefix, *, name=None):
        if name is None:
            name = prefix + uuid4().hex
        with self.child(name, create=True, exclusive=True) as child:
            try:
                yield child
            finally:
                child._remove_contents()
                child._before_write()
                os.rmdir(name, dir_fd=self.fd)
                self.sync()


@contextmanager
def anchored(path, *, protected=False):
    require_anchored_cache()
    path = checked_directory(path, owned=not protected)
    if os.name == "nt":
        from .windows_official_cache import anchored_home
        with anchored_home(path, protected=protected) as home:
            yield home
        return
    anchor = Path(path.anchor)
    with ExitStack() as stack:
        fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        current = Directory(anchor, fd)
        require(protected or (current.identity.st_uid == 0 and not current.identity.st_mode & 0o022),
                "Unsafe official cache volume root")
        for name in path.parts[1:]:
            current = stack.enter_context(current.child(name, private=None if protected else False))
        current.verify()
        yield current


@contextmanager
def cache_root(*, protected=()):
    require_anchored_cache()
    home = checked_directory(_profile_home(), owned=True)
    root = home / ".ai-agent-fabric-release-cache"
    with ExitStack() as stack:
        guards = tuple(stack.enter_context(anchored(item, protected=True)) for item in dict.fromkeys(protected))
        parent = stack.enter_context(anchored(home))
        fence = _Protection(root, guards)
        parent.protection = fence
        fence(parent)
        if parent.exists(root.name):
            existing = stack.enter_context(parent.child(root.name))
            fence(existing)
        if os.name == "nt":
            # The root is reproducible: loss requires a new preview or an exact
            # recovery from the project journal. Its existing profile parent may
            # not support directory flush even when private children do.
            parent.durable = False
        with parent.child(root.name, create=True) as cache:
            if os.name == "nt":
                cache.durable = True
            fence(cache)
            yield cache


@contextmanager
def verification_scratch(*, protected=()):
    """Hold a private, isolated scratch tree without opening the updater cache."""
    home = checked_directory(_profile_home(), owned=True)
    name = ".fabric-verify-" + uuid4().hex
    with ExitStack() as stack:
        guards = tuple(stack.enter_context(anchored(item, protected=True)) for item in dict.fromkeys(protected))
        parent = stack.enter_context(anchored(home))
        parent.protection = _Protection(home / name, guards)
        parent.durable = False
        with parent.scratch(".fabric-verify-", name=name) as scratch:
            yield scratch


def _chain(node):
    while node is not None:
        yield node
        node = node.parent


class _Protection:
    def __init__(self, root, guards):
        self.root, self.guards = root, guards

    def __call__(self, cache):
        cache.verify()
        chain = tuple(_chain(cache))
        cache_ancestors = {node.object_id for node in chain}
        root_ids = {node.object_id for node in chain if node.path == self.root}
        for guard in self.guards:
            guard.verify()
            require(not self.root.is_relative_to(guard.path) and not guard.path.is_relative_to(self.root)
                    and guard.object_id not in cache_ancestors
                    and root_ids.isdisjoint(node.object_id for node in _chain(guard)),
                    "Official cache overlaps the target or installed tooling")
