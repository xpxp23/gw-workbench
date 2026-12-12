"""Only temporary, synthetic data; no model or native app required."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import server


class BatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        data = root / "data"
        paths = patch.multiple(server, BASE_DIR=root, DATA_DIR=data, DB_PATH=data / "db.sqlite",
                               CONFIG_PATH=data / "config.json", _CONFIG_CACHE=(0.0, None),
                               _WORKSPACE_BINDING=None, _FILE_STAT_SNAPSHOT={}, _LAST_SYNC_STATS={},
                               _STATIC_DIR_SNAP_CACHE={}, get_lan_ip=lambda: "127.0.0.1")
        paths.start()
        self.addCleanup(paths.stop)
        self.ws = root / "workspace"
        server.save_config({**server.DEFAULT_CONFIG, "workspace_root": str(self.ws),
                            "prefix_archived_folder": True, "ai_api_base": ""})
        server.init_db()
        for status in ("pending", "in_progress", "archived"):
            server.create_task_record({"title": "案例-" + status, "status": status, "auto_ai": False,
                                       "files": [{"filename": "合成.txt", "raw_bytes": b"test"}]})
        with server.db_conn() as c:
            for owner, status in [(1, "pending"), (1, "done"), (2, "pending")]:
                server.create_schedule(c, {"title": "仅测试", "task_id": owner, "status": status,
                                           "start_date": "2028-12-23", "all_day": True})
            c.commit()

    def api(self, action, ids=None, code=200, can_edit=True, **extra):
        h = object.__new__(server.WorkbenchHTTPRequestHandler)
        h.headers = {}
        h._check_auth = lambda: (True, can_edit)
        h._is_localhost = lambda: can_edit
        h._is_multipart_request = lambda: False
        h._read_json_body = lambda: {"action": action, "task_ids": ids, **extra}
        results = []
        h._send_json = lambda result, status=200, **kw: results.append((status, result))
        h._run_workspace_api(h.handle_api_post, "/api/tasks/batch")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], code, results)
        return results[0][1]

    def rows(self, table, fields):
        with server.db_conn() as c:
            return [tuple(x) for x in c.execute("SELECT " + fields + " FROM " + table + " ORDER BY id")]

    def snapshot(self):
        return (self.rows("tasks", "id,status,completed_at,folder_rel_path"),
                self.rows("schedules", "id,status,auto_completed_by_task"),
                self.rows("documents", "id,rel_path"),
                {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*.txt")})

    def test_exact_undo_including_linked_schedules_and_prefix(self):
        before = self.snapshot()
        result = self.api("archive", [1, 2, 1, 3])
        self.assertEqual((result["updated_count"], result["skipped_count"]), (2, 1))
        self.assertIn("[已办]_", self.snapshot()[0][0][3])
        self.assertEqual(self.snapshot()[1], [(1, "done", 1), (2, "done", 0), (3, "done", 1)])
        self.assertEqual(self.api("archive", [1])["updated_count"], 0)
        self.api("collapse_page", [1], is_collapsed=True)
        server.init_db()  # receipt survives re-opening the same workspace
        self.api("undo_archive", undo_token=result["undo_token"])
        self.assertEqual(self.snapshot(), before)
        self.api("undo_archive", undo_token=result["undo_token"], code=409)

    def test_cancel_stale_scope_and_no_partial_writes(self):
        before = self.snapshot()
        wrong = [{"id": 1, "title": "旧标题", "status": "pending"}]
        for action in ("archive", "delete", "pin", "reopen", "set_priority", "move_category"):
            self.api(action, [1], code=409, expected_tasks=wrong, delete_disk=True)
        self.api("archive", [1, 99], code=409)
        self.api("archive", [1], code=403, can_edit=False)
        self.assertEqual(self.snapshot(), before)

    def test_later_manual_schedule_edit_invalidates_entire_undo(self):
        token = self.api("archive", [1, 2])["undo_token"]
        with server.db_conn() as c:
            c.execute("UPDATE schedules SET title='另一个窗口' WHERE id=3")
            c.commit()
        before = self.snapshot()
        self.api("undo_archive", undo_token=token, code=409)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.rows("schedules", "title")[2][0], "另一个窗口")

    def test_unaffected_manual_schedule_or_other_task_does_not_expire_receipt(self):
        token = self.api("archive", [1])["undo_token"]
        with server.db_conn() as c:
            c.execute("UPDATE schedules SET title='人工办结改名' WHERE id=2")
            c.execute("UPDATE tasks SET title='其他事项' WHERE id=2")
            c.commit()
        self.api("undo_archive", undo_token=token)
        self.assertEqual(self.rows("schedules", "title,status")[1], ("人工办结改名", "done"))
        self.assertEqual(self.rows("tasks", "title")[1][0], "其他事项")

    def test_second_archive_or_same_second_task_edits_are_not_reverted(self):
        token = self.api("archive", [1, 2])["undo_token"]
        self.api("reopen", [2])
        second = self.api("archive", [2])["undo_token"]
        self.api("undo_archive", code=409, undo_token=token)
        with server.db_conn() as c:
            c.execute("UPDATE tasks SET summary='后续修改' WHERE id=2")
            c.commit()
        self.api("undo_archive", code=409, undo_token=second)
        self.assertEqual(self.rows("tasks", "summary,status")[1], ("后续修改", "archived"))

    def test_rollback_of_later_write_failure_covers_directories_and_notes(self):
        before = self.snapshot()
        notes = {p: p.read_bytes() for p in self.ws.rglob("*.md")}
        write = server.write_task_readme_file

        def fail(conn, tid, batch):
            if tid == 2:
                raise sqlite3.OperationalError("injected")
            return write(conn, tid, batch)

        with patch.object(server, "write_task_readme_file", side_effect=fail):
            self.api("archive", [1, 2], code=409)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual({p: p.read_bytes() for p in self.ws.rglob("*.md")}, notes)
        with server.db_conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM task_archive_undo").fetchone()[0], 0)

    def test_conflict_does_not_delete_undo_receipt_or_override_local_edits(self):
        original = self.ws / self.snapshot()[0][1][3]
        token = self.api("archive", [1, 2])["undo_token"]
        archived = self.snapshot()
        original.mkdir()
        self.api("undo_archive", undo_token=token, code=409)
        self.assertEqual(self.snapshot(), archived)
        original.rmdir()
        note = self.ws / archived[0][0][3] / "00_事项要求与进展.md"
        original_text = note.read_bytes()
        note.write_bytes(b"local changes")
        self.api("undo_archive", undo_token=token, code=409)
        self.assertEqual(note.read_bytes(), b"local changes")
        note.write_bytes(original_text)
        self.api("undo_archive", undo_token=token)
        self.assertEqual(self.rows("tasks", "status")[:2], [("pending",), ("in_progress",)])
