"""Isolated Windows test fixtures for 4.3.3 production data workflows."""
import json
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import server
import test_v43_audit_and_staging as fixtures


class TestGW433DataWorkflows(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.TestV43AuditAndStaging()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.root = self.fx.ws_root

    def test_scan_dedup_preserves_manual_tags_bytes_path_and_counts(self):
        prior_id, prior = self.fx._insert_doc("category/report.txt", b"unchanged synthetic document", category="category")
        tags = ["手动标签", "审核中", "source"]
        with server.db_conn() as conn:
            conn.execute("UPDATE documents SET tags_json=? WHERE id=?", (json.dumps(tags), prior_id))
            conn.commit()

        source = self.fx.tmp / "batch-input"
        leaf = source / "Source" / "会议来源"
        leaf.mkdir(parents=True)
        (leaf / "report.txt").write_bytes(prior.read_bytes())
        (leaf / "new.txt").write_bytes(b"new fixture")
        prior_inode = prior.stat().st_ino
        for expected in ((1,1),(0,2)):
            status,data = self.fx._req("POST","/api/docs/scan-local-dir",{
                "source_dir":str(source), "category":"category",
            })
            self.assertEqual(status,200)
            self.assertEqual((data["imported_count"],data["matched_count"]),expected)
            with server.db_conn() as conn:
                rows = {x["filename"]:x for x in conn.execute("SELECT id,filename,tags_json FROM documents")}
            self.assertEqual(rows["report.txt"]["id"],prior_id)
            self.assertEqual(json.loads(rows["report.txt"]["tags_json"]), tags+["会议来源"])
            self.assertEqual(json.loads(rows["new.txt"]["tags_json"]), ["Source","会议来源"])
            self.assertEqual(prior.stat().st_ino,prior_inode)
            self.assertEqual(prior.read_bytes(),b"unchanged synthetic document")

    def test_scan_index_error_rolls_back_new_file_and_tag_change(self):
        did, prior = self.fx._insert_doc("category/old.txt", b"known", category="category")
        with server.db_conn() as conn:
            conn.execute("UPDATE documents SET tags_json='[\"手动保留\"]' WHERE id=?", (did,))
            conn.commit()
        source = self.fx.tmp / "scan-input"
        leaf = source / "via-folder"
        leaf.mkdir(parents=True)
        (leaf/"old.txt").write_bytes(prior.read_bytes())
        (leaf/"z.txt").write_bytes(b"new")
        real = server._sync_fts_doc
        def fail(conn, rid):
            if rid != did:
                raise sqlite3.OperationalError("synthetic index failure")
            return real(conn, rid)
        with mock.patch.object(server, "_sync_fts_doc", side_effect=fail):
            status,_ = self.fx._req("POST","/api/docs/scan-local-dir",{"source_dir":str(source),"category":"category"})
        self.assertEqual(status,409)
        self.assertFalse((prior.parent/"z.txt").exists())
        with server.db_conn() as conn:
            rows=conn.execute("SELECT id,tags_json FROM documents").fetchall()
        self.assertEqual(len(rows),1)
        self.assertEqual(json.loads(rows[0]["tags_json"]),["手动保留"])
        self.assertTrue((leaf/"z.txt").exists())

    def test_ambiguous_or_unknown_union_type_never_relaxes_leaf_device(self):
        pack=self.root/"cat"/"case"
        pack.mkdir(parents=True)
        leaf=pack/"nested.txt"
        leaf.write_bytes(b"sample")
        real=Path.lstat
        def changed(path):
            st=real(path)
            if path==leaf:
                return SimpleNamespace(st_dev=st.st_dev+1, st_mode=st.st_mode, st_file_attributes=0)
            return st
        for values in (((self.root,"overlay"),(self.root,"ext4")),((self.root,"fuse.mergerfs"),)):
            with mock.patch.object(server, "_active_delete_mount_entries", return_value=values) as calls, \
                 mock.patch.object(Path, "lstat", changed):
                with self.assertRaises(server.ReadmeConflict):
                    server._validate_isolation_tree(pack)
            calls.assert_called_once_with()
        with mock.patch.object(server, "_active_delete_mount_entries",return_value=((self.root,"overlay"),)) as calls, \
             mock.patch.object(Path,"lstat",changed):
            server._validate_isolation_tree(pack)
        calls.assert_called_once_with()

    def test_recovery_does_not_adopt_unknown_even_with_identical_bytes(self):
        did, original = self.fx._insert_doc("category/receipt.txt", b"identical fixture", category="category")
        batch=server._IntakeBatch()
        batch.isolate(self.root, "category/receipt.txt")
        depot=batch._isolation_dir
        saved=next((depot/"items").glob("*/*.txt"))
        known=saved.with_name("separate-original")
        saved.rename(known)
        saved.write_bytes(known.read_bytes())
        self.assertNotEqual(saved.stat().st_ino,known.stat().st_ino)
        server.init_db()
        self.assertFalse(original.exists())
        self.assertTrue(saved.exists())
        self.assertTrue(known.exists())
        self.assertTrue(server.sync_filesystem(force=True).get("recovery_pending"))
        with server.db_conn() as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM documents WHERE id=?", (did,)).fetchone())


if __name__ == "__main__":
    unittest.main()
