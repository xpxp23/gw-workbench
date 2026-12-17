import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import server
import test_v43_audit_and_staging as r3


class TestV430DataIntegrity(unittest.TestCase):
    def setUp(self):
        self.fx = r3.TestV43AuditAndStaging()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.root = self.fx.ws_root

    def task_with_doc(self, rel='alpha/task-a'):
        (self.root / rel).mkdir(parents=True)
        with server.db_conn() as conn:
            tid = conn.execute(
                "INSERT INTO tasks(title,category,status,folder_rel_path,created_at,updated_at) "
                "VALUES ('task-a','alpha','pending',?,'2026-01-01','2026-01-01')", (rel,),
            ).lastrowid
            conn.commit()
        did, path = self.fx._insert_doc(rel + '/a.txt', b'original attachment', 'alpha', task_id=tid)
        return tid, did, path

    def bundle_with_doc(self, kind):
        base = server.ARCHIVE_ROOT_DIRNAME if kind == 'archive' else server.RECORD_ROOT_DIRNAME
        rel = f'{base}/old/pack'
        (self.root / rel).mkdir(parents=True)
        with server.db_conn() as conn:
            if kind == 'archive':
                oid = conn.execute(
                    "INSERT INTO archives(title,category,archive_date,folder_rel_path,notes_md,created_at,updated_at) "
                    "VALUES ('pack','old','2026-01-01',?,'','2026-01-01','2026-01-01')", (rel,),
                ).lastrowid
                owner = {'archive_id': oid}
            else:
                oid = conn.execute(
                    "INSERT INTO important_records(title,category,content_md,folder_rel_path,created_at,updated_at) "
                    "VALUES ('pack','old','',?,'2026-01-01','2026-01-01')", (rel,),
                ).lastrowid
                owner = {'record_id': oid}
            conn.commit()
        did, path = self.fx._insert_doc(rel + '/a.txt', b'original attachment', 'old', **owner)
        return base, oid, did, path

    def indexed_doc(self, did):
        with server.db_conn() as conn:
            return tuple(conn.execute("SELECT category,rel_path FROM documents WHERE id=?", (did,)).fetchone())

    def test_batch_category_indexes_failure_restores_task_folder_and_docs(self):
        tid, did, path = self.task_with_doc()
        before = self.indexed_doc(did)
        with mock.patch.object(server, '_sync_fts_doc', side_effect=sqlite3.OperationalError('test failure')):
            status, response = self.fx._req('POST', '/api/docs/batch',
                                            {'action':'move_category','category':'beta','doc_ids':[did]})
        self.assertEqual(status, 409)
        self.assertEqual(response['code'], 'intake_write_failed')
        self.assertEqual(self.indexed_doc(did), before)
        self.assertEqual(path.read_bytes(), b'original attachment')
        self.assertFalse((self.root / 'beta').exists())
        # Success through the same endpoint must really move the folder and update all links.
        status, _ = self.fx._req('POST','/api/docs/batch',
                                 {'action':'move_category','category':'beta','doc_ids':[did]})
        self.assertEqual(status, 200)
        self.assertEqual(self.indexed_doc(did), ('beta','beta/task-a/a.txt'))
        self.assertEqual((self.root/'beta/task-a/a.txt').read_bytes(), b'original attachment')

    def test_batch_subfolder_fails_without_leaving_half_moved_or_a_new_dir(self):
        tid, did, path = self.task_with_doc()
        did2, path2 = self.fx._insert_doc('alpha/task-a/b.txt', b'second', 'alpha', task_id=tid)
        actual, calls = server._move_category_entry, []
        def fail_second(src, dst):
            calls.append((src, dst))
            if len(calls)==2:
                raise PermissionError('test second file busy')
            return actual(src,dst)
        with mock.patch.object(server, '_move_category_entry', side_effect=fail_second):
            status, _ = self.fx._req('POST','/api/docs/batch',
                                     {'action':'move_to_folder','sub_folder':'draft','doc_ids':[did,did2]})
        self.assertEqual(status, 409)
        self.assertEqual(self.indexed_doc(did), ('alpha','alpha/task-a/a.txt'))
        self.assertEqual(path.read_bytes(), b'original attachment')
        self.assertEqual(path2.read_bytes(), b'second')
        self.assertFalse((path.parent/'draft').exists())

    def test_single_rename_rollback_restores_folder_and_ancillary_metadata(self):
        tid, did, path = self.task_with_doc('alpha/task-a/draft')
        # The task owns the parent; the doc is in a preexisting child directory.
        with server.db_conn() as conn:
            conn.execute("UPDATE tasks SET folder_rel_path = 'alpha/task-a' WHERE id=?", (tid,))
            conn.execute("UPDATE documents SET sub_folder='draft' WHERE id=?", (did,))
            conn.commit()
        with mock.patch.object(server, '_sync_fts_doc', side_effect=sqlite3.OperationalError('test failure')):
            status, _ = self.fx._req('PUT',f'/api/tasks/{tid}/folders',{'old_name':'draft','new_name':'renamed'})
        self.assertEqual(status, 409)
        self.assertTrue(path.is_file())
        self.assertFalse((path.parent.parent/'renamed').exists())
        self.assertEqual(self.indexed_doc(did), ('alpha','alpha/task-a/draft/a.txt'))

    def test_parent_based_unified_rename_fixes_legacy_misclassified_attachments(self):
        bundles = [self.bundle_with_doc(k) for k in ('archive','record')]
        with server.db_conn() as conn:
            conn.executemany("UPDATE documents SET category='other' WHERE id=?", [(x[2],) for x in bundles])
            conn.commit()
        status, _ = self.fx._req('PUT','/api/categories',
                                 {'scope':'library_unified','old_name':'old','new_name':'new'})
        self.assertEqual(status, 200)
        for base, oid, did, original in bundles:
            self.assertFalse(original.exists())
            self.assertEqual(self.indexed_doc(did), ('new',f'{base}/new/pack/a.txt'))
            self.assertEqual((self.root/f'{base}/new/pack/a.txt').read_bytes(), b'original attachment')
            status, _ = self.fx._req('PUT',f'/api/docs/{did}',{'category':'other'})
            self.assertEqual(status, 409)
            self.assertEqual(self.indexed_doc(did), ('new',f'{base}/new/pack/a.txt'))

    def test_startup_repairs_only_verified_stale_index(self):
        base, oid, did, filepath = self.bundle_with_doc('archive')
        actual = self.root/f'{base}/new/pack'
        actual.parent.mkdir()
        filepath.parent.rename(actual)
        fake_id, _ = self.fx._insert_doc(f'{base}/old/pack/wrong.txt', b'old fingerprint','old',archive_id=oid)
        (self.root/f'{base}/old/pack/wrong.txt').unlink()
        (actual/'wrong.txt').write_bytes(b'different contents')
        with server.db_conn() as conn:
            conn.execute("UPDATE archives SET category='new',folder_rel_path=? WHERE id=?",
                         (f'{base}/new/pack',oid))
            conn.commit()
        server.init_db()
        self.assertEqual(self.indexed_doc(did), ('new',f'{base}/new/pack/a.txt'))
        self.assertEqual(self.indexed_doc(fake_id), ('old',f'{base}/old/pack/wrong.txt'))
        self.assertEqual((actual/'wrong.txt').read_bytes(), b'different contents')

    def test_unified_delete_restores_both_empty_dirs_and_markers_after_failure(self):
        left = self.root/server.ARCHIVE_ROOT_DIRNAME/'empty'
        right = self.root/server.RECORD_ROOT_DIRNAME/'empty'
        for p in (left,right):
            p.mkdir()
        # First side historically could have no placeholder.
        (right/'.gitkeep').touch()
        actual = Path.rmdir
        def fail_record(p):
            if p==right:
                raise PermissionError('test folder locked')
            actual(p)
        with mock.patch.object(Path,'rmdir',fail_record):
            status,_ = self.fx._req('DELETE','/api/categories?scope=library_unified&name=empty')
        self.assertEqual(status,409)
        self.assertTrue(left.is_dir())
        self.assertTrue((right/'.gitkeep').is_file())
        (right/'never_delete.txt').write_bytes(b'untouched')
        status,_=self.fx._req('DELETE','/api/categories?scope=library_unified&name=empty')
        self.assertEqual(status,409)
        self.assertTrue(left.is_dir())
        self.assertEqual((right/'never_delete.txt').read_bytes(),b'untouched')

    def test_single_attachment_rename_rollback_preserves_path(self):
        tid, did, path = self.task_with_doc()
        with mock.patch.object(server,'_sync_fts_doc',side_effect=sqlite3.OperationalError('test failure')):
            status,_=self.fx._req('PUT',f'/api/docs/{did}',{'filename':'renamed.txt'})
        self.assertEqual(status,409)
        self.assertEqual(self.indexed_doc(did), ('alpha','alpha/task-a/a.txt'))
        self.assertEqual(path.read_bytes(), b'original attachment')
        self.assertFalse((path.parent/'renamed.txt').exists())


if __name__ == '__main__':
    unittest.main()
