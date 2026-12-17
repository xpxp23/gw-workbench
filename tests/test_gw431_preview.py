"""Isolated preview cache tests. Shell launches are mocked and all files are synthetic."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import server
import test_v43_audit_and_staging as staging_fixture


class ExternalPreviewTests(unittest.TestCase):
    def setUp(self):
        space = tempfile.TemporaryDirectory(prefix="gw431-preview-fixture-")
        self.addCleanup(space.cleanup)
        self.root = Path(space.name).resolve()
        self.parent = self.root / "cache"
        self.parent.mkdir(mode=0o700)
        for name, impl in (("_external_preview_parent", lambda create=False: self.parent),
                           ("_ensure_external_preview_timer", lambda: None)):
            patch = mock.patch.object(server, name, side_effect=impl)
            patch.start()
            self.addCleanup(patch.stop)

    def source(self, name, contents=b"preview contents", directory=None):
        folder = self.root if directory is None else self.root / directory
        folder.mkdir(mode=0o700, exist_ok=True)
        file = folder / name
        file.write_bytes(contents)
        return file

    @staticmethod
    def copy(path):
        snapshot, claim = server._prepare_external_open_copy(path, server._external_open_identity(path))
        server._finish_external_preview(snapshot, claim, True)
        return snapshot

    @staticmethod
    def expire(copy):
        _, nonce = server._external_preview_root()
        meta = server._external_preview_entry(copy.parent, nonce)
        server._write_external_preview_meta(copy.parent / "entry.json", dict(meta, expires=int(time.time()) - 2),
                                            update=True)

    def test_valid_255_byte_basename_is_kept_without_prefix(self):
        filename = "公" * 83 + "A.docx"
        self.assertEqual(len(filename.encode("utf-8")), 255)
        path = self.source(filename)
        copy = self.copy(path)
        self.assertEqual(copy.name, filename)
        self.assertEqual(copy.read_bytes(), path.read_bytes())
        self.assertEqual(copy.parent.parent, server._external_preview_root()[0])

    @unittest.skipUnless(os.name == "nt", "Windows full path limit")
    def test_long_cache_parent_truncates_stem_and_preserves_extension(self):
        path = self.source("公" * 83 + "A.docx")
        self.parent = self.root / ("x" * 75)
        self.parent.mkdir()
        copy = self.copy(path)
        self.assertLessEqual(len(str(copy).encode("utf-16-le")) // 2, 259)
        self.assertTrue(copy.name.startswith("公"))
        self.assertEqual(copy.suffix, ".docx")
        self.assertNotEqual(copy.name, path.name)
        self.assertEqual(copy.read_bytes(), path.read_bytes())

    def test_reuses_25_clicks_only_for_same_origin_and_version(self):
        source_a = self.source("同名.pdf", directory="dept-a")
        source_b = self.source("同名.pdf", directory="dept-b")
        copy_a = self.copy(source_a)
        for _ in range(25):
            self.assertEqual(self.copy(source_a), copy_a)
        copy_b = self.copy(source_b)
        self.assertEqual(copy_b.name, copy_a.name)
        self.assertNotEqual(copy_b, copy_a)
        source_a.write_bytes(b"new legitimate revision")
        changed = self.copy(source_a)
        self.assertNotEqual(changed, copy_a)
        self.assertEqual(changed.read_bytes(), source_a.read_bytes())
        self.assertEqual(copy_a.read_bytes(), b"preview contents")
        root, nonce = server._external_preview_root()
        self.assertEqual(server._external_preview_inventory(root, nonce)[0], 3)

    def test_same_length_new_source_with_old_mtime_gets_fresh_copy(self):
        original = self.source("同版本日期.docx", b"original")
        old = self.copy(original)
        stat_before = original.stat()
        original.write_bytes(b"revision")
        os.utime(original, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
        new = self.copy(original)
        self.assertNotEqual(old, new)
        self.assertEqual(old.read_bytes(), b"original")
        self.assertEqual(new.read_bytes(), b"revision")
        self.assertEqual(self.copy(original), new)

    def test_edited_snapshot_never_reused_even_with_same_size_and_mtime(self):
        original = self.source("稿件.docx", b"unchanged")
        edited = self.copy(original)
        times = edited.stat()
        edited.write_bytes(b"different")
        os.utime(edited, ns=(times.st_atime_ns, times.st_mtime_ns))
        fresh = self.copy(original)
        self.assertNotEqual(fresh, edited)
        self.assertEqual(fresh.read_bytes(), b"unchanged")
        self.assertEqual(edited.read_bytes(), b"different")
        self.assertEqual(original.read_bytes(), b"unchanged")

    def test_startup_checks_only_known_cache_and_expired_owned_copies(self):
        server._recover_external_previews_on_startup()
        self.assertEqual(list(self.parent.iterdir()), [])
        expired = self.copy(self.source("expired.pdf"))
        active = self.copy(self.source("active.pdf"))
        self.expire(expired)
        unknown = expired.parent.parent / "p_43210abcdef0"
        unknown.mkdir()
        protected = unknown / "keep.txt"
        protected.write_bytes(b"unrelated slot")
        legacy = self.root / "gw_external_preview_legacy"
        legacy.mkdir()
        untouched = legacy / "old.txt"
        untouched.write_bytes(b"unrelated to new private cache")
        sidecar = expired.parent / "reader-note.tmp"
        sidecar.write_bytes(b"reader owned")
        server._recover_external_previews_on_startup()
        self.assertFalse(expired.exists())
        self.assertTrue(active.exists())
        self.assertTrue(protected.is_file())
        self.assertTrue(untouched.is_file())
        self.assertTrue(sidecar.is_file())

    @unittest.skipUnless(os.name == "nt", "Windows viewer sharing behavior")
    def test_expired_open_handle_is_retained_and_retried(self):
        import ctypes as c
        from ctypes import wintypes as w
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
        kernel.CreateFileW.restype = w.HANDLE
        kernel.CloseHandle.argtypes = [w.HANDLE]
        copy = self.copy(self.source("busy.pdf"))
        self.expire(copy)
        handle = kernel.CreateFileW(str(copy), 0x80000000, 1, None, 3, 0, None)  # FILE_SHARE_READ, not DELETE
        self.assertNotIn(handle, (None, c.c_void_p(-1).value))
        try:
            server._recover_external_previews_on_startup()
            self.assertTrue(copy.exists())
            self.assertTrue((copy.parent / "entry.json").exists())
        finally:
            kernel.CloseHandle(handle)
        server._recover_external_previews_on_startup()
        self.assertFalse(copy.exists())
        self.assertFalse(copy.parent.exists())

    def test_pending_claims_do_not_delete_copy_another_request_still_needs(self):
        original = self.source("claims.pdf")
        snapshot, first = server._prepare_external_open_copy(original, server._external_open_identity(original))
        second_copy, second = server._prepare_external_open_copy(original, server._external_open_identity(original))
        self.assertEqual(snapshot, second_copy)
        server._finish_external_preview(snapshot, first, False)
        self.assertTrue(snapshot.exists())
        server._finish_external_preview(second_copy, second, True)
        self.assertTrue(second_copy.exists())

    def test_reuse_remains_available_at_slot_budget(self):
        one, two, three = (self.source(name + ".pdf") for name in ("first", "second", "third"))
        with mock.patch.object(server, "_EXTERNAL_PREVIEW_LIMIT", 2):
            self.copy(one)
            stable = self.copy(two)
            self.assertEqual(self.copy(two), stable)
            with self.assertRaises(ValueError):
                self.copy(three)
            self.expire(stable)
            self.assertEqual(self.copy(three).read_bytes(), three.read_bytes())

    def test_current_session_heartbeat_is_not_stale_but_real_operation_is(self):
        app = staging_fixture.TestV43AuditAndStaging()
        app.setUp()
        self.addCleanup(app.tearDown)
        original = self.source("外部测试.pdf")
        workspace = server._workspace_id(app.ws_root)
        token = "preview_" + os.urandom(4).hex()
        status, sync = app._req("POST", "/api/local/staging/sync", {
            "session_token": token, "workspace_id": workspace, "expected_revision": 0,
            "operations": [{"op": "add", "item": {"kind": "external", "abs_path": str(original)}}],
        })
        self.assertEqual(status, 200, sync)
        payload = {"type": "file", "session_token": token, "workspace_id": workspace,
                   "expected_revision": sync["revision"], "staging_key": sync["keys"][0]}
        actual_prepare = server._prepare_external_open_copy

        def heartbeat(*args):
            prepared = actual_prepare(*args)
            status, state = app._req("GET", f"/api/local/staging?session={token}&workspace_id={workspace}")
            self.assertEqual(status, 200)
            self.assertEqual(state["revision"], sync["revision"])
            return prepared

        with mock.patch.object(server, "_prepare_external_open_copy", side_effect=heartbeat), \
             mock.patch.object(server.os, "startfile", create=True) as open_file, \
             mock.patch.object(server.shutil, "which", return_value="/test/viewer"), \
             mock.patch.object(server.subprocess, "Popen") as process:
            status, result = app._req("POST", "/api/local/open", payload)
            self.assertEqual(status, 200, result)
            self.assertTrue(result["preview_copy"])
            self.assertEqual(result["expires_in_seconds"], 3600)
            opened = Path(open_file.call_args.args[0] if os.name == "nt" else process.call_args.args[0][-1])
            self.assertEqual(opened.read_bytes(), original.read_bytes())
            self.assertNotEqual(opened, original)
            open_file.reset_mock()
            process.reset_mock()
            _, cleared = app._req("POST", "/api/local/staging/sync", {
                "session_token": token, "workspace_id": workspace, "expected_revision": sync["revision"],
                "operations": [{"op": "clear"}],
            })
            self.assertEqual(cleared["keys"], [])
            status, _ = app._req("POST", "/api/local/open", payload)
            self.assertEqual(status, 409)
            open_file.assert_not_called()
            process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
