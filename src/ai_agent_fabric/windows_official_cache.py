"""Native fixed-NTFS backend for the private official release cache."""
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from pathlib import Path
from uuid import UUID, uuid4

from .official_release import require
from .windows_export_store import _close
from .windows_relative_export import (
    delete_on_close, exclusive_lock, flush_directory, open_relative, open_volume_root,
    private_descriptor, read_bounded, replace_relative, require_single_link, verify_descriptor,
    write_and_flush, write_bytes,
)

_READ = 0x80020000                    # GENERIC_READ | READ_CONTROL
_WRITE = 0xC0020000                   # GENERIC_READ | GENERIC_WRITE | READ_CONTROL
_DELETE = 0x10000
_SHARE = 3                            # Never share delete on held ancestors.
_COLLISION = 0xC0000035


def profile_home():
    folder_id = (ctypes.c_ubyte * 16).from_buffer_copy(UUID("5e6c858f-0e22-4760-9afe-ea3317b67173").bytes_le)
    result = ctypes.c_void_p()
    get_folder = ctypes.WinDLL("shell32").SHGetKnownFolderPath
    get_folder.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    get_folder.restype = ctypes.c_long
    free = ctypes.WinDLL("ole32").CoTaskMemFree
    free.argtypes = [ctypes.c_void_p]
    try:
        require(get_folder(ctypes.byref(folder_id), 0, None, ctypes.byref(result)) == 0 and result.value,
                "Could not verify the Windows user profile for official cache")
        return Path(ctypes.wstring_at(result))
    finally:
        if result.value:
            free(result)


class _FileInfo(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("creation", wintypes.FILETIME), ("access", wintypes.FILETIME),
                ("write", wintypes.FILETIME), ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                ("size_low", wintypes.DWORD), ("links", wintypes.DWORD), ("index_high", wintypes.DWORD),
                ("index_low", wintypes.DWORD)]


def identity(handle, *, directory):
    get = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandle
    get.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FileInfo)]
    info = _FileInfo()
    require(get(handle, ctypes.byref(info)) and not info.attributes & 0x400
            and bool(info.attributes & 0x10) == directory and (directory or info.links == 1),
            "Unsafe Windows official cache object")
    return info.volume, (info.index_high << 32) | info.index_low


def _actual_path(handle):
    get = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    get.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get.restype = wintypes.DWORD
    value = ctypes.create_unicode_buffer(32768)
    size = get(handle, value, len(value), 0)
    require(0 < size < len(value) and value.value.startswith("\\\\?\\") and value.value[5:7] == ":\\",
            "Unsupported Windows official cache path")
    return Path(value.value[4:])


def _namespace_acl(handle, expected, *, profile=False):
    """Conservatively reject effective grants that can detach a held path component.

    GetSecurityInfo returns the applied DACL, including inherited ACEs.
    Inherit-only ACEs do not apply here; every actual child is checked separately.
    """
    kernel = ctypes.WinDLL("kernel32")
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    api = ctypes.WinDLL("advapi32")
    api.GetSecurityInfo.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    api.GetSecurityDescriptorOwner.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                               ctypes.POINTER(wintypes.BOOL)]
    api.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    api.IsValidAcl.argtypes = [ctypes.c_void_p]
    api.IsValidSid.argtypes = [ctypes.c_void_p]
    api.GetLengthSid.argtypes = [ctypes.c_void_p]
    api.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
    api.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    actual, dacl = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        require(api.GetSecurityInfo(handle, 1, 5, None, None, ctypes.byref(dacl), None, ctypes.byref(actual)) == 0
                and dacl and api.IsValidAcl(dacl), "Windows official cache ancestor DACL is unavailable or unrestricted")

        def sid_text(sid):
            text = wintypes.LPWSTR()
            try:
                require(sid and api.ConvertSidToStringSidW(sid, ctypes.byref(text)),
                        "Windows official cache ACL principal is unverifiable")
                return text.value
            finally:
                if text:
                    kernel.LocalFree(text)

        def owner(descriptor):
            sid, defaulted = ctypes.c_void_p(), wintypes.BOOL()
            require(api.GetSecurityDescriptorOwner(descriptor, ctypes.byref(sid), ctypes.byref(defaulted)),
                    "Windows official cache ancestor owner is unavailable")
            return sid_text(sid)

        user = owner(expected)
        privileged = {"S-1-5-18", "S-1-5-32-544",
                      "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"}
        require(owner(actual) in ({user, "S-1-5-32-544"} if profile else {user} | privileged),
                "Windows official cache ancestor has an untrusted owner")
        allowed = {user, "S-1-3-4"} | privileged  # OWNER RIGHTS applies only to the verified owner.
        sizes = (wintypes.DWORD * 3)()  # ACL_SIZE_INFORMATION
        require(api.GetAclInformation(dacl, ctypes.byref(sizes), ctypes.sizeof(sizes), 2),
                "Windows official cache ancestor ACE inventory is unavailable")
        for index in range(sizes[0]):
            ace = ctypes.c_void_p()
            require(api.GetAce(dacl, index, ctypes.byref(ace)) and ace, "Invalid Windows ancestor ACE")
            kind, flags = (ctypes.c_ubyte * 2).from_address(ace.value)
            if flags & 0x08 or kind == 1:  # INHERIT_ONLY_ACE or ACCESS_DENIED_ACE
                continue
            size = ctypes.c_uint16.from_address(ace.value + 2).value
            require(kind == 0 and size >= 16, "Unsupported effective ACE in Windows ancestor DACL")
            mask = wintypes.DWORD.from_address(ace.value + 4).value
            sid = ctypes.c_void_p(ace.value + 8)
            require(api.IsValidSid(sid) and api.GetLengthSid(sid) <= size - 8,
                    "Invalid Windows ancestor ACE principal")
            # Add-only rights on an existing ancestor don't permit replacement;
            # deletion, reparse/metadata control or broad writes do.
            mutation = 0x40 | 0x100 | 0x10 | 0x10000 | 0x40000 | 0x80000 | 0x02000000 | 0x10000000 | 0x40000000
            require(not mask & mutation or sid_text(sid) in allowed,
                    "Untrusted effective Windows ancestor namespace permissions")
    finally:
        if actual:
            kernel.LocalFree(actual)


class _Writer:
    def __init__(self, handle, fence):
        self.handle = handle
        self.fence = fence

    def write(self, data):
        self.fence()
        write_bytes(self.handle, data)

    def sync(self):
        write_and_flush(self.handle, b"")


class WindowsDirectory:
    def __init__(self, path, handle, descriptors, *, parent=None, private=False, verify_namespace=None):
        self.path, self.handle, self.descriptors = path, handle, descriptors
        self.parent, self.private = parent, private
        self.identity = identity(handle, directory=True)
        self.object_id = self.identity
        self.protection = parent.protection if parent else None
        self.durable = parent.durable if parent else True
        self.verify_namespace = verify_namespace

    def verify(self):
        if self.parent is not None:
            self.parent.verify()
        require(identity(self.handle, directory=True) == self.identity and _actual_path(self.handle) == self.path,
                "Windows official cache ancestor was replaced or redirected")
        if self.private:
            verify_descriptor(self.handle, self.descriptors[0])
        if self.verify_namespace is not None:
            _namespace_acl(self.handle, self.descriptors[0], profile=self.verify_namespace)

    def _before_write(self):
        if self.protection:
            self.protection(self)
        else:
            self.verify()

    @contextmanager
    def _entry(self, name, *, directory, access, create=False, exclusive=False, private=True):
        from .official_cache import _name

        self.verify()
        name = _name(name)
        path = self.path / name
        descriptor = self.descriptors[0 if directory else 1]

        def open_child(new):
            return open_relative(self.handle, name, directory=directory, create=new,
                                 desired_access=access, sharing=_SHARE,
                                 security_descriptor=descriptor if new else None,
                                 write_through=new and not directory and self.durable)

        created = False
        if create:
            self._before_write()
            require(private, "Cannot create a nonprivate Windows cache object")
            try:
                handle = open_child(True)
                created = True
            except OSError as error:
                if exclusive or error.errno != _COLLISION:
                    raise
                handle = open_child(False)
        else:
            handle = open_child(False)
        try:
            require(_actual_path(handle) == path, "Windows official cache path alias rejected")
            identity(handle, directory=directory)
            if private:
                verify_descriptor(handle, descriptor)
            if created and directory:
                self.sync()
            yield path, handle
        finally:
            _close(handle)

    @contextmanager
    def child(self, name, *, create=False, exclusive=False, private=True):
        with self._entry(name, directory=True, create=create, exclusive=exclusive,
                         private=private, access=_WRITE if private else _READ) as (path, handle):
            child = WindowsDirectory(path, handle, self.descriptors, parent=self, private=private)
            child.verify()
            yield child

    def exists(self, name):
        # The held parent cannot move. This is a read-only type probe, not a write route.
        self.verify()
        from .official_cache import _name
        try:
            (self.path / _name(name)).lstat()
        except FileNotFoundError:
            return False
        return True

    def sync(self):
        self._before_write()
        if not self.durable:  # Only transient native Publish verification uses this.
            return
        try:
            flush_directory(self.handle)
        except OSError as error:
            raise OSError("Windows official cache cannot confirm directory durability; operation stopped") from error

    def fence_send(self):
        self._before_write()
        # FlushFileBuffers documents file data and whole-volume flush, not a
        # power-loss fence for a chain of directory namespace changes. A
        # documented whole-volume flush requires administrative privileges.
        # A reopened, visible ledger path cannot substitute for that proof.
        raise ValueError("Native Windows Publish blocked: no supported non-admin full ledger namespace durability fence")

    @contextmanager
    def member(self, name):
        with self._entry(name, directory=False, access=_WRITE, create=True, exclusive=True) as (_, handle):
            writer = _Writer(handle, self._before_write)
            yield writer
            if self.durable:
                writer.sync()

    def read_record(self, name, limit):
        with self._entry(name, directory=False, access=_READ) as (_, handle):
            return read_bounded(handle, limit)

    def write_record(self, name, data):
        from .official_cache import _name
        name = _name(name)
        if self.exists(name):
            with self._entry(name, directory=False, access=_READ):
                pass
        temp = ".record-" + uuid4().hex
        with self._entry(temp, directory=False, access=_WRITE | _DELETE, create=True, exclusive=True) as (_, handle):
            self._before_write()
            write_and_flush(handle, data)
            self._before_write()
            replace_relative(handle, self.handle, name)
            self.sync()  # If the filesystem won't confirm directory durability, never send.

    def promote_source(self, name, destination, final, expected):
        from .official_cache import _name
        destination._before_write()
        with self._entry(name, directory=True, access=_WRITE | _DELETE) as (_, handle):
            require(identity(handle, directory=True) == expected, "Windows official source staging entry was replaced")
            self._before_write()
            destination._before_write()
            replace_relative(handle, destination.handle, _name(final), replace=False)
            destination.sync()
            self.sync()

    @contextmanager
    def locked(self):
        with self._entry("lock", directory=False, access=_WRITE, create=True) as (_, handle), ExitStack() as lock:
            try:
                lock.enter_context(exclusive_lock(handle))
            except BlockingIOError:
                raise ValueError("Another official operation holds the private cache lock; no action sent") from None
            self.verify()
            yield

    def verify_tree(self):
        self.verify()
        for path in self.path.iterdir():
            if getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
                raise ValueError("Windows official cache tree contains a reparse point")
            if path.is_dir():
                with self.child(path.name) as child:
                    child.verify_tree()
            else:
                with self._entry(path.name, directory=False, access=_READ):
                    pass

    def _remove_contents(self):
        self.verify()
        for path in self.path.iterdir():
            if getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
                raise ValueError("Windows scratch tree contains a reparse point")
            if path.is_dir():
                with self.child(path.name) as child:
                    child._remove_contents()
                    expected = child.identity
                self._remove_directory(path.name, expected)
            else:
                with self._entry(path.name, directory=False, access=_WRITE | _DELETE) as (_, handle):
                    require_single_link(handle)
                    self._before_write()
                    delete_on_close(handle)

    def _remove_directory(self, name, expected):
        with self._entry(name, directory=True, access=_WRITE | _DELETE) as (_, handle):
            require(identity(handle, directory=True) == expected, "Windows scratch directory was replaced")
            self._before_write()
            delete_on_close(handle)

    @contextmanager
    def scratch(self, prefix, *, name=None):
        if name is None:
            name = prefix + uuid4().hex
        completed_cleanup = False
        try:
            with self.child(name, create=True, exclusive=True) as child:
                expected = child.identity
                try:
                    yield child
                finally:
                    child._remove_contents()
                    completed_cleanup = True
        finally:
            if completed_cleanup:
                self._remove_directory(name, expected)
                self.sync()


@contextmanager
def anchored_home(home, *, protected=False):
    with ExitStack() as stack:
        descriptors = (stack.enter_context(private_descriptor()),
                       stack.enter_context(private_descriptor(directory=False)))
        handle = open_volume_root(home.anchor)
        stack.callback(_close, handle)
        current = WindowsDirectory(Path(home.anchor), handle, descriptors, verify_namespace=None if protected else False)
        current.verify()
        require(protected or len(home.parts) > 1, "Windows official cache cannot use a drive root as profile")
        for index, name in enumerate(home.parts[1:], start=1):
            profile = index == len(home.parts) - 1
            path, handle = stack.enter_context(current._entry(
                name, directory=True, access=0x80 if protected else _WRITE if profile else _READ, private=False))
            current = WindowsDirectory(path, handle, descriptors, parent=current,
                                       verify_namespace=None if protected else profile)
        current.verify()
        yield current
