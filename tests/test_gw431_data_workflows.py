import os
import sqlite3
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest import mock

import server
import test_v43_audit_and_staging as fixtures


class TestGW431DataWorkflows(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.TestV43AuditAndStaging()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.root = self.fx.ws_root
        self.request = self.fx._req

    def task(self):
        (self.root / "active" / "task-a").mkdir(parents=True)
        with server.db_conn() as db:
            tid = db.execute(
                "INSERT INTO tasks(title,category,status,folder_rel_path,created_at,updated_at)"
                "VALUES ('task-a','active','pending','active/task-a','2026-01-01','2026-01-01')"
            ).lastrowid
            db.commit()
        return tid, self.root / "active" / "task-a"

    def indexed(self, did):
        with server.db_conn() as db:
            return db.execute("SELECT * FROM documents WHERE id=?", (did,)).fetchone()

    def index_text(self, did, message):
        with server.db_conn() as db:
            db.execute("UPDATE documents SET extracted_text=? WHERE id=?", (message,did))
            db.commit()

    def test_scan_workspace_and_parent_exclude_recovery_and_keep_regular_sources(self):
        removed, original = self.fx._insert_doc("incoming/held.txt", b"held", category="incoming")
        status, receipt = self.request("DELETE", f"/api/docs/{removed}?delete_disk=1")
        self.assertEqual(status, 200)
        self.assertFalse(original.exists())
        depot = self.root / receipt["recovery_rel"]
        self.assertTrue(list(depot.rglob("held.txt")))
        (self.root / "incoming" / "visible.txt").write_bytes(b"keep")
        hidden = self.root / "incoming" / ".hidden" / "hidden.txt"
        hidden.parent.mkdir()
        hidden.write_bytes(b"not for import")
        for n, folder in enumerate((self.root, self.root.parent)):
            category = "selected-" + str(n)
            st, result = self.request("POST", "/api/docs/scan-local-dir", {"source_dir":str(folder),"category":category})
            self.assertEqual(st, 200)
            self.assertGreaterEqual(result["imported_count"], 1)
            with server.db_conn() as db:
                filenames = [r[0] for r in db.execute("SELECT filename FROM documents")]
            self.assertIn("visible.txt", filenames)
            self.assertNotIn("held.txt", filenames)
            self.assertNotIn("hidden.txt", filenames)
            self.assertFalse((self.root / category / "held.txt").exists())

    def test_equal_size_restored_mtime_repairs_only_identical_destination(self):
        tid, folder = self.task()
        did, source = self.fx._insert_doc("incoming/source.txt", b"old Alpha", category="incoming")
        old_stat = source.stat()
        self.index_text(did, "old Alpha")
        source.write_bytes(b"new Bravo")  # same length as prior
        os.utime(source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        self.assertEqual(source.stat().st_mtime_ns, old_stat.st_mtime_ns)
        status, body = self.request("POST", f"/api/tasks/{tid}/copy-doc", {"source_doc_id": did})
        self.assertEqual(status, 200)
        self.assertFalse(body["already_present"])
        cid = body["document"]["id"]
        self.assertEqual((folder/"source.txt").read_bytes(), b"new Bravo")
        self.assertIn("new Bravo", self.indexed(cid)["extracted_text"])
        self.assertEqual(self.indexed(cid)["content_hash"], server._file_content_sig(folder/"source.txt"))
        other_id, other = self.fx._insert_doc("unrelated/source.txt", b"old Alpha", category="unrelated")
        self.index_text(other_id, "other records unchanged")
        self.index_text(cid, "stale destination")
        status, body = self.request("POST", f"/api/tasks/{tid}/copy-doc", {"source_doc_id": did})
        self.assertEqual(status, 200)
        self.assertTrue(body["already_present"])
        self.assertEqual(body["document"]["id"], cid)
        self.assertIn("new Bravo", self.indexed(cid)["extracted_text"])
        self.assertEqual(self.indexed(did)["extracted_text"], "old Alpha")
        self.assertEqual(self.indexed(other_id)["extracted_text"], "other records unchanged")
        self.assertEqual(other.read_bytes(), b"old Alpha")
        self.assertEqual(len(list(folder.glob("*.txt"))),1)

    def test_short_internal_name_does_not_leak_into_media_label(self):
        tid, folder = self.task()
        did, original = self.fx._insert_doc("incoming/现场录音.mp3", b"synthetic media container", category="incoming")
        status, body = self.request("POST", f"/api/tasks/{tid}/copy-doc", {"source_doc_id": did})
        self.assertEqual(status, 200)
        self.assertEqual((folder/"现场录音.mp3").read_bytes(), original.read_bytes())
        self.assertIn("录音音频文件：现场录音", self.indexed(body["document"]["id"])["extracted_text"])

    def test_second_save_during_parse_conflicts_without_copy(self):
        tid, folder = self.task()
        did, source = self.fx._insert_doc("incoming/source.txt", b"version one", category="incoming")
        real = server.extract_document_text
        def save_again(snapshot):
            self.assertNotEqual(snapshot, source)
            source.write_bytes(b"new stamp version two")
            return real(snapshot)
        with mock.patch.object(server, "extract_document_text", side_effect=save_again):
            status, _ = self.request("POST",f"/api/tasks/{tid}/copy-doc",{"source_doc_id":did})
        self.assertEqual(status,409)
        self.assertFalse((folder/"source.txt").exists())
        self.assertEqual(source.read_bytes(),b"new stamp version two")

    def test_index_failure_rolls_back_only_new_copy(self):
        tid, folder = self.task()
        did, source = self.fx._insert_doc("incoming/source.txt", b"unchanged", category="incoming")
        with mock.patch.object(server, "_sync_fts_doc", side_effect=sqlite3.OperationalError("synthetic")):
            status, _ = self.request("POST",f"/api/tasks/{tid}/copy-doc",{"source_doc_id":did,"sub_folder":"draft"})
        self.assertEqual(status,409)
        self.assertFalse((folder/"draft").exists())
        self.assertEqual(source.read_bytes(),b"unchanged")
        with server.db_conn() as db:
            self.assertFalse(db.execute("SELECT 1 FROM documents WHERE task_id=?", (tid,)).fetchone())

    def test_mountinfo_unescapes_and_blocks_file_mount_even_with_same_device(self):
        with mock.patch.object(server,"Path",PurePosixPath):
            self.assertEqual(server._parse_linux_mount_points(
                "84 83 0:51 /orig /data/work\\040bench/held\\134things rw shared:5 - ext4 /dev/fixture rw\n"
            ),[PurePosixPath("/data/work bench/held\\things")])
            self.assertRaises(ValueError,server._parse_linux_mount_points,"bad line")
        folder=self.root/"cat"/"pack"
        folder.mkdir(parents=True)
        leaf=folder/"mounted.txt"
        leaf.touch()
        with mock.patch.object(server,"_active_delete_mount_entries",return_value=((leaf, "ext4"),)):
            with self.assertRaises(server.ReadmeConflict):
                server._validate_isolation_tree(folder)
            with self.assertRaises(server.ReadmeConflict):
                server._assert_isolation_mount_boundary(leaf,directory=False)
        with mock.patch.object(server,"_active_delete_mount_entries",return_value=((self.root, "ext4"),)):
            server._validate_isolation_tree(folder)

    def test_leaf_on_different_device_is_refused_without_real_mount(self):
        folder=self.root/"cat"/"pack"
        folder.mkdir(parents=True)
        leaf=folder/"different-device.txt"
        leaf.touch()
        real=Path.lstat
        def device(path):
            st=real(path)
            if path == leaf:
                return SimpleNamespace(st_dev=st.st_dev+1,st_mode=st.st_mode,st_file_attributes=0)
            return st
        with mock.patch.object(server, "_active_delete_mount_entries", return_value=()), \
             mock.patch.object(Path, "lstat", device):
            with self.assertRaises(server.ReadmeConflict):
                server._validate_isolation_tree(folder)

if __name__ == "__main__":
    unittest.main()
