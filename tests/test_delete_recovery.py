import errno
import json
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import server
import test_v43_audit_and_staging as existing


class TestRecoverableDelete(unittest.TestCase):
    def setUp(self):
        self.fixture = existing.TestV43AuditAndStaging()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.root = self.fixture.ws_root
        self._req = self.fixture._req

    def insert(self, relative="category/sample.txt", **owners):
        return self.fixture._insert_doc(relative, b"synthetic original", category="category", **owners)

    def listing(self):
        with server.db_conn() as db:
            return [row["rel_path"] for row in db.execute("SELECT rel_path FROM documents ORDER BY rel_path")]

    def receipt(self, data):
        self.assertRegex(data["recovery_id"], "^[0-9a-f]{32}$")
        p = self.root / data["recovery_rel"]
        self.assertEqual(p.parent.name, server._DELETION_RECOVERY_DIR)
        self.assertEqual(p.name, data["recovery_id"])
        rows = [json.loads(line) for line in (p / "manifest.jsonl").read_text("utf-8").splitlines()]
        self.assertEqual(data["recovery_count"], len(rows))
        return p, rows

    def test_batch_failure_returns_409_and_preserves_all_originals_and_index(self):
        d1, f1 = self.insert()
        d2, f2 = self.insert("category/other.txt")
        original = self.listing()
        remove = server._delete_fts_doc
        def broken(conn, did):
            if did == d2:
                raise sqlite3.OperationalError("synthetic failing second index write")
            return remove(conn, did)
        with mock.patch.object(server, "_delete_fts_doc", side_effect=broken):
            status, res = self._req("POST", "/api/docs/batch", {
                "doc_ids": [d1,d2], "action": "delete", "delete_disk": True,
            })
        self.assertEqual(status, 409)
        self.assertNotIn("recovery_id", res)
        self.assertEqual(self.listing(), original)
        for p in (f1,f2):
            self.assertEqual(p.read_bytes(), b"synthetic original")
        self.assertFalse(list((self.root/server._DELETION_RECOVERY_DIR).iterdir()))

    def test_batch_success_records_files_and_sync_cannot_reimport_recovery(self):
        d1, f1 = self.insert()
        d2, f2 = self.insert("category/other.txt")
        status, res = self._req("POST", "/api/docs/batch", {
            "doc_ids": [d1,d2], "action": "delete", "delete_disk": True,
        })
        self.assertEqual(status, 200)
        rec, rows = self.receipt(res)
        self.assertFalse(f1.exists())
        self.assertFalse(f2.exists())
        self.assertEqual(self.listing(), [])
        for rec_row in rows:
            self.assertEqual((rec / rec_row["stored_rel"]).read_bytes(), b"synthetic original")
        server.sync_filesystem(force=True)
        self.assertEqual(self.listing(), [])
        status, _ = self._req("POST", "/api/docs/scan-local-dir", {"source_dir":str(rec)})
        self.assertEqual(status, 409)
        status, _ = self._req("POST", "/api/local/open",
                              {"rel_path": (rec/rows[0]["stored_rel"]).relative_to(self.root).as_posix(), "type": "file"})
        self.assertEqual(status, 404)
        server.init_db()
        self.assertFalse(f1.exists(), "startup mistakenly restored a committed batch")
        self.assertTrue(rec.is_dir())

    def test_backup_and_restore_preserve_committed_isolation_receipt(self):
        import gw_backup
        did, _ = self.insert()
        status,data=self._req("DELETE",f"/api/docs/{did}?delete_disk=1")
        self.assertEqual(status,200)
        original, rows=self.receipt(data)
        backup=self.fixture.tmp/"offline-backup"
        restored=self.fixture.tmp/"offline-restored"
        gw_backup.create(self.fixture.tmp, backup)
        gw_backup.restore(backup, restored)
        copy=restored/"workspace_files"/data["recovery_rel"]
        self.assertEqual((copy/"manifest.jsonl").read_bytes(), (original/"manifest.jsonl").read_bytes())
        self.assertEqual((copy/rows[0]["stored_rel"]).read_bytes(), b"synthetic original")

    def test_single_file_cross_device_is_refused_without_copy_or_delete(self):
        did, original = self.insert()
        real = Path.rename
        def fail(src, dst):
            if src == original:
                raise OSError(errno.EXDEV, "synthetic different filesystem")
            return real(src, dst)
        with mock.patch.object(Path, "rename", fail):
            status, res = self._req("DELETE", f"/api/docs/{did}?delete_disk=1")
        self.assertEqual(status, 409)
        self.assertNotIn("recovery_rel", res)
        self.assertEqual(original.read_bytes(), b"synthetic original")
        self.assertEqual(self.listing(), ["category/sample.txt"])

    def test_missing_hard_delete_does_not_silently_remove_index(self):
        did, original = self.insert()
        original.unlink()
        status, _ = self._req("DELETE", f"/api/docs/{did}?delete_disk=1")
        self.assertEqual(status, 409)
        self.assertEqual(self.listing(), ["category/sample.txt"])

    def test_restart_restores_uncommitted_data_but_never_overwrites_new_file(self):
        d1, f1 = self.insert()
        incomplete = server._IntakeBatch()
        incomplete.isolate(self.root, "category/sample.txt")
        self.assertFalse(f1.exists())
        self.assertIsNotNone(incomplete._isolation_dir)
        server.init_db()
        self.assertEqual(f1.read_bytes(), b"synthetic original")
        self.assertFalse(incomplete._isolation_dir.exists())
        incomplete = server._IntakeBatch()
        incomplete.isolate(self.root, "category/sample.txt")
        f1.write_bytes(b"written later")
        server.init_db()
        self.assertEqual(f1.read_bytes(), b"written later")
        files = list((incomplete._isolation_dir / "items").glob("*/*.txt"))
        self.assertEqual(len(files),1)
        self.assertEqual(files[0].read_bytes(), b"synthetic original")
        self.assertTrue(server.sync_filesystem(force=True).get("recovery_pending"))
        st, _ = self._req("POST", "/api/sync")
        self.assertEqual(st, 409)


    def task(self):
        category = "category/task-a"
        (self.root/category).mkdir(parents=True)
        with server.db_conn() as db:
            tid = db.execute(
                "INSERT INTO tasks(title, category,status,folder_rel_path,created_at,updated_at) "
                "VALUES ('task-a','category','pending',?,'2026-01-01','2026-01-01')", (category,),
            ).lastrowid
            db.commit()
        return tid, category

    def test_task_folder_failure_and_single_success(self):
        tid, category = self.task()
        _, path = self.insert(category + "/unparsed.txt", task_id=tid)
        standalone = self.root/category/"another-referenced-by-no-row.md"
        standalone.write_bytes(b"external attachment not yet indexed")
        with mock.patch.object(server, "_delete_fts_doc", side_effect=sqlite3.OperationalError("index write")):
            status, _ = self._req("POST", "/api/tasks/batch", {
                "action":"delete", "task_ids":[tid], "delete_disk":True,
            })
        self.assertEqual(status, 409)
        self.assertTrue(path.is_file())
        self.assertTrue(standalone.is_file())
        status, res = self._req("DELETE", f"/api/tasks/{tid}?delete_disk=1")
        self.assertEqual(status, 200)
        rec, rows = self.receipt(res)
        self.assertEqual(rows[0]["original_rel"], category)
        self.assertEqual((rec/rows[0]["stored_rel"]/standalone.name).read_bytes(), b"external attachment not yet indexed")
        self.assertFalse(path.parent.exists())

    def test_archive_and_record_delete_hold_entire_document_bundle(self):
        for scope, field, folder in [("archives","archive_id",server.ARCHIVE_ROOT_DIRNAME),
                                    ("records","record_id",server.RECORD_ROOT_DIRNAME)]:
            relative = f"{folder}/category/pack-a"
            with server.db_conn() as db:
                if scope == "archives":
                    item_id=db.execute(
                        "INSERT INTO archives(title,category,archive_date,folder_rel_path,notes_md,created_at,updated_at) "
                        "VALUES ('pack-a','category','2026-01-01',?,'','2026-01-01','2026-01-01')", (relative,),
                    ).lastrowid
                else:
                    item_id=db.execute(
                        "INSERT INTO important_records(title,category,content_md,folder_rel_path,created_at,updated_at) "
                        "VALUES ('pack-a','category','',?,'2026-01-01','2026-01-01')", (relative,),
                    ).lastrowid
                db.commit()
            _, f=self.insert(relative + "/a.txt", **{field:item_id})
            with mock.patch.object(server, "_delete_fts_doc", side_effect=sqlite3.OperationalError("index write")):
                status,_=self._req("DELETE",f"/api/{scope}/{item_id}?delete_disk=1")
                self.assertEqual(status,409)
                self.assertTrue(f.exists())
            status,res=self._req("DELETE",f"/api/{scope}/{item_id}?delete_disk=1")
            self.assertEqual(status,200)
            receipt,rows=self.receipt(res)
            self.assertEqual((receipt/rows[0]["stored_rel"]/f.name).read_bytes(), b"synthetic original")
            self.assertFalse(f.parent.exists())

    def test_subfolder_failure_restores_notes_and_files(self):
        tid, category = self.task()
        d,p=self.insert(category + "/draft/a.txt",task_id=tid)
        p.with_name("outside-index.txt").write_bytes(b"extra")
        with mock.patch.object(server, "write_task_readme_file", side_effect=sqlite3.OperationalError("note update")):
            status, _=self._req("DELETE",f"/api/tasks/{tid}/folders",{"name":"draft","delete_files":True})
        self.assertEqual(status,409)
        self.assertEqual(p.read_bytes(), b"synthetic original")
        self.assertEqual(p.with_name("outside-index.txt").read_bytes(),b"extra")
        status,r=self._req("DELETE",f"/api/tasks/{tid}/folders",{"name":"draft","delete_files":True})
        self.assertEqual(status,200)
        receipt, rows=self.receipt(r)
        self.assertEqual((receipt/rows[0]["stored_rel"]/p.name).read_bytes(), b"synthetic original")
        self.assertFalse(p.parent.exists())


if __name__ == '__main__':
    unittest.main()
