"""HTTP / CLI intake tests. All workspace, request and document bytes are synthetic."""
import base64
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as app
import wb


class QuietHandler(app.WorkbenchHTTPRequestHandler):
    def log_message(self, *args):
        pass


class IntakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = app.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.worker = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.worker.join()
        cls.http.server_close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        data = self.base / "data"
        paths = patch.multiple(app, BASE_DIR=self.base, DATA_DIR=data, DB_PATH=data / "index.db",
                               CONFIG_PATH=data / "config.json", _CONFIG_CACHE=(0.0, None),
                               _WORKSPACE_BINDING=None, _FILE_STAT_SNAPSHOT={}, _LAST_SYNC_STATS={},
                               _STATIC_DIR_SNAP_CACHE={}, _LAST_SYNC_TIME=0.0, get_lan_ip=lambda: "127.0.0.1")
        paths.start()
        self.addCleanup(paths.stop)
        app.init_db()
        self.ws = app.get_workspace_root()
        self.assertEqual(self.ws, self.base / "workspace_files")

    def post(self, route, payload, status=200, content_type="application/json"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        c = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=10)
        try:
            c.request("POST", "/api/" + route, body, {"Content-Type": content_type})
            response = c.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, status, result)
            if status >= 400:
                self.assertTrue(result.get("error"))
            return result
        finally:
            c.close()

    def rows(self, table="documents"):
        with app.db_conn() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM " + table + " ORDER BY id")]

    @staticmethod
    def file(name, raw=b"sample"):
        return {"filename": name, "content_base64": "data:text/plain;base64," + base64.b64encode(raw).decode()}

    def test_oversize_or_broken_body_does_not_create_empty_archive(self):
        payload = {"title": "合成归档", "files": [self.file("附件.txt")]}
        with patch.object(app, "MAX_JSON_BODY_BYTES", 48):
            self.post("archives", payload, 413)
            self.post("docs/upload", payload, 413)
        self.post("archives", b'{"title":"abc","files":[', 400)
        self.assertEqual(self.rows("archives"), [])
        self.assertEqual(self.rows(), [])

    def test_multipart_complete_only_and_split_closing_boundary(self):
        archive = self.post("archives", {"title": "合成批次"})["archive"]
        route = f"archives/{archive['id']}/files"
        mime = "multipart/form-data; boundary=gw-test"
        header = b'--gw-test\r\nContent-Disposition: form-data; name="files"; filename="a.txt"\r\n\r\n'
        end = b"\r\n--gw-test--\r\n"
        with patch.object(app, "MAX_MULTIPART_BODY_BYTES", 48):
            self.post(route, header + b"abc" + end, 413, mime)
        self.post(route, header + b"fragment", 400, mime)
        self.assertEqual(self.rows(), [])
        # Last two '-' arrive in a separate read; don't trim a file's own trailing CRLF.
        data = b"x" * (65536 - len(header) - len(end) + 2) + b"\r\n"
        self.post(route, header + data + end, 200, mime)
        self.assertEqual((self.ws / self.rows()[0]["rel_path"]).read_bytes(), data)

    def test_formdata_retains_role_and_binary_body(self):
        task = self.post("tasks", {"title": "合成任务", "auto_ai": False})["task"]
        route = f"tasks/{task['id']}/files"
        mime = "multipart/form-data; boundary=gw-test"
        role = b'--gw-test\r\nContent-Disposition: form-data; name="doc_role"\r\n\r\nincoming\r\n'
        header = b'--gw-test\r\nContent-Disposition: form-data; name="files"; filename="a.txt"\r\n\r\n'
        data = b"here--gw-test\r\n--gw-test-near\r\nend\x00"
        payload = role + header + data + b"\r\n" + header.replace(b"a.txt", b"b.txt") + b"\r\n--gw-test--"
        self.post(route, payload, 200, mime)
        docs = self.rows()
        self.assertEqual([row["doc_role"] for row in docs], ["incoming", "incoming"])
        self.assertEqual([(self.ws / row["rel_path"]).read_bytes() for row in docs], [data, b""])

    def test_mixed_input_rejects_whole_batch_but_explicit_empty_is_valid(self):
        first = self.file("有效.txt")
        for bad in [{"filename": "缺失.txt"}, {"filename": "损坏.txt", "content_base64": "%%"},
                    {"local_source_path": str(self.base / "找不到.txt")}]:
            self.post("archives", {"title": "无效批次", "files": [first, bad]}, 400)
        self.assertEqual(self.rows("archives"), [])
        self.assertEqual(self.rows(), [])
        self.post("docs/upload", {"files": []}, 400)
        self.post("docs/upload", {"files": [self.file("空文件.txt", b"")]})
        self.assertEqual(self.rows()[0]["file_size"], 0)

    def test_cli_missing_file_is_not_dropped(self):
        valid = self.base / "有效.txt"
        valid.write_text("示例", encoding="utf-8")
        with patch.object(wb, "api_call", return_value={"ok": True}) as call:
            result = wb._do_add_archive("合成归档", file_paths=[str(valid), str(self.base / "缺失.txt")])
            self.assertFalse(result["ok"])
            self.assertIn("缺失.txt", result["error"])
            call.assert_not_called()

    def test_later_task_file_conflict_rolls_back_first_file_and_index(self):
        task = self.post("tasks", {"title": "案例", "auto_ai": False})["task"]
        path = self.ws / task["folder_rel_path"]
        old = path / "已有.txt"
        old.write_bytes(b"keep")
        receipt = path / "00_事项要求与进展.md"
        original = receipt.read_bytes()
        route = f"tasks/{task['id']}/files"
        batch = [self.file("一.txt"), dict(self.file("二.txt"), sub_folder="已有.txt")]
        self.post(route, {"files": batch}, 409)
        self.assertFalse((path / "一.txt").exists())
        self.assertEqual(self.rows(), [])
        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual(old.read_bytes(), b"keep")
        batch[1]["sub_folder"] = "新目录"
        self.post(route, {"files": batch})
        self.assertEqual(len(self.rows()), 2)

    def test_index_failure_preserves_existing_file_even_on_retry(self):
        before = self.post("docs/upload", {"files": [self.file("原稿.txt")]})["documents"][0]
        old = self.ws / before["rel_path"]
        old_ns = old.stat().st_mtime_ns
        import sqlite3
        files = [self.file("原稿.txt"), self.file("原稿.txt", b"changed")]
        with patch.object(app, "_sync_fts_doc", side_effect=[None, sqlite3.OperationalError("fixture")]):
            self.post("docs/upload", {"files": files}, 409)
        self.assertEqual(old.read_bytes(), b"sample")
        self.assertEqual(old.stat().st_mtime_ns, old_ns)
        self.assertFalse((old.parent / "原稿_2.txt").exists())
        self.post("sync", {})
        self.assertEqual([r["id"] for r in self.rows()], [before["id"]])
        self.post("docs/upload", {"files": files})
        self.assertEqual(len(self.rows()), 2)

    def test_failed_creation_does_not_leave_empty_bundle_or_ghost_after_sync(self):
        for route, table in [("archives", "archives"), ("records", "important_records"), ("tasks", "tasks")]:
            with self.subTest(route=route):
                payload = {"title": "故障样本", "auto_ai": False, "files": [self.file("文稿.txt")]}
                with patch.object(app, "_remember_readme", side_effect=OSError("fixture")):
                    self.post(route, payload, 409)
                self.assertFalse(any(self.ws.rglob("*故障样本*")))
                self.post("sync", {})
                self.assertEqual(self.rows(table), [])
                self.assertEqual(self.rows(), [])

    def test_failed_append_restores_existing_note_and_old_attachment(self):
        for route, key, note in [("archives", "archive", "00_存档说明与纪要.md"),
                                 ("records", "record", "00_重要事项内容.md"),
                                 ("tasks", "task", "00_事项要求与进展.md")]:
            with self.subTest(route=route):
                item = self.post(route, {"title": "已有内容", "auto_ai": False,
                                         "files": [self.file("原附件.txt")]})[key]
                directory = self.ws / item["folder_rel_path"]
                old = (directory / note).read_bytes()
                before = self.rows()
                with patch.object(app, "_remember_readme", side_effect=OSError("fixture")):
                    self.post(f"{route}/{item['id']}/files",
                              {"files": [self.file("新附件.txt")], "notes_append": "并行说明"}, 409)
                self.assertEqual((directory / note).read_bytes(), old)
                self.assertEqual((directory / "原附件.txt").read_bytes(), b"sample")
                self.assertFalse((directory / "新附件.txt").exists())
                self.assertEqual(self.rows(), before)

    def test_rollback_does_not_unlink_concurrent_local_edit(self):
        cat = app.DEFAULT_TASK_CATEGORY
        path = self.ws / cat / "回退.txt"
        def edit_then_fail(*args):
            path.write_bytes(b"local edit")
            raise OSError("fixture")
        with self.assertLogs(app.logger, level="ERROR"), patch.object(app, "_sync_fts_doc", side_effect=edit_then_fail):
            res = self.post("docs/upload", {"category": cat, "files": [self.file(path.name)]}, 409)
        self.assertIn("无法安全回退", res["error"])
        self.assertEqual(path.read_bytes(), b"local edit")
        self.assertEqual(self.rows(), [])

    def test_task_operation_concurrent_retry_replays_once_across_restart(self):
        from concurrent.futures import ThreadPoolExecutor

        data = {"operation_id": "fixture-concurrent-0001", "raw_notice_text": "合成通知",
                "files": [self.file("附件.txt")], "deadline": "2030-04-01"}
        with patch.object(app, "parse_incoming_content", return_value={"title": "合成通知"}) as parser:
            with ThreadPoolExecutor(max_workers=5) as pool:
                responses = list(pool.map(lambda _: self.post("tasks", data), range(5)))
            ids = [r["task"]["id"] for r in responses]
            self.assertEqual(ids, [ids[0]] * 5)
            self.assertEqual(parser.call_count, 1)
            app.init_db()
            retry = self.post("tasks", dict(reversed(list(data.items()))))
            self.assertEqual(retry["task"]["id"], ids[0])
            self.assertEqual(parser.call_count, 1)
        self.assertEqual(len(self.rows("tasks")), 1)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(list(self.ws.rglob("附件.txt"))), 1)
        with app.db_conn() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM task_create_receipts").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM schedules WHERE task_id=?", (ids[0],)).fetchone()[0], 1)

    def test_task_operation_not_reused_for_different_files_or_deleted_task(self):
        data = {"operation_id": "fixture-unique-0000001", "title": "只创建一次", "auto_ai": False,
                "files": [self.file("附件.txt")]}
        created = self.post("tasks", data)["task"]
        self.post("tasks", dict(data, title="不同内容"), 409)
        self.post("tasks", dict(data, files=[self.file("附件.txt", b"other")]), 409)
        self.post("tasks", dict(data, operation_id=""), 400)
        with app.db_conn() as conn:
            conn.execute("DELETE FROM tasks WHERE id=?", (created["id"],))
            conn.commit()
        self.post("tasks", data, 409)
        self.assertEqual(self.rows("tasks"), [])
        other = self.post("tasks", dict(data, operation_id="fixture-unique-0000002"))["task"]
        self.assertNotEqual(created["id"], other["id"])

    def test_failed_task_operation_can_retry_without_duplicate(self):
        data = {"operation_id": "fixture-failure-0000001", "title": "故障重试", "auto_ai": False,
                "files": [self.file("附件.txt")]}
        with patch.object(app, "_remember_readme", side_effect=OSError("fixture")):
            self.post("tasks", data, 409)
        self.assertEqual(self.rows("tasks"), [])
        with app.db_conn() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM task_create_receipts").fetchone()[0], 0)
        first = self.post("tasks", data)["task"]
        retry = self.post("tasks", data)["task"]
        self.assertEqual(first["id"], retry["id"])
        self.assertEqual(len(list(self.ws.rglob("附件.txt"))), 1)
