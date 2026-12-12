import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import tempfile
import unittest

from ai_agent_fabric.windows_relative_export import open_relative, open_volume_root, exclusive_lock, private_descriptor, verify_descriptor, write_and_flush, replace_relative


@unittest.skipUnless(os.name == 'nt', 'Windows relative-handle probe')
class RelativeExportTests(unittest.TestCase):
    def test_ntfs_volume_root(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = open_volume_root(Path(tempfile.gettempdir()).anchor)
        kernel.CloseHandle(handle)

    def test_relative_create_is_exclusive_and_rejects_unsafe_names(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        with tempfile.TemporaryDirectory() as directory:
            root = kernel.CreateFileW(directory, 0x80000000, 3, None, 3, 0x02000000, None)
            self.assertNotEqual(root, ctypes.c_void_p(-1).value)
            try:
                child = open_relative(root, 'probe', directory=False, create=True,
                                      desired_access=0x40000000, sharing=3)
                try:
                    with self.assertRaises(OSError):
                        open_relative(root, 'probe', directory=False, create=True,
                                      desired_access=0x40000000, sharing=3)
                finally:
                    kernel.CloseHandle(child)
                for bad in ('../out', '..', 'x:y', 'x\\y'):
                    with self.assertRaises(ValueError):
                        open_relative(root, bad, directory=False, create=True,
                                      desired_access=0x40000000, sharing=3)
            finally:
                kernel.CloseHandle(root)
            self.assertTrue((Path(directory) / 'probe').is_file())

    def test_competing_locks_fail_and_release(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        with tempfile.TemporaryDirectory() as directory:
            root = kernel.CreateFileW(directory, 0x80000000, 3, None, 3, 0x02000000, None)
            first = open_relative(root, 'lock', directory=False, create=True, desired_access=0xc0000000, sharing=3)
            second = open_relative(root, 'lock', directory=False, create=False, desired_access=0xc0000000, sharing=3)
            try:
                with exclusive_lock(first):
                    with self.assertRaises(BlockingIOError):
                        with exclusive_lock(second):
                            pass
                with exclusive_lock(second):
                    pass
            finally:
                kernel.CloseHandle(second)
                kernel.CloseHandle(first)
                kernel.CloseHandle(root)

    def test_directory_acl_is_verified_by_handle(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        with tempfile.TemporaryDirectory() as directory:
            root = kernel.CreateFileW(directory, 0x80000000, 3, None, 3, 0x02000000, None)
            try:
                with private_descriptor() as descriptor:
                    child = open_relative(root, 'private', directory=True, create=True,
                                          desired_access=0xc0020000, sharing=3, security_descriptor=descriptor)
                    try:
                        verify_descriptor(child, descriptor)
                        file = open_relative(child, 'state', directory=False, create=True,
                                             desired_access=0xc0020000, sharing=3, security_descriptor=descriptor)
                        try:
                            verify_descriptor(file, descriptor)
                        finally:
                            kernel.CloseHandle(file)
                    finally:
                        kernel.CloseHandle(child)
            finally:
                kernel.CloseHandle(root)

    def test_flushed_relative_replace(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        with tempfile.TemporaryDirectory() as directory:
            root = kernel.CreateFileW(directory, 0x80000000, 3, None, 3, 0x02000000, None)
            try:
                (Path(directory) / 'snapshot').write_bytes(b'old')
                temp = open_relative(root, 'temp', directory=False, create=True,
                                     desired_access=0x40010000, sharing=3)
                try:
                    write_and_flush(temp, b'new')
                    replace_relative(temp, root, 'snapshot')
                finally:
                    kernel.CloseHandle(temp)
                self.assertEqual((Path(directory) / 'snapshot').read_bytes(), b'new')
            finally:
                kernel.CloseHandle(root)


if __name__ == '__main__':
    unittest.main()
