"""Standard-library HTTP regressions; the original workspace is not opened."""
import io
import json
import threading
import unittest
import zipfile
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import server
from gw_downloads import ZipNames


class DownloadIntegrity(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="gw-export-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        data = self.root / "data"
        self.sandbox = patch.multiple(server, DATA_DIR=data, DB_PATH=data / "test.sqlite",
                                      CONFIG_PATH=data / "config.json", BASE_DIR=self.root,
                                      _CONFIG_CACHE=(0.0, None), _WORKSPACE_BINDING=None)
        self.sandbox.start()
        self.addCleanup(self.sandbox.stop)
        server.save_config({**server.DEFAULT_CONFIG, "workspace_root": "workspace_files",
                            "ai_api_key": "", "ai_api_base": ""})
        server.init_db()
        self.workspace = server.get_workspace_root()
        self.http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.WorkbenchHTTPRequestHandler)
        thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.http.shutdown)
        self.base = f"http://127.0.0.1:{self.http.server_address[1]}"
        self.client = build_opener(ProxyHandler({}))

    def get(self, path, headers=None):
        with self.client.open(Request(self.base + path, headers=headers or {}), timeout=5) as r:
            return r.status, dict(r.headers), r.read()

    def add_doc(self, rel, data, category="同类"):
        fp = self.workspace / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(data)
        with server.db_conn() as db:
            cur = db.execute(
                "INSERT INTO documents(filename,rel_path,category,created_at,updated_at) VALUES(?,?,?,datetime('now'),datetime('now'))",
                (fp.name, rel, category),
            )
            db.commit()
            return cur.lastrowid, fp

    def test_same_name_batch_download_keeps_both_sources(self):
        a, _ = self.add_doc("测试一/工作清单.txt", b"first original")
        b, second = self.add_doc("测试二/工作清单.txt", b"second original")
        _, _, body = self.get(f"/api/docs/batch-zip?ids={a},{b},{a}")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertEqual(len({n.casefold() for n in archive.namelist()}), 2)
            self.assertEqual({archive.read(n) for n in archive.namelist()}, {b"first original", b"second original"})
            self.assertIsNone(archive.testzip())
        second.unlink()
        with self.assertRaises(HTTPError) as exc:
            self.get(f"/api/docs/batch-zip?ids={a},{b}")
        self.assertEqual(exc.exception.code, 409)
        self.assertIn("未生成不完整", json.load(exc.exception)["error"])

    def test_case_folded_folders_and_names_stay_distinct(self):
        n = ZipNames(server.sanitize_filename)
        names = [n.member(parts) for parts in [
            ("Materials", "note.txt"), ("materials", "NOTE.txt"), ("Materials", "note.txt")]]
        self.assertEqual(len({x.casefold() for x in names}), 3)
        self.assertEqual(names[0].split("/")[0], names[2].split("/")[0])
        self.assertNotEqual(names[0].split("/")[0].casefold(), names[1].split("/")[0].casefold())

    def test_get_zip_never_rewrites_or_regenerates_local_notes(self):
        task = server.create_task_record({"title":"合成导出任务", "auto_ai":False})
        folder = self.workspace / task["folder_rel_path"] if task.get("folder_rel_path") else Path(task["folder_abs_path"])
        source = folder / "原材料.txt"
        source.write_text("仅合成数据", encoding="utf-8")
        readme = folder / "00_事项要求与进展.md"
        old = "用户刚保存的本地说明\n".encode("utf-8")
        readme.write_bytes(old)
        stamp = readme.stat().st_mtime_ns
        before = json.loads(self.get("/api/state-hash")[2])["hash"]
        _, _, body = self.get(f"/api/tasks/{task['id']}/zip")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertEqual(archive.read(readme.name), old)
        self.assertEqual((readme.read_bytes(), readme.stat().st_mtime_ns), (old, stamp))
        self.assertEqual(json.loads(self.get("/api/state-hash")[2])["hash"], before)
        readme.unlink()
        self.get(f"/api/tasks/{task['id']}/zip")
        self.assertFalse(readme.exists())

    def test_archive_download_preserves_an_external_note_and_nested_original(self):
        archive = server.create_archive_record({"title":"合成归档包", "notes_md":"数据库内说明"})
        with server.db_conn() as db:
            found = db.execute("SELECT folder_rel_path FROM archives WHERE id=?", (archive["id"],)).fetchone()[0]
        base = self.workspace / found
        (base / "子文件夹").mkdir()
        original = b"archived synthetic reference"
        (base / "子文件夹" / "演示资料.txt").write_bytes(original)
        filename = "00_存档说明与纪要.md"
        edited = "本地尚未入库的说明".encode("utf-8")
        (base / filename).write_bytes(edited)
        stamp = (base / filename).stat().st_mtime_ns
        _, _, data = self.get(f"/api/archives/{archive['id']}/zip")
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            self.assertEqual(bundle.read(filename), edited)
            self.assertEqual(bundle.read("子文件夹/演示资料.txt"), original)
        self.assertEqual((base / filename).stat().st_mtime_ns, stamp)

    def test_media_ranges_agree_with_requested_and_current_representation(self):
        payload = bytes(range(256)) * 21000
        doc_id, _ = self.add_doc("听读/合成音频.mp3", payload)
        endpoint = f"/api/media/{doc_id}"
        status, headers, body = self.get(endpoint, {"Range":"bytes=-15"})
        self.assertEqual(status, 206)
        self.assertEqual(body, payload[-15:])
        self.assertEqual(headers["Content-Length"], "15")
        self.assertEqual(headers["Content-Range"], f"bytes {len(payload)-15}-{len(payload)-1}/{len(payload)}")
        status, headers, body = self.get(endpoint, {"Range":"bytes=256-"})
        self.assertEqual(status, 206)
        self.assertEqual(body, payload[256:])
        self.assertEqual(int(headers["Content-Length"]), len(payload)-256)
        with self.assertRaises(HTTPError) as exc:
            self.get(endpoint, {"Range": f"bytes={len(payload)}-"})
        self.assertEqual(exc.exception.code, 416)
        self.assertEqual(exc.exception.headers["Content-Range"], f"bytes */{len(payload)}")
        self.assertEqual(self.get(endpoint, {"Range":"bytes=4-8","If-Range":'"previous-version"'})[2], payload)

    def test_digest_cache_invalidates_same_second_writes_and_day_changes(self):
        task = server.create_task_record({"title":"测试旧任务", "deadline":"2026-12-20", "auto_ai":False})
        class FakeDate(date):
            day = 20
            @classmethod
            def today(cls):
                return date(2026, 12, cls.day)
        with patch.object(server, "date", FakeDate):
            path = "/api/tasks/digest?format=text&status=all"
            _, headers, body = self.get(path)
            tag = headers["ETag"]
            self.assertIn("测试旧任务", body.decode())
            with self.assertRaises(HTTPError) as exc:
                self.get(path, {"If-None-Match": '"an-earlier-version", '+tag})
            self.assertEqual(exc.exception.code, 304)
            with server.db_conn() as db:
                # Force the same legacy updated_at value while performing a normal content change.
                db.execute("UPDATE tasks SET title=? WHERE id=?", ("测试新任务", task["id"]))
                db.commit()
            _, headers, body = self.get(path, {"If-None-Match":tag})
            self.assertIn("测试新任务", body.decode())
            self.assertNotEqual(headers["ETag"], tag)
            FakeDate.day += 1
            _, tomorrow_headers, tomorrow = self.get(path, {"If-None-Match":headers["ETag"]})
            self.assertNotEqual(tomorrow_headers["ETag"], headers["ETag"])
            self.assertNotEqual(tomorrow, body)
            _, body_headers, json_body = self.get("/api/tasks/digest?status=all")
            self.assertEqual(json.loads(json_body)["etag"], body_headers["ETag"])
            self.assertIn("private", body_headers["Cache-Control"])

    def test_windowed_schedule_digest_invalidates_same_second_title_change(self):
        from schedule_store import create_schedule
        with server.db_conn() as db:
            row = create_schedule(db, {"title":"当前合成日程", "start_date":date.today().isoformat()})
            db.commit()
        path = "/api/schedules/digest?format=text&range=today"
        _, headers, body = self.get(path)
        self.assertIn("当前合成日程", body.decode())
        with server.db_conn() as db:
            db.execute("UPDATE schedules SET title=? WHERE id=?", ("更正合成日程", row["id"]))
            db.commit()
        _, changed_headers, changed = self.get(path, {"If-None-Match":headers["ETag"]})
        self.assertNotEqual(changed_headers["ETag"], headers["ETag"])
        self.assertIn("更正合成日程", changed.decode())

    def test_schedule_digest_conditional_headers_are_scoped_to_viewer_role(self):
        from schedule_store import create_schedule
        with server.db_conn() as db:
            for title, private in (("普通协作例会", False), ("合成私人事项", True)):
                create_schedule(db, {"title":title, "start_date":date.today().isoformat(), "is_private":private})
            db.commit()
        route = "/api/schedules/digest?format=text&range=today"
        _, editor_headers, editor_body = self.get(route)
        self.assertIn("合成私人事项", editor_body.decode())
        with patch.object(server.WorkbenchHTTPRequestHandler, "_check_auth", lambda self: (True, False)):
            _, viewer_headers, viewer_body = self.get(route, {"If-None-Match":editor_headers["ETag"]})
        self.assertNotEqual(editor_headers["ETag"], viewer_headers["ETag"])
        self.assertIn("普通协作例会", viewer_body.decode())
        self.assertNotIn("合成私人事项", viewer_body.decode())
