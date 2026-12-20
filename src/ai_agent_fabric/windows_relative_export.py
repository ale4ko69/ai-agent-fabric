"""Windows handle-relative primitives for an explicit export (not wired yet).

The caller must verify every ancestor, owner and ACL before use. These helpers
do not claim that a pathname has been safely bound to a project.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from contextlib import contextmanager


class _UnicodeString(ctypes.Structure):
    _fields_ = [('length', wintypes.USHORT), ('maximum_length', wintypes.USHORT), ('buffer', wintypes.LPWSTR)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [('length', wintypes.ULONG), ('root', wintypes.HANDLE), ('name', ctypes.POINTER(_UnicodeString)),
                ('attributes', wintypes.ULONG), ('security_descriptor', ctypes.c_void_p), ('security_qos', ctypes.c_void_p)]


class _IOStatus(ctypes.Structure):
    _fields_ = [('status', ctypes.c_void_p), ('information', ctypes.c_size_t)]


class _Overlapped(ctypes.Structure):
    _fields_ = [('internal', ctypes.c_size_t), ('internal_high', ctypes.c_size_t),
                ('offset', wintypes.DWORD), ('offset_high', wintypes.DWORD), ('event', wintypes.HANDLE)]


@contextmanager
def exclusive_lock(handle: int):
    """Take a non-waiting Windows byte-range lock on a held regular file."""
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.DWORD, ctypes.POINTER(_Overlapped)]
    kernel.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                    ctypes.POINTER(_Overlapped)]
    overlapped = _Overlapped()
    if not kernel.LockFileEx(handle, 0x1 | 0x2, 0, 1, 0, ctypes.byref(overlapped)):
        raise BlockingIOError('export lock unavailable')
    try:
        yield
    finally:
        if not kernel.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped)):
            raise OSError('export lock release failed')


@contextmanager
def private_descriptor(*, directory: bool = True):
    """Create an owner-only protected descriptor for the current Windows user."""
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    kernel, advapi = ctypes.WinDLL('kernel32', use_last_error=True), ctypes.WinDLL('advapi32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    token, sid_text, descriptor = wintypes.HANDLE(), wintypes.LPWSTR(), ctypes.c_void_p()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise OSError('current identity unavailable')
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not size.value:
            raise OSError('current identity unavailable')
        data = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, data, size, ctypes.byref(size)):
            raise OSError('current identity unavailable')
        sid = ctypes.cast(data, ctypes.POINTER(ctypes.c_void_p))[0]
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(sid_text)):
            raise OSError('current identity unavailable')
        inheritance = 'OICI' if directory else ''
        sddl = f'O:{sid_text.value}D:P(A;{inheritance};FA;;;{sid_text.value})'
        if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
            raise OSError('private descriptor unavailable')
        yield descriptor.value
    finally:
        if descriptor:
            kernel.LocalFree(descriptor)
        if sid_text:
            kernel.LocalFree(sid_text)
        kernel.CloseHandle(token)


def verify_descriptor(handle: int, expected: int):
    """Compare the owner and DACL of the actual held handle to a descriptor."""
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    kernel, advapi = ctypes.WinDLL('kernel32', use_last_error=True), ctypes.WinDLL('advapi32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    advapi.GetSecurityInfo.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                                                            wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]
    actual, actual_text, expected_text = ctypes.c_void_p(), wintypes.LPWSTR(), wintypes.LPWSTR()
    try:
        if advapi.GetSecurityInfo(handle, 1, 5, None, None, None, None, ctypes.byref(actual)):
            raise OSError('security descriptor unavailable')
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(actual, 1, 5, ctypes.byref(actual_text), None):
            raise OSError('security descriptor unavailable')
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(expected, 1, 5, ctypes.byref(expected_text), None):
            raise OSError('security descriptor unavailable')
        if actual_text.value != expected_text.value:
            raise ValueError('private security descriptor mismatch')
    finally:
        for item in (actual_text, expected_text, actual):
            if item:
                kernel.LocalFree(item)


def write_bytes(handle: int, data: bytes):
    if os.name != 'nt' or not isinstance(data, bytes):
        raise ValueError('unsupported write')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    for offset in range(0, len(data), 1024 * 1024):
        chunk = data[offset:offset + 1024 * 1024]
        buffer = ctypes.create_string_buffer(chunk)
        written = wintypes.DWORD()
        if not kernel.WriteFile(handle, buffer, len(chunk), ctypes.byref(written), None) or written.value != len(chunk):
            raise OSError('export write failed')


def write_and_flush(handle: int, data: bytes):
    write_bytes(handle, data)
    if not _flush(handle):
        raise OSError('export flush failed')


def _flush(handle: int):
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    return kernel.FlushFileBuffers(handle)


def flush_directory(handle: int):
    if not _flush(handle):
        raise OSError('export replacement visible but directory durability uncertain')


def read_bounded(handle: int, limit: int) -> bytes:
    if os.name != 'nt' or not isinstance(limit, int) or limit < 0:
        raise ValueError('unsupported read')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetFileSizeEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong)]
    kernel.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    size = ctypes.c_longlong()
    if not kernel.GetFileSizeEx(handle, ctypes.byref(size)) or size.value < 0 or size.value > limit:
        raise ValueError('export file size invalid')
    chunks, remaining = [], size.value
    while remaining:
        block = ctypes.create_string_buffer(min(remaining, 1024 * 1024))
        read = wintypes.DWORD()
        if not kernel.ReadFile(handle, block, len(block), ctypes.byref(read), None) or not read.value:
            raise OSError('export read failed')
        chunks.append(block.raw[:read.value])
        remaining -= read.value
    return b''.join(chunks)


def require_single_link(handle: int):
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    class _Info(ctypes.Structure):
        _fields_ = [('attrs', wintypes.DWORD), ('created', wintypes.FILETIME), ('accessed', wintypes.FILETIME),
                    ('written', wintypes.FILETIME), ('volume', wintypes.DWORD), ('size_high', wintypes.DWORD),
                    ('size_low', wintypes.DWORD), ('links', wintypes.DWORD), ('index_high', wintypes.DWORD), ('index_low', wintypes.DWORD)]
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Info)]
    info = _Info()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)) or info.links != 1 or info.attrs & (0x400 | 0x10):
        raise ValueError('unsafe export file')


def delete_on_close(handle: int):
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    delete = wintypes.BOOL(True)
    if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
        raise OSError('temporary export cleanup failed')


def replace_relative(handle: int, parent_handle: int, name: str, *, replace: bool = True):
    """Rename a held, flushed temp handle relative to its held directory."""
    if os.name != 'nt' or not isinstance(name, str) or not name or name in ('.', '..') or any(c in name for c in '/\\:') or '\x00' in name:
        raise ValueError('unsupported relative name')
    encoded = name.encode('utf-16-le')
    if len(encoded) > 510:
        raise ValueError('relative name too long')

    class _RenameInfo(ctypes.Structure):
        _fields_ = [('replace', wintypes.BOOL), ('root', wintypes.HANDLE), ('length', wintypes.DWORD),
                    ('name', ctypes.c_ubyte * (len(encoded) + 2))]

    info = _RenameInfo(replace, parent_handle, len(encoded))
    ctypes.memmove(ctypes.addressof(info) + _RenameInfo.name.offset, encoded, len(encoded))
    native = ctypes.WinDLL('ntdll', use_last_error=True)
    native.NtSetInformationFile.argtypes = [wintypes.HANDLE, ctypes.POINTER(_IOStatus), ctypes.c_void_p, wintypes.ULONG, ctypes.c_int]
    native.NtSetInformationFile.restype = ctypes.c_long
    result = _IOStatus()
    if native.NtSetInformationFile(handle, ctypes.byref(result), ctypes.byref(info), ctypes.sizeof(info), 10) < 0:
        raise OSError('atomic export replacement failed')


def open_relative(parent_handle: int, name: str, *, directory: bool, create: bool,
                  desired_access: int, sharing: int, security_descriptor: int | None = None,
                  write_through: bool = False) -> int:
    """Open exactly one ordinary child relative to a verified held directory.

    The returned handle belongs to the caller. Fail closed on NT errors or a
    reparse object. File/ACL identity and containment are caller responsibilities.
    """
    if os.name != 'nt' or not isinstance(name, str) or not name or name in ('.', '..') or any(c in name for c in '/\\:') or '\x00' in name:
        raise ValueError('unsupported relative name')
    return _open_nt(parent_handle, name, directory=directory, create=create, desired_access=desired_access,
                    sharing=sharing, security_descriptor=security_descriptor, write_through=write_through)


def _open_nt(parent_handle, name, *, directory, create, desired_access, sharing, security_descriptor=None,
             write_through=False):
    encoded = name.encode('utf-16-le')
    if len(encoded) > 510:
        raise ValueError('relative name too long')
    buffer = ctypes.create_string_buffer(encoded + b'\x00\x00')
    unicode_name = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.cast(buffer, wintypes.LPWSTR))
    attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent_handle, ctypes.pointer(unicode_name),
                                   0x40, security_descriptor, None)
    status_block = _IOStatus()
    output = wintypes.HANDLE()
    native = ctypes.WinDLL('ntdll', use_last_error=True)
    native.NtCreateFile.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
                                   ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IOStatus),
                                   ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
                                   wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG]
    native.NtCreateFile.restype = ctypes.c_long
    # FILE_OPEN_REPARSE_POINT with one component; synchronous handle.
    options = 0x00200000 | 0x20 | (0x1 if directory else 0x40) | (0x2 if write_through else 0)
    status = native.NtCreateFile(ctypes.byref(output), desired_access | 0x00100080, ctypes.byref(attributes),
                                 ctypes.byref(status_block), None, 0x80, sharing,
                                 2 if create else 1, options, None, 0)
    if status < 0:
        raise OSError(status & 0xffffffff, 'relative object creation or open failed')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)

    class _AttributeTag(ctypes.Structure):
        _fields_ = [('attributes', wintypes.DWORD), ('tag', wintypes.DWORD)]

    info = _AttributeTag()
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    if not kernel.GetFileInformationByHandleEx(output, 9, ctypes.byref(info), ctypes.sizeof(info)) or info.attributes & 0x400:
        kernel.CloseHandle(output)
        raise OSError('relative object is unsafe')
    return output.value


def open_volume_root(anchor: str) -> int:
    """Open an absolute drive root as an NT handle for subsequent relative opens."""
    if os.name != 'nt' or len(anchor) != 3 or anchor[1:] != ':\\' or not anchor[0].isalpha():
        raise ValueError('unsupported volume root')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    if kernel.GetDriveTypeW(anchor) != 3:  # fixed local volume only
        raise ValueError('unsupported volume')
    handle = _open_nt(None, '\\??\\' + anchor, directory=True, create=False,
                      desired_access=0x80020000, sharing=3)
    filesystem = ctypes.create_unicode_buffer(32)
    kernel.GetVolumeInformationByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD,
                                                     ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                                     wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    final_volume = ctypes.create_unicode_buffer(1024)
    final_length = kernel.GetFinalPathNameByHandleW(handle, final_volume, len(final_volume), 1)  # VOLUME_NAME_GUID
    volume_path = final_volume.value
    if (not final_length or final_length >= len(final_volume) or not volume_path.startswith('\\\\?\\Volume{')
            or kernel.GetDriveTypeW(volume_path) != 3
            or not kernel.GetVolumeInformationByHandleW(handle, None, 0, None, None, None, filesystem, len(filesystem))
            or filesystem.value != 'NTFS'):
        kernel.CloseHandle(handle)
        raise ValueError('unsupported filesystem')
    return handle
