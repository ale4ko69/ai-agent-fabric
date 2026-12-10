"""Conservative process observations for offline project-runtime maintenance.

The operator must maintain the offline window: these observations are snapshots,
not a guarantee that another process will not start immediately afterwards.
"""

from __future__ import annotations

import os
from pathlib import Path


def _matches(arguments: list[str], project: Path) -> bool:
    root = os.path.normcase(os.path.abspath(project))
    for argument in arguments:
        value = os.path.normcase(argument.replace("\\", os.sep).replace("/", os.sep))
        # Relative launcher paths do not reveal a process working directory on
        # all supported hosts. Treat them conservatively as possible users.
        if root in value or any(part in value for part in (".agent-fabric", "ai-agent-fabric.py", "run-fabric.py")):
            return True
    return False


def _python_image(name: str) -> bool:
    name = name.casefold()
    return name.startswith(("python", "pypy")) and ("." not in name or name.endswith(".exe") or name.startswith("python"))


def _validate_linux_visibility(mountinfo: str, status: str, self_pid_inode: int, init_pid_inode: int) -> None:
    """Reject procfs filters and non-initial or unidentifiable PID namespaces.

    Linux reserves this inode for the initial PID namespace. A different or
    unavailable identity is not proof of host-wide visibility, so fail closed.
    """
    initial_pid_namespace_inode = 0xEFFFFFFC
    if self_pid_inode != initial_pid_namespace_inode or init_pid_inode != initial_pid_namespace_inode:
        raise ValueError("Cannot establish host PID namespace visibility")
    mapping = [line.split()[1:] for line in status.splitlines() if line.startswith("NSpid:")]
    if len(mapping) != 1 or len(mapping[0]) != 1:
        raise ValueError("Cannot establish an unambiguous host PID mapping")
    matches = []
    for line in mountinfo.splitlines():
        before, separator, after = line.partition(" - ")
        if not separator:
            raise ValueError("Cannot parse process mount visibility")
        fields, tail = before.split(), after.split()
        if len(fields) < 6 or len(tail) < 3:
            raise ValueError("Cannot parse process mount visibility")
        if fields[4] == "/proc":
            matches.append((fields, tail))
    if len(matches) != 1:
        raise ValueError("Cannot establish a unique procfs mount")
    fields, tail = matches[0]
    if fields[3] != "/" or tail[0] != "proc":
        raise ValueError("Filtered or non-proc process mount is unsupported")
    options = set(fields[5].split(",")) | set(tail[2].split(","))
    if any(option.startswith("hidepid=") and option not in {"hidepid=0", "hidepid=off"} for option in options):
        raise ValueError("Filtered procfs process visibility is unsupported")


def _linux_processes(project: Path) -> list[int]:
    proc = Path("/proc")
    if not proc.is_dir():
        raise ValueError("Cannot inspect processes: /proc is unavailable")
    try:
        _validate_linux_visibility((proc / "self/mountinfo").read_text(encoding="utf-8"),
                                   (proc / "self/status").read_text(encoding="utf-8"),
                                   (proc / "self/ns/pid").stat().st_ino,
                                   (proc / "1/ns/pid").stat().st_ino)
    except OSError as error:
        raise ValueError("Cannot establish complete procfs visibility") from error
    active = []
    for entry in proc.iterdir():
        if not entry.name.isdecimal() or int(entry.name) == os.getpid():
            continue
        try:
            # Query the kernel-provided image name first. Unknown names cannot be
            # classified safely; an exited process is a normal snapshot race.
            image = (entry / "comm").read_text(encoding="utf-8").strip()
            if not _python_image(image):
                continue
            raw = (entry / "cmdline").read_bytes()
            if not raw:
                raise ValueError(f"Cannot inspect Python process {entry.name}")
            args = [os.fsdecode(part) for part in raw.split(b"\0") if part]
            if _matches(args, project):
                active.append(int(entry.name))
        except FileNotFoundError:
            continue
        except (PermissionError, OSError) as error:
            raise ValueError(f"Cannot inspect process {entry.name}: {error}") from error
    return active


def _windows_processes(project: Path) -> list[int]:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD),
                    ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
                    ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", ctypes.c_long),
                    ("flags", wintypes.DWORD), ("image", wintypes.WCHAR * 260)]
    class UnicodeString(ctypes.Structure):
        _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT),
                    ("buffer", ctypes.c_void_p)]
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, wintypes.ULONG,
        ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ValueError("Cannot obtain Windows process snapshot")
    active = []
    try:
        item = Entry()
        item.size = ctypes.sizeof(item)
        if not kernel.Process32FirstW(snapshot, ctypes.byref(item)):
            raise ValueError("Cannot enumerate Windows processes")
        while True:
            if item.pid != os.getpid() and _python_image(item.image):
                handle = kernel.OpenProcess(0x1000, False, item.pid)
                if not handle:
                    raise ValueError(f"Cannot inspect Python process {item.pid}")
                try:
                    needed = wintypes.ULONG()
                    ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(needed))
                    if not needed.value or needed.value > 1024 * 1024:
                        raise ValueError(f"Cannot read Python process command line {item.pid}")
                    data = ctypes.create_string_buffer(needed.value)
                    status = ntdll.NtQueryInformationProcess(handle, 60, data, len(data), ctypes.byref(needed))
                    if status != 0:
                        raise ValueError(f"Cannot read Python process command line {item.pid}")
                    value = UnicodeString.from_buffer(data)
                    start = ctypes.addressof(data)
                    if value.length % 2 or not value.buffer or not start <= value.buffer <= start + len(data) - value.length:
                        raise ValueError(f"Ambiguous Python process command line {item.pid}")
                    command = ctypes.wstring_at(value.buffer, value.length // 2)
                    if _matches([command], project):
                        active.append(item.pid)
                finally:
                    kernel.CloseHandle(handle)
            if not kernel.Process32NextW(snapshot, ctypes.byref(item)):
                if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise ValueError("Windows process enumeration ended unexpectedly")
                break
    finally:
        kernel.CloseHandle(snapshot)
    return active


def active_project_processes(project: Path) -> list[int]:
    """Return observable Python launchers; reject an unsupported or opaque host."""
    if os.name == "nt":
        return _windows_processes(project)
    if os.name == "posix" and Path("/proc").is_dir():
        return _linux_processes(project)
    raise ValueError("Process inspection is unavailable on this host; update refused")
