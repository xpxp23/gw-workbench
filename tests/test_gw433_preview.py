"""Windows/Unix private preview regression tests, using only generated files."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import server


class Preview433Tests(unittest.TestCase):
    def setUp(self):
        space = tempfile.TemporaryDirectory(prefix="gw433-preview-fixture-")
        self.addCleanup(space.cleanup)
        self.root = Path(space.name).resolve()
        self.cache = self.root / "synthetic-cache"
        self.cache.mkdir(mode=0o700)
        self.patch(mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.cache), "XDG_CACHE_HOME": str(self.cache)}))
        self.patch(mock.patch.object(server, "_external_preview_parent", return_value=self.cache))
        self.patch(mock.patch.object(server, "_ensure_external_preview_timer"))

    def patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def source(self, name):
        path = self.root / (name + ".pdf")
        path.write_bytes(b"%PDF-1.4 synthetic test content")
        return path

    @staticmethod
    def prepare(path):
        snapshot, claim = server._prepare_external_open_copy(path, server._external_open_identity(path))
        server._finish_external_preview(snapshot, claim, True)
        return snapshot

    def test_midwrite_failure_never_installs_truncated_owner_marker(self):
        def interrupted_json(_meta, stream, **_kw):
            stream.write('{"format":"not-yet-complete')
            raise OSError("synthetic interrupted write")

        with mock.patch.object(server.json, "dump", side_effect=interrupted_json):
            with self.assertRaises(OSError):
                server._external_preview_root(create=True)
        self.assertEqual(list(self.cache.iterdir()), [])
        root, nonce = server._external_preview_root(create=True)
        self.assertEqual(server._external_preview_root(), (root, nonce))
        self.assertEqual([p.name for p in root.iterdir()], ["owner.json"])

    def test_owner_does_not_overwrite_a_marker_already_present(self):
        root, nonce = server._external_preview_root(create=True)
        marker = root / "owner.json"
        contents = marker.read_bytes()
        with self.assertRaises(FileExistsError):
            server._publish_external_preview_owner(marker, {"format": "not ours"})
        self.assertEqual(marker.read_bytes(), contents)
        self.assertEqual(server._external_preview_root(), (root, nonce))
        self.assertEqual([p.name for p in root.iterdir()], ["owner.json"])

    def test_unmarked_unknown_directory_and_existing_bad_marker_stay_unchanged(self):
        root, _ = server._external_preview_root(create=True)
        marker = root / "owner.json"
        marker.unlink()
        unknown = root / "keep.txt"
        unknown.write_bytes(b"unrelated fixture")
        original = self.source("report")
        with self.assertRaisesRegex(ValueError, root.name):
            self.prepare(original)
        self.assertFalse(marker.exists())
        self.assertEqual(unknown.read_bytes(), b"unrelated fixture")
        raw = b'{"old incomplete marker'
        marker.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, root.name):
            self.prepare(original)
        self.assertEqual(unknown.read_bytes(), b"unrelated fixture")
        self.assertEqual(marker.read_bytes(), raw)

    def test_overlapping_cold_opens_same_source_allocate_only_one_slot(self):
        original = self.source("same")
        started, release = threading.Event(), threading.Event()
        next_waiting = threading.Event()
        real_copy = server._copy_external_preview_bytes
        real_stat = server._external_open_identity

        def delayed(path, expected, target):
            started.set()
            if not release.wait(8):
                raise AssertionError("timed out in isolated file copy")
            return real_copy(path, expected, target)

        def second():
            expected = real_stat(original)
            next_waiting.set()
            snapshot, claim = server._prepare_external_open_copy(original, expected)
            server._finish_external_preview(snapshot, claim, True)
            return snapshot

        with mock.patch.object(server, "_copy_external_preview_bytes", side_effect=delayed) as writer, \
             ThreadPoolExecutor(max_workers=2) as threads:
            first = threads.submit(self.prepare, original)
            try:
                self.assertTrue(started.wait(4))
                other = threads.submit(second)
                self.assertTrue(next_waiting.wait(4))
                # Demand that both requests joined the same origin gate before allowing the copy.
                deadline = server.time.monotonic() + 4
                waiting = False
                while server.time.monotonic() < deadline:
                    with server._EXTERNAL_PREVIEW_LOCK:
                        waiting = any(users == 2 for _lock, users in server._EXTERNAL_PREVIEW_SOURCE_LOCKS.values())
                    if waiting:
                        break
                    threading.Event().wait(0.01)
                self.assertTrue(waiting)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5), other.result(timeout=5))
            self.assertEqual(writer.call_count, 1)
        root, nonce = server._external_preview_root()
        self.assertEqual(server._external_preview_inventory(root, nonce)[0], 1)
        self.assertFalse(server._EXTERNAL_PREVIEW_SOURCE_LOCKS)

    def test_unrelated_cold_and_cached_previews_do_not_wait_for_a_slow_cold_copy(self):
        slow, other, cached = (self.source(name) for name in ("slow", "other", "cached"))
        old_copy = self.prepare(cached)
        started, release = threading.Event(), threading.Event()
        real_copy = server._copy_external_preview_bytes

        def delayed(path, expected, target):
            if path == slow:
                started.set()
                if not release.wait(10):
                    raise AssertionError("timed out in isolated file copy")
            return real_copy(path, expected, target)

        with mock.patch.object(server, "_copy_external_preview_bytes", side_effect=delayed), \
             ThreadPoolExecutor(max_workers=3) as threads:
            waiting = threads.submit(self.prepare, slow)
            try:
                self.assertTrue(started.wait(4))
                warm = threads.submit(self.prepare, cached)
                cold = threads.submit(self.prepare, other)
                self.assertEqual(warm.result(timeout=4), old_copy)
                self.assertEqual(cold.result(timeout=4).read_bytes(), other.read_bytes())
                self.assertFalse(waiting.done())
            finally:
                release.set()
            self.assertEqual(waiting.result(timeout=4).read_bytes(), slow.read_bytes())

    def test_active_writer_is_kept_and_counted_even_past_ttl(self):
        one, two = self.source("reserved"), self.source("other-source")
        started, release = threading.Event(), threading.Event()
        real_copy = server._copy_external_preview_bytes

        def delayed(path, expected, target):
            started.set()
            if not release.wait(8):
                raise AssertionError("timed out in isolated file copy")
            return real_copy(path, expected, target)

        with mock.patch.object(server, "_copy_external_preview_bytes", side_effect=delayed), \
             mock.patch.object(server, "_EXTERNAL_PREVIEW_LIMIT", 1), \
             mock.patch.object(server, "_EXTERNAL_PREVIEW_SECONDS", -5), \
             ThreadPoolExecutor(max_workers=1) as threads:
            waiting = threads.submit(self.prepare, one)
            try:
                self.assertTrue(started.wait(4))
                server._recover_external_previews_on_startup()
                with self.assertRaises(ValueError):
                    self.prepare(two)
            finally:
                release.set()
            self.assertEqual(waiting.result(timeout=4).read_bytes(), one.read_bytes())
        self.assertFalse(server._EXTERNAL_PREVIEW_WRITING)

    def test_failed_cold_copy_releases_its_reservation(self):
        def broken(_source, _identity, part):
            part.write_bytes(b"synthetic interrupted copy")
            raise OSError("synthetic copy failure")

        with mock.patch.object(server, "_copy_external_preview_bytes", side_effect=broken):
            with self.assertRaises(OSError):
                self.prepare(self.source("failed"))
        root, nonce = server._external_preview_root()
        self.assertEqual(server._external_preview_inventory(root, nonce)[0], 0)
        self.assertFalse(server._EXTERNAL_PREVIEW_WRITING)
        self.assertFalse(server._EXTERNAL_PREVIEW_SOURCE_LOCKS)


if __name__ == "__main__":
    unittest.main()
