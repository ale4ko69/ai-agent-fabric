"""Native Windows cache fixtures; no GitHub or installed launcher calls."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt", "native fixed-NTFS assertions")
class NativeOfficialCacheFixtures(unittest.TestCase):
    def setUp(self):
        from ai_agent_fabric import official_cache

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.profile = Path(temporary.name).resolve()
        self.target = self.profile / "target"
        self.target.mkdir()
        mocked_profile = patch.object(official_cache, "_profile_home", return_value=self.profile)
        mocked_profile.start()
        self.addCleanup(mocked_profile.stop)
        self.cache = official_cache.cache_root

    def test_native_record_replaces_atomically_and_anchor_blocks_movement(self):
        with self.cache(protected=(self.target,)) as directory:
            directory.write_record("receipt.json", b'{"status":"reserved"}')
            with directory.locked():
                with self.assertRaisesRegex(ValueError, "private cache lock"):
                    with directory.locked():
                        self.fail("a second lock owner was admitted")
                directory.write_record("receipt.json", b'{"status":"possibly-sent"}')
            with self.assertRaises(OSError):
                directory.path.rename(self.target / "unexpected")
        with self.cache(protected=(self.target,)) as directory:
            self.assertEqual(directory.read_record("receipt.json", 128), b'{"status":"possibly-sent"}')
        self.assertEqual(list(self.target.iterdir()), [])

    def test_real_profile_namespace_is_accepted(self):
        from ai_agent_fabric.windows_official_cache import anchored_home, profile_home

        with anchored_home(profile_home()) as profile:
            profile.verify()

    def test_native_child_creation_requires_confirmed_durability(self):
        from ai_agent_fabric import windows_official_cache as windows

        with self.cache(protected=(self.target,)) as directory:
            with patch.object(windows, "flush_directory", side_effect=OSError("injected no flush")):
                with self.assertRaisesRegex(OSError, "cannot confirm directory durability"):
                    with directory.child("native-child", create=True):
                        self.fail("directory creation durability not confirmed")

    def test_native_rejects_unverified_dacl_and_hard_links_before_receipt_use(self):
        from ai_agent_fabric.windows_relative_export import open_relative
        from ai_agent_fabric.windows_export_store import _close

        with self.cache(protected=(self.target,)) as directory:
            # Deliberately inherit rather than specifying a protected file descriptor.
            bad = open_relative(directory.handle, "unverified.json", directory=False, create=True,
                                desired_access=0xC0020000, sharing=3)
            _close(bad)
            with self.assertRaisesRegex(ValueError, "security descriptor"):
                directory.read_record("unverified.json", 128)
            directory.write_record("receipt.json", b"original")
            original = directory.path / "receipt.json"
            os.link(original, directory.path / "alias.json")
            with self.assertRaisesRegex(ValueError, "Unsafe Windows official cache object"):
                directory.read_record("receipt.json", 128)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_owner_alone_does_not_authorize_effective_delete_child(self):
        import ctypes
        from ctypes import wintypes
        from ai_agent_fabric.windows_official_cache import _namespace_acl
        from ai_agent_fabric.windows_relative_export import open_relative
        from ai_agent_fabric.windows_export_store import _close

        api = ctypes.WinDLL("advapi32")
        kernel = ctypes.WinDLL("kernel32")
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        stringify = api.ConvertSecurityDescriptorToStringSecurityDescriptorW
        stringify.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                              ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]
        parse = api.ConvertStringSecurityDescriptorToSecurityDescriptorW
        parse.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        with self.cache(protected=(self.target,)) as directory:
            expected = directory.descriptors[0]
            text = wintypes.LPWSTR()
            self.assertTrue(stringify(expected, 1, 5, ctypes.byref(text), None))
            try:
                base = text.value
            finally:
                kernel.LocalFree(text)
            for name, ace, rejects in (("effective", "(A;;DC;;;BU)", True),
                                       ("inherit-only", "(A;CIIO;DC;;;BU)", False)):
                descriptor = ctypes.c_void_p()
                self.assertTrue(parse(base + ace, 1, ctypes.byref(descriptor), None))
                try:
                    handle = open_relative(directory.handle, name, directory=True, create=True,
                                           desired_access=0xC0020000, sharing=3,
                                           security_descriptor=descriptor.value)
                    try:
                        for profile in (False, True):
                            with self.subTest(profile=profile, ace=name):
                                if rejects:
                                    with self.assertRaisesRegex(ValueError, "effective Windows ancestor namespace"):
                                        _namespace_acl(handle, expected, profile=profile)
                                else:
                                    _namespace_acl(handle, expected, profile=profile)
                    finally:
                        _close(handle)
                finally:
                    kernel.LocalFree(descriptor)

    def test_native_reparse_component_is_refused_without_target_writes(self):
        with self.cache(protected=(self.target,)) as directory:
            try:
                (directory.path / "redirect").symlink_to(self.target, target_is_directory=True)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("Windows environment does not permit fixture symlink creation")
                raise
            with self.assertRaises(OSError):
                with directory.child("redirect", create=True):
                    self.fail("reparse target opened as a cache directory")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_reopened_old_publish_path_is_read_only(self):
        from ai_agent_fabric import official_publish as publish
        from ai_agent_fabric.official_release import encoded

        path = self.profile / "retained-publish-output.json"
        invocation = "b0a2d165-51c9-482e-83aa-41e620c58bb6"
        sha = "a" * 40
        raw = encoded({"state": "possibly-sent", "invocation": invocation, "main_sha": sha, "run_id": 42})
        path.write_bytes(raw)
        emitted = []
        with patch.object(publish, "_checkout", return_value=(self.target, None)), \
                patch.object(publish.GitHub, "configured") as api, \
                patch.object(publish, "official_repository"), patch.object(publish, "workflow_id", return_value=2), \
                patch.object(publish, "_observe_repository", return_value=None) as observe, \
                patch.object(publish, "dispatch_once") as dispatch:
            api.return_value.request.return_value = {"login": "actor", "id": 1}
            result = publish.publish(self.target, None, self.profile, prior_outcome=path, emit=emitted.append)
        dispatch.assert_not_called()
        api.return_value.request.assert_called_once_with("/user")
        observe.assert_called_once()
        self.assertEqual(observe.call_args.args[:2], (api.return_value, sha))
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["invocation"], invocation)
        self.assertNotIn("run_id", result)
        self.assertEqual(emitted, [])
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(set(self.profile.iterdir()), {self.target, path})

    def test_held_protected_target_prevents_rename_during_cache_operation(self):
        with self.cache(protected=(self.target,)) as directory:
            with self.assertRaises(OSError):
                self.target.rename(directory.path / "target")
            directory.write_record("receipt.json", b"not target data")
        self.assertEqual(list(self.target.iterdir()), [])
