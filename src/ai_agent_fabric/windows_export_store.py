"""Experimental handle-relative export store, not wired to a project command.

Its caller must supply a verified local NTFS project-state directory handle and
exclude this directory from Git. Root/path verification is not provided here.
"""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
import uuid
from pathlib import Path

from .windows_relative_export import (delete_on_close, exclusive_lock, flush_directory, open_relative,
    open_volume_root, private_descriptor, read_bounded, replace_relative, require_single_link,
    verify_descriptor, write_and_flush)

_NOT_FOUND = 0xC0000034
_COLLISION = 0xC0000035
_READ_WRITE = 0xC0020000  # generic read/write plus READ_CONTROL


@contextmanager
def project_state_handle(project_root, *, write=False):
    """Open and hold each project-state ancestor by single-component handle."""
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    path = Path(project_root).absolute()
    if not path.is_absolute() or any(part in ('.', '..') for part in path.parts):
        raise ValueError('unsupported project path')
    handles = [open_volume_root(path.anchor)]
    try:
        components = (*path.parts[1:], '.agent-fabric')
        for index, part in enumerate(components):
            handles.append(open_relative(handles[-1], part, directory=True, create=False,
                                         desired_access=0x80020000 | (6 if write and index == len(components) - 1 else 0), sharing=3))
        yield handles[-1]
    finally:
        for handle in reversed(handles):
            _close(handle)


def _close(handle):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    if not kernel.CloseHandle(handle):
        raise OSError('export handle close failed')


def _existing(parent, name, descriptor, *, readonly=False):
    try:
        handle = open_relative(parent, name, directory=False, create=False,
                               desired_access=0x80020000 if readonly else _READ_WRITE,
                               sharing=7 if readonly else 3)
    except OSError as error:
        if error.errno == _NOT_FOUND:
            return None
        raise
    try:
        require_single_link(handle)
        verify_descriptor(handle, descriptor)
    except Exception:
        _close(handle)
        raise
    return handle


def _new(parent, name, descriptor, *, delete=False):
    handle = open_relative(parent, name, directory=False, create=True,
                           desired_access=_READ_WRITE | (0x10000 if delete else 0), sharing=3,
                           security_descriptor=descriptor)
    try:
        require_single_link(handle)
        verify_descriptor(handle, descriptor)
    except Exception:
        try:
            if delete:
                delete_on_close(handle)
        finally:
            _close(handle)
        raise
    return handle


@contextmanager
def locked_store(parent_handle):
    """Create/open private store and hold lock before identity or publication."""
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    with private_descriptor() as descriptor:
        created = False
        try:
            directory = open_relative(parent_handle, 'task-export', directory=True, create=True,
                                      desired_access=_READ_WRITE, sharing=3, security_descriptor=descriptor)
            created = True
        except OSError as error:
            if error.errno != _COLLISION:
                raise
            directory = open_relative(parent_handle, 'task-export', directory=True, create=False,
                                      desired_access=_READ_WRITE, sharing=3)
        try:
            verify_descriptor(directory, descriptor)
            if created:
                flush_directory(parent_handle)
            lock = _existing(directory, 'lock', descriptor)
            if lock is None:
                try:
                    lock = _new(directory, 'lock', descriptor)
                except OSError as error:
                    if error.errno != _COLLISION:
                        raise
                    lock = _existing(directory, 'lock', descriptor)
            if lock is None:
                raise ValueError('export lock missing')
            try:
                with exclusive_lock(lock):
                    yield directory, descriptor
            finally:
                _close(lock)
        finally:
            _close(directory)


def identity(directory, descriptor):
    stored = _existing(directory, 'identity', descriptor)
    if stored is None:
        previous = _existing(directory, 'snapshot.json', descriptor)
        if previous is not None:
            _close(previous)
            raise ValueError('export identity missing')
        value = str(uuid.uuid4())
        handle = _new(directory, 'identity', descriptor)
        try:
            write_and_flush(handle, value.encode('ascii'))
            flush_directory(directory)
        finally:
            _close(handle)
        return value
    try:
        raw = read_bounded(stored, 36).decode('ascii')
        if str(uuid.UUID(raw)) != raw:
            raise ValueError('invalid export identity')
        return raw
    finally:
        _close(stored)


def publish(directory, descriptor, payload, *, verify_temp):
    if not isinstance(payload, bytes) or len(payload) > 4 * 1024 * 1024:
        raise ValueError('export size invalid')
    previous = _existing(directory, 'snapshot.json', descriptor)
    if previous is not None:
        _close(previous)
    name = 'temporary-' + uuid.uuid4().hex
    verify_temp(name)  # Check the actual name before creating or writing it.
    temp = _new(directory, name, descriptor, delete=True)
    replaced = False
    try:
        write_and_flush(temp, payload)
        replace_relative(temp, directory, 'snapshot.json')
        replaced = True
        flush_directory(directory)
    finally:
        try:
            if not replaced:
                delete_on_close(temp)
        finally:
            _close(temp)


def read_store(parent_handle):
    """Read an existing store without creating, locking, or changing it."""
    if os.name != 'nt':
        raise ValueError('unsupported platform')
    with private_descriptor() as descriptor:
        try:
            directory = open_relative(parent_handle, 'task-export', directory=True, create=False,
                                      desired_access=0x80020000, sharing=7)
        except OSError as error:
            if error.errno == _NOT_FOUND:
                return None
            raise
        try:
            verify_descriptor(directory, descriptor)
            binding = _existing(directory, 'identity', descriptor, readonly=True)
            try:
                snapshot = _existing(directory, 'snapshot.json', descriptor, readonly=True)
            except Exception:
                if binding is not None:
                    _close(binding)
                raise
            if binding is None or snapshot is None:
                if binding is not None:
                    _close(binding)
                if snapshot is not None:
                    _close(snapshot)
                if binding is None and snapshot is not None:
                    raise ValueError('export identity missing')
                return None
            try:
                identifier = read_bounded(binding, 36).decode('ascii')
                if str(uuid.UUID(identifier)) != identifier:
                    raise ValueError('invalid export identity')
                return identifier, read_bounded(snapshot, 4 * 1024 * 1024)
            finally:
                try:
                    _close(snapshot)
                finally:
                    _close(binding)
        finally:
            _close(directory)
