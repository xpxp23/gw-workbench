"""Regression tests for GW-Workbench 4.3.2 fixes."""
import os
import stat
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest import mock

import gw_desktop
import server
import test_v43_audit_and_staging as fixtures


class TestGW432Fixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gw432-fix-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

    def test_overlay_mount_allows_distinct_leaf_st_dev_but_still_blocks_real_mount(self):
        folder = self.base / "cat" / "pack"
        folder.mkdir(parents=True)
        leaf = folder / "doc.txt"
        leaf.write_bytes(b"hello")
        real_lstat = Path.lstat

        def overlay_lstat(path):
            st = real_lstat(path)
            if path == leaf:
                return SimpleNamespace(st_dev=st.st_dev + 7, st_mode=st.st_mode, st_file_attributes=0)
            return st

        # Inject one coherent mount snapshot so this Linux policy is exercised even on Windows.
        with mock.patch.object(server, "_active_delete_mount_entries", return_value=((self.base, "overlay"),)), \
             mock.patch.object(Path, "lstat", overlay_lstat):
            server._validate_isolation_tree(folder)

        with mock.patch.object(server, "_active_delete_mount_entries",
                               return_value=((self.base, "overlay"), (leaf, "ext4"))):
            with self.assertRaises(server.ReadmeConflict):
                server._validate_isolation_tree(folder)

        with mock.patch.object(server, "_active_delete_mount_entries", return_value=((self.base, "ext4"),)), \
             mock.patch.object(Path, "lstat", overlay_lstat):
            with self.assertRaises(server.ReadmeConflict):
                server._validate_isolation_tree(folder)

    def test_parse_linux_mount_entries_extracts_fstype_and_unescapes(self):
        with mock.patch.object(server, "Path", PurePosixPath):
            entries = server._parse_linux_mount_entries(
                "235 155 0:42 / / rw - overlay overlay rw\n"
                "246 235 252:16 /work /data/my\\040dir rw - xfs /dev/vdb rw\n"
            )
            self.assertEqual(
                entries,
                [(PurePosixPath("/"), "overlay"), (PurePosixPath("/data/my dir"), "xfs")],
            )

    @unittest.skipIf(os.name == "nt", "POSIX XDG base directory and symbolic links")
    def test_preview_root_supports_symlinked_parent_and_missing_xdg_cache_home(self):
        real_cache = self.base / "real-cache"
        real_cache.mkdir(mode=0o700)
        link_cache = self.base / "link-cache"
        link_cache.symlink_to(real_cache, target_is_directory=True)
        with mock.patch.object(server, "_external_preview_parent", return_value=link_cache):
            root, nonce = server._external_preview_root(create=True)
            self.assertEqual(root.parent, real_cache)
            self.assertTrue((root / "owner.json").is_file())
            self.assertEqual(len(nonce), 32)

        missing_xdg = self.base / "fresh" / "xdg-cache"
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(missing_xdg)}):
            root2, _ = server._external_preview_root(create=True)
            self.assertTrue(missing_xdg.is_dir())
            self.assertTrue((root2 / "owner.json").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX SGID and chmod semantics")
    def test_preview_root_strips_sgid_and_self_heals_empty_orphan_only(self):
        sgid_parent = self.base / "sgid-parent"
        sgid_parent.mkdir(mode=0o755)
        os.chmod(sgid_parent, 0o2755)
        with mock.patch.object(server, "_external_preview_parent", return_value=sgid_parent):
            root, nonce1 = server._external_preview_root(create=True)
            self.assertEqual(stat.S_IMODE(root.lstat().st_mode), 0o700)
            self.assertTrue((root / "owner.json").is_file())

            # Simulate interrupted initialization: empty private root without owner.json -> self-heals.
            (root / "owner.json").unlink()
            root_healed, nonce2 = server._external_preview_root(create=True)
            self.assertEqual(root_healed, root)
            self.assertNotEqual(nonce2, nonce1)
            self.assertTrue((root / "owner.json").is_file())

            # Non-empty directory without owner.json MUST be refused (never adopted).
            (root / "owner.json").unlink()
            (root / "foreign.txt").write_bytes(b"unknown")
            with self.assertRaises(server._ExternalPreviewCacheMarkerError):
                server._external_preview_root(create=True)

    def test_preview_root_cleans_up_empty_dir_if_owner_write_fails(self):
        parent = self.base / "clean-parent"
        parent.mkdir(mode=0o700)
        with mock.patch.object(server, "_external_preview_parent", return_value=parent), \
             mock.patch.object(server, "_publish_external_preview_owner", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                server._external_preview_root(create=True)
        self.assertEqual(list(parent.iterdir()), [])

    def test_preview_reuse_hashes_outside_global_lock(self):
        parent = self.base / "lock-parent"
        parent.mkdir(mode=0o700)
        src = self.base / "report.pdf"
        src.write_bytes(b"%PDF-1.4 synthetic payload")
        lock_held_during_digest = []
        real_digest = server._external_preview_digest

        def probe_digest(path, expected):
            # Check whether another thread can acquire _EXTERNAL_PREVIEW_LOCK while digest runs.
            import threading
            acquired = []
            def try_lock():
                got = server._EXTERNAL_PREVIEW_LOCK.acquire(blocking=False)
                if got:
                    server._EXTERNAL_PREVIEW_LOCK.release()
                acquired.append(got)
            t = threading.Thread(target=try_lock)
            t.start()
            t.join()
            lock_held_during_digest.append(not acquired[0])
            return real_digest(path, expected)

        with mock.patch.object(server, "_external_preview_parent", return_value=parent), \
             mock.patch.object(server, "_ensure_external_preview_timer"):
            ident = server._external_open_identity(src)
            copy1, claim1 = server._prepare_external_open_copy(src, ident)
            server._finish_external_preview(copy1, claim1, True)
            with mock.patch.object(server, "_external_preview_digest", side_effect=probe_digest):
                copy2, claim2 = server._prepare_external_open_copy(src, ident)
                server._finish_external_preview(copy2, claim2, True)
            self.assertEqual(copy1, copy2)
            self.assertTrue(lock_held_during_digest)
            self.assertFalse(any(lock_held_during_digest), "Digest ran while holding _EXTERNAL_PREVIEW_LOCK")

    def test_gtk_drag_gesture_refreshes_on_active_motion_and_caps_total_age(self):
        now = [10.0]
        device = object()

        class Ev:
            def get_source_device(self):
                return device
            def get_device(self):
                return device

        g = gw_desktop._GtkDragGesture(clock=lambda: now[0])
        g.press((0, 0), Ev())
        serial = g.claim()
        self.assertIsNotNone(serial)
        # Continuous slow motion past initial 2.5s keeps gesture alive.
        now[0] = 11.5
        g.motion((5, 0), Ev())
        now[0] = 13.0
        g.motion((12, 0), Ev())
        g.resolved(serial, ["a.pdf"])
        taken = g.take()
        self.assertIsNotNone(taken)
        self.assertEqual(taken[0], ["a.pdf"])

        # Still expires if total gesture exceeds max_total_age (10s).
        g.press((0, 0), Ev())
        serial2 = g.claim()
        for t in (15.0, 17.0, 19.0, 21.0, 23.0):
            now[0] = t
            g.motion((20, 0), Ev())
        g.resolved(serial2, ["expired.pdf"])
        self.assertIsNone(g.take())


if __name__ == "__main__":
    unittest.main()
