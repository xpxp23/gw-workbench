"""Disposable regression cases: python3 -m unittest discover -s tests -p test_workspace_integrity.py"""
import http.client
import http.server
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as app


class QuietHandler(app.WorkbenchHTTPRequestHandler):
    def log_message(self, *args):
        pass


class WorkspaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.worker = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.worker.join()
        cls.httpd.server_close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        data = self.base / "data"
        patch = mock.patch.multiple(
            app, BASE_DIR=self.base, DATA_DIR=data, DB_PATH=data / "workbench.db",
            CONFIG_PATH=data / "config.json", _CONFIG_CACHE=(0.0, None),
            _FILE_STAT_SNAPSHOT={}, _LAST_SYNC_TIME=0.0, _LAST_SYNC_STATS={},
            _STATIC_DIR_SNAP_CACHE={}, _WORKSPACE_BINDING=None, get_lan_ip=lambda: "127.0.0.1"
        )
        patch.start()
        self.addCleanup(patch.stop)
        app.init_db()
        self.ws = app.get_workspace_root()
        self.assertEqual(self.ws, self.base / "workspace_files")

    def request(self, method, url, obj=None, status=200):
        c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=15)
        try:
            body = json.dumps(obj).encode("utf8") if obj is not None else None
            c.request(method, url, body=body, headers={"Content-Type": "application/json"})
            response = c.getresponse()
            payload = json.loads(response.read())
            self.assertEqual(response.status, status, (method, url, payload.get("error")))
            return payload
        finally:
            c.close()

    def query(self, sql, *params):
        with app.db_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def new_task(self, title="合成事项"):
        return app.create_task_record({"title": title, "summary": "初始摘要", "auto_ai": False,
                                       "skip_auto_schedule": True})

    def sync(self):
        return self.request("POST", "/api/sync", {})["stats"]

    def delete_category(self, scope, name, status):
        self.request("DELETE", "/api/categories?" + urlencode({"scope": scope, "name": name}), status=status)


    def test_quick_archive_lifecycle_and_report(self):
        data = {"is_quick": True, "notes_md": "领取的宣传册", "tags": "领取 签收",
                "files": [{"filename": "12.1资料.txt", "raw_bytes": b"synthetic"}]}
        a = app.create_archive_record(data)
        b = app.create_archive_record(data)
        self.assertTrue(a["is_quick"])
        self.assertNotEqual(a["folder_rel_path"], b["folder_rel_path"])
        self.assertEqual(a["files"][0]["filename"], "12.1资料.txt")
        self.assertEqual(a["tags"], ["领取", "签收"])
        self.assertFalse(self.query("SELECT * FROM tasks"))
        self.assertFalse(self.query("SELECT * FROM schedules"))
        self.sync()
        app.init_db()
        self.assertEqual(len(self.query("SELECT id FROM archives WHERE is_quick=1")), 2)
        def report():
            return self.request("POST", "/api/ai/summary", {})["report"]["groups"]["资料存档"]
        self.assertEqual({x["id"] for x in report()}, {a["id"], b["id"]})
        t = self.new_task()
        r = app.upsert_important_record({"title": "重要记录", "content_md": "正文"})
        path = "/api/archives/%s" % a["id"]
        linked = self.request("PUT", path, {"linked_record_id": r["id"], "linked_task_id": t["id"]})["archive"]
        self.assertTrue(linked["is_quick"])
        self.assertEqual(linked["linked_task_id"], t["id"])
        self.assertEqual(linked["linked_record_id"], r["id"])
        updated = self.request("PUT", path, {"category": app.DEFAULT_ARCHIVE_CATEGORIES[0]})["archive"]
        self.assertFalse(updated["is_quick"])
        self.assertEqual(updated["files"][0]["id"], a["files"][0]["id"])
        self.assertEqual((self.ws / updated["files"][0]["rel_path"]).read_bytes(), b"synthetic")
        self.sync()
        self.assertEqual({x["id"] for x in report()}, {a["id"], b["id"]})
        with app.db_conn() as db:
            db.execute("DELETE FROM tasks WHERE id=?", (t["id"],))
            db.execute("DELETE FROM important_records WHERE id=?", (r["id"],))
            db.commit()
        detached = self.request("GET", path)["archive"]
        self.assertIsNone(detached["linked_record_id"])
        self.assertIsNone(detached["linked_task_id"])

    def test_quick_archive_promotion_failure_keeps_original(self):
        a = app.create_archive_record({"is_quick": True, "title": "临时参考",
                                       "files": [{"filename":"样表.txt", "raw_bytes":b"unchanged"}]})
        url = "/api/archives/%s" % a["id"]
        self.request("PUT", url, {"linked_record_id": 12345}, status=409)
        with mock.patch.object(app, "write_archive_readme_file", side_effect=OSError("fixture")):
            self.request("PUT", url, {"category": "01_会议记录"}, status=409)
        kept = self.request("GET", url)["archive"]
        self.assertEqual(kept["folder_rel_path"], a["folder_rel_path"])
        self.assertTrue(kept["is_quick"])
        self.assertEqual((self.ws / kept["files"][0]["rel_path"]).read_bytes(), b"unchanged")

    def test_quick_archive_text_only_and_existing_category(self):
        old = app.create_archive_record({"title": "原存档", "category": "随手存"})
        new = self.request("POST", "/api/archives", {"is_quick": True, "notes_md": "零星文字\n第二段"})["archive"]
        self.assertEqual(new["title"], "零星文字")
        self.assertFalse(old["is_quick"])
        with self.assertRaises(ValueError):
            app.create_archive_record({"is_quick": True})
        rows = self.request("POST", "/api/ai/summary", {})["report"]["groups"]["资料存档"]
        self.assertEqual({x["id"] for x in rows}, {old["id"], new["id"]})

    def test_two_columns_retain_role_and_rename_after_sync(self):
        files = [{"filename": prefix + "底稿.txt", "doc_role": role, "raw_bytes": b"same"}
                 for role, prefix in [("incoming", "[来文]_"), ("draft", "【材料】_[材料]_")]]
        task = app.create_task_record({"title": "来文与材料", "files": files, "auto_ai": False})
        url = "/api/tasks/%s" % task["id"]
        self.assertEqual(task["incoming_files"][0]["filename"], "底稿.txt")
        doc = task["drafted_files"][0]
        self.assertNotEqual(doc["filename"], "底稿.txt")
        self.assertNotIn("材料", doc["filename"])
        self.request("POST", url+"/files", {"doc_role":"draft","files":[
            {"filename":"[材料]_底稿.txt","content_base64":"c2FtZQ=="}]})
        self.assertEqual(len(self.request("GET", url)["task"]["drafted_files"]), 1)
        doc_url = "/api/docs/%s" % doc["id"]
        self.request("PUT", doc_url, {"filename":"[材料]_统计12.13.txt", "expected_filename":doc["filename"]})
        self.request("PUT", doc_url, {"filename":"过期.txt", "expected_filename":doc["filename"]}, 409)
        self.sync()
        result = self.request("GET", url)["task"]
        self.assertEqual(result["incoming_files"][0]["filename"], "底稿.txt")
        self.assertEqual(result["drafted_files"][0]["filename"], "统计12.13.txt")
        for f in [result["incoming_files"][0], result["drafted_files"][0]]:
            self.assertEqual((self.ws / f["rel_path"]).read_bytes(), b"same")

    def test_page_actions_reject_stale_data_and_split_lines_once(self):
        task = self.new_task()
        url = "/api/tasks/%s" % task["id"]
        data = {"append_check_text":"第一行\n\n 第二行 ", "operation_id":"add_lines_12345678","split_lines":True}
        self.request("PUT",url,data)
        saved = self.request("PUT",url,data)["task"]
        self.assertEqual([c["text"] for c in saved["checklist"]], ["第一行", "第二行"])
        self.assertNotEqual(saved["checklist"][0]["id"], saved["checklist"][1]["id"])
        self.request("PUT",url,{"clear_checklist":True,"expected_checklist":[]},409)
        self.request("PUT",url,{"summary":"其他内容","expected_fields":{"summary":"旧要求"}},409)
        self.request("PUT",url,{"append_progress":"进展一"})
        page = self.request("GET","/api/tasks?view=workbench&ids=%s" % task["id"])["tasks"][0]
        self.assertEqual(page["summary"], "初始摘要")
        self.assertEqual(page["checklist"], saved["checklist"])
        self.request("PUT",url,{"clear_progress":True,"progress_revision":page["progress_revision"]})

    def test_operation_replay_and_stale_check_are_non_destructive(self):
        task = app.create_task_record({"title":"复核", "auto_ai":False, "checklist":["复核原件"]})
        url = "/api/tasks/%d" % task["id"]
        payload = {"operation_id":"abcde12345678901", "append_progress":"复核中"}
        self.request("PUT", url, payload)
        replay = self.request("PUT", url, payload)
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(replay["task"]["progress_logs"]), 1)
        self.request("PUT", url, dict(payload, append_progress="覆盖"), status=409)
        item = {"id": task["checklist"][0]["id"], "text":"复核原件", "before":False, "done":True}
        self.request("PUT", url, {"set_check":item})
        self.request("PUT", url, {"set_check":item}, status=409)
        self.assertTrue(self.request("GET", url)["task"]["checklist"][0]["done"])
        self.assertEqual(self.request("GET", url)["task"]["progress_logs"][0]["time"][4], "-")

    def test_range_snapshot_keeps_facts_separate_and_rejects_stale_ai_requests(self):
        report_url = "/api/ai/summary"
        scope = {"start_date":"2024-02-01","end_date":"2024-02-29"}
        a = self.new_task("跨期")
        b = self.new_task("二月收文")
        c = self.new_task("未到期")
        with app.db_conn() as conn:
            conn.execute("UPDATE tasks SET received_date='2023-12-10',progress_json=? WHERE id=?",
                         (json.dumps([{"time":"2024-02-01 10:00","text":"一日进展"},
                                      {"time":"02-12 10:00","text":"年份未知"},
                                      {"time":"2024-03-01 10:00","text":"三月进展"}]),a["id"]))
            conn.execute("UPDATE tasks SET received_date='2024-02-29',status='archived',"
                         "completed_at='2024-02-29 23:59:59' WHERE id=?",(b["id"],))
            conn.execute("UPDATE tasks SET received_date='2024-03-04' WHERE id=?",(c["id"],))
            conn.commit()
        result = self.request("POST", report_url, scope)
        report = result["report"]
        self.assertEqual(report["undated"],1)
        for group,task in [("收文",b),("办结",b),("有进展",a),("跨期仍在办",a)]:
            self.assertEqual([r["id"] for r in report["groups"][group]],[task["id"]])
        for label in ("已报送","未到期","年份未知","三月进展"):
            self.assertNotIn(label,result["raw_context"])
        self.assertIn("一日进展",result["raw_context"])
        self.request("POST", report_url, {"period_label":"随便一个月"}, status=400)
        self.request("POST", report_url, dict(scope,use_ai=True),status=409)
        with app.db_conn() as conn:
            conn.execute("UPDATE tasks SET title='有改动' WHERE id=?",(b["id"],))
            conn.commit()
        self.request("POST", report_url, dict(scope,use_ai=True,revision=report["revision"]),status=409)

    def test_receipt_requires_the_actual_file_and_matches_a_single_version(self):
        task = app.create_task_record({"title":"东部地区统计","auto_ai":False,"files":[
            {"filename":"定稿.txt","doc_role":"draft","raw_bytes":b"test"}]})
        doc = task["drafted_files"][0]
        path = self.ws / doc["rel_path"]
        url = "/api/tasks/%d" % task["id"]
        payload = {"tracking_revision":task["tracking_revision"],"tracking":{
            "action":"receipt","date":"2023-01-01","note":"签收编号","doc":doc["id"]}}
        path.write_bytes(b"new")
        self.request("PUT",url,payload,status=409)
        path.write_bytes(b"test")
        result = self.request("PUT",url,payload)["task"]
        self.request("PUT",url,payload,status=409)
        library = "/api/docs?page=1&doc_role=reported&"+urlencode({"q":"东部 定稿"})
        self.assertEqual(self.request("GET",library)["documents"][0]["owner_title"], task["title"])
        scope = {"period_label":"2023年1月"}
        groups = self.request("POST","/api/ai/summary",scope)["report"]["groups"]
        self.assertEqual(len(groups["报送回执"]),1)
        path.write_bytes(b"another version")
        self.sync()
        self.assertEqual(self.request("GET",library)["total"],0)
        self.request("PUT",url,{"tracking_revision":result["tracking_revision"],
                                "tracking":{"action":"void","index":0}})
        self.assertFalse(self.request("POST","/api/ai/summary",scope)["report"]["groups"]["报送回执"])

    def test_both_intakes_keep_clock_and_only_move_weak_deadlines(self):
        import base64
        def upload(name, text):
            return {"filename":name, "content_base64":base64.b64encode(text.encode()).decode()}
        files = [upload("来文通知.txt","请阅知。"),upload("附件2.txt","请于2027年1月3日下午3点半前报送统计表。")]
        title = "关于报送冬季统计表的通知"
        parsed = self.request("POST","/api/ai/parse",{"text":title,"files":files})["parsed"]
        task = self.request("POST","/api/tasks",{"raw_notice_text":title,"files":files})["task"]
        self.assertEqual(parsed["title"],task["title"])
        self.assertNotEqual(parsed["title"],"来文通知")
        self.assertEqual(parsed["deadline_candidates"][0]["source"],"附件2.txt")
        self.assertEqual(parsed["deadline_time"],"15:30")
        self.assertEqual(task["deadline_time"],"15:30")
        self.assertEqual(task["auto_schedule"]["start_time"],"15:30")
        url = "/api/tasks/%d" % task["id"]
        self.request("PUT",url,{"deadline_time":"25:00"},status=400)
        self.request("PUT",url,{"deadline_time":"16:00"})
        self.assertEqual(self.query("SELECT start_time FROM schedules")[0]["start_time"],"16:00")
        sid = task["auto_schedule"]["id"]
        self.request("PUT","/api/schedules/%d"%sid,{"start_time":"15:00"})
        self.request("PUT",url,{"deadline_time":"11:45"})
        self.assertEqual(self.query("SELECT start_time FROM schedules WHERE id=?",sid)[0]["start_time"],"15:00")

    def test_recurring_preview_across_year_boundary(self):
        from datetime import date
        rule = {"freq_type":"monthly","freq_value":27,"deadline_offset_days":2}
        periods = app.reports.next_periods(rule,app.compute_current_period_key,date(2026,12,30))
        self.assertEqual([p["period"] for p in periods],["2026-12","2027-01","2027-02"])
        self.assertEqual(periods[-1]["deadline"],"2027-03-01")
        quarters = app.reports.next_periods(dict(rule,freq_type="quarterly"),
                                              app.compute_current_period_key,date(2026,12,30))
        self.assertEqual(quarters[1]["trigger"],"2027-03-20")
        weekly = app.reports.next_periods(dict(rule,freq_type="weekly",freq_value=1),
                                          app.compute_current_period_key,date(2026,12,30))
        self.assertEqual([p["due"] for p in weekly], [True,False,False])

    def test_empty_means_empty_on_disk(self):
        for scope, folder in [("task", self.ws), ("archive", self.ws / app.ARCHIVE_ROOT_DIRNAME),
                              ("record", self.ws / app.RECORD_ROOT_DIRNAME)]:
            with self.subTest(scope=scope):
                cat = "临时收文"
                self.request("POST", "/api/categories", {"name": cat, "scope": scope})
                f = folder / cat / "刚粘贴.txt"
                f.write_bytes(b"synthetic")
                if scope != "task":
                    self.sync()
                self.delete_category(scope, cat, 409)
                self.assertEqual(f.read_bytes(), b"synthetic")
                f.unlink()
                (f.parent / ".hidden").mkdir()
                self.delete_category(scope, cat, 409)
                (f.parent / ".hidden").rmdir()
                self.delete_category(scope, cat, 200)
                self.assertFalse(f.parent.exists())
        self.delete_category("task", app.DEFAULT_TASK_CATEGORY, 200)
        self.assertFalse((self.ws / app.DEFAULT_TASK_CATEGORY).exists())
        app.init_db()
        self.assertNotIn(app.DEFAULT_TASK_CATEGORY, app.list_physical_categories("task"))

    def test_empty_directory_race_never_removes_a_new_file(self):
        folder = app.ensure_category_dir(self.ws, "空分类")
        rmdir = Path.rmdir

        def write_and_remove(path):
            (path / "同时写入.txt").write_bytes(b"synthetic")
            rmdir(path)

        with mock.patch.object(Path, "rmdir", write_and_remove):
            self.delete_category("task", folder.name, 409)
        self.assertEqual((folder / "同时写入.txt").read_bytes(), b"synthetic")

    def test_duplicate_folder_is_not_a_move_for_any_scope(self):
        entities = [
            ("tasks", self.new_task()),
            ("archives", app.create_archive_record({"title": "合成存档", "notes_md": "纪要"})),
            ("important_records", app.upsert_important_record({"title": "合成记录", "content_md": "正文"}))
        ]
        for table, obj in entities:
            (self.ws / obj["folder_rel_path"] / "原件.md").write_bytes(table.encode())
        self.sync()
        original = self.query("SELECT id,rel_path FROM documents ORDER BY id")
        for _, obj in entities:
            d = self.ws / obj["folder_rel_path"]
            shutil.copytree(d, d.with_name(d.name + "-备份"))
        for _ in range(3):
            stats = self.sync()
            self.assertEqual(stats["moved_tasks"], 0)
            self.assertEqual(stats["conflicts"], 3)
            self.assertEqual(self.query("SELECT id,rel_path FROM documents ORDER BY id"), original)
        app.init_db()
        app.sync_filesystem(force=True)
        for table, obj in entities:
            self.assertEqual(self.query("SELECT folder_rel_path FROM " + table),
                             [{"folder_rel_path": obj["folder_rel_path"]}])

    def test_ambiguous_move_waits_then_recovers(self):
        obj = self.new_task()
        d = self.ws / obj["folder_rel_path"]
        (d / "正文.txt").write_bytes(b"data")
        self.sync()
        old_id = self.query("SELECT id FROM documents")[0]["id"]
        a, b = d.with_name("副本甲"), d.with_name("副本乙")
        d.rename(a)
        shutil.copytree(a, b)
        self.assertEqual(self.sync()["conflicts"], 2)
        self.assertEqual(self.query("SELECT id FROM documents")[0]["id"], old_id)
        b.rename(self.base / "备份")
        self.assertEqual(self.sync()["moved_tasks"], 1)
        self.assertEqual(self.query("SELECT id,task_id,rel_path FROM documents"), [
            {"id": old_id, "task_id": obj["id"], "rel_path": (a / "正文.txt").relative_to(self.ws).as_posix()}
        ])

    def test_unrelated_workspace_cannot_clear_or_reassign_existing_items(self):
        task = self.new_task()
        archive = app.create_archive_record({"title": "材料存档", "notes_md": "原纪要"})
        record = app.upsert_important_record({"title": "重要事项", "content_md": "原正文"})
        f = self.ws / task["folder_rel_path"] / "附件.txt"
        f.write_bytes(b"data")
        self.sync()
        for target in (self.base / "空目录", self.base / "另一资料库"):
            if target.name == "另一资料库":
                target.mkdir()
                (target / app.WORKSPACE_MARKER).write_text("other", encoding="ascii")
                (target / "other.txt").write_bytes(b"other")
            self.request("POST", "/api/settings", {"workspace_root": str(target)}, status=409)
            self.assertEqual(app.get_workspace_root(), self.ws)
            self.sync()
            self.assertEqual(self.query("SELECT id FROM tasks"), [{"id": task["id"]}])
            self.assertEqual(self.query("SELECT id, notes_md FROM archives"), [{"id": archive["id"], "notes_md": "原纪要"}])
            self.assertEqual(self.query("SELECT id, content_md FROM important_records"),
                             [{"id": record["id"], "content_md": "原正文"}])
            self.assertEqual(f.read_bytes(), b"data")
        self.assertFalse((self.base / "空目录").exists())

    def test_detached_mount_and_relocated_workspace(self):
        t = self.new_task()
        (self.ws / t["folder_rel_path"] / "file.txt").write_bytes(b"file")
        self.sync()
        files = self.query("SELECT id,task_id,rel_path FROM documents")
        moved = self.base / "迁移后的位置"
        self.ws.rename(moved)
        self.assertFalse(app.workspace_is_available())
        app.init_db()  # 模拟资料盘离线时启动；不能自动创建同名空目录
        self.assertFalse(self.ws.exists())
        self.assertEqual(self.request("GET", "/api/bootstrap")["is_localhost"], True)
        self.assertEqual(app.sync_filesystem(force=True)["workspace_offline"], 1)
        self.request("PUT", "/api/tasks/%d" % t["id"], {"title": "不应生效"}, status=409)
        self.request("POST", "/api/sync", {}, status=409)
        self.assertEqual(self.query("SELECT id,task_id,rel_path FROM documents"), files)
        partial = self.base / "不完整"
        partial.mkdir()
        shutil.copy2(moved / app.WORKSPACE_MARKER, partial / app.WORKSPACE_MARKER)
        self.request("POST", "/api/settings", {"workspace_root": str(partial)}, status=409)
        self.request("POST", "/api/settings", {"workspace_root": str(moved)})
        self.assertEqual(app.get_workspace_root(), moved)
        self.sync()
        app.init_db()
        self.assertEqual(self.query("SELECT id,task_id,rel_path FROM documents"), files)
        self.assertEqual(self.query("SELECT title FROM tasks"), [{"title": t["title"]}])

    def test_old_database_upgrade_binds_once_without_replacing_files(self):
        t = self.new_task()
        folder = self.ws / t["folder_rel_path"]
        original = folder / "旧库文档.md"
        original.write_bytes(b"before upgrade")
        self.sync()
        with app.db_conn() as conn:
            conn.execute("DROP TABLE workspace_identity")
            conn.commit()
        (self.ws / app.WORKSPACE_MARKER).unlink()
        folder.rename(self.base / "暂时移出")
        app.init_db()
        self.assertFalse(app.workspace_is_available())
        self.assertFalse((self.ws / app.WORKSPACE_MARKER).exists())
        (self.base / "暂时移出").rename(folder)
        app.init_db()
        marker = (self.ws / app.WORKSPACE_MARKER).read_bytes()
        app.init_db()
        self.assertEqual(marker, (self.ws / app.WORKSPACE_MARKER).read_bytes())
        self.assertTrue(app.workspace_is_available())
        self.sync()
        self.assertEqual(original.read_bytes(), b"before upgrade")
        self.assertEqual(self.query("SELECT extracted_text FROM documents"), [{"extracted_text": "before upgrade"}])

    def test_equal_length_changes_refresh_preview_and_search(self):
        f = self.ws / app.DEFAULT_TASK_CATEGORY / "速记.md"
        f.write_bytes(b"ALFA")
        self.sync()
        did = self.query("SELECT id FROM documents")[0]["id"]
        for shift, text in [(200000000, b"BETA"), (0, b"ZETA")]:
            before = f.stat()
            f.write_bytes(text)
            os.utime(f, ns=(before.st_atime_ns, before.st_mtime_ns + shift))
            self.sync()
            preview = self.request("GET", "/api/docs/%d/preview" % did)["document"]
            self.assertEqual(preview["extracted_text"], text.decode())
            if self.query("SELECT name FROM sqlite_master WHERE name='documents_fts'"):
                indexed = self.query("SELECT extracted_text FROM documents_fts WHERE doc_id=?", did)
                self.assertIn(text.decode(), indexed[0]["extracted_text"])
                self.assertNotIn("ALFA", indexed[0]["extracted_text"])

    def test_move_retains_document_but_not_old_parent(self):
        t = self.new_task()
        a = app.create_archive_record({"title": "归档测试", "notes_md": "纪要"})
        r = app.upsert_important_record({"title": "记录测试", "content_md": "正文"})
        start = self.ws / t["folder_rel_path"]
        f = start / "附件.md"
        f.write_bytes(b"data")
        self.sync()
        did = self.query("SELECT id FROM documents")[0]["id"]
        self.request("PUT", "/api/docs/%d" % did, {"is_starred": True, "tags": ["应保留"]})
        standalone_dir = app.ensure_category_dir(self.ws, app.get_fallback_task_category(), scope="task")
        for folder, ids in [
                (standalone_dir, (None, None, None)),
                (self.ws / a["folder_rel_path"], (None, a["id"], None)),
                (self.ws / r["folder_rel_path"], (None, None, r["id"])),
                (start, (t["id"], None, None))]:
            f = f.rename(folder / f.name)
            self.assertEqual(self.sync()["renamed"], 1)
            row = self.query("SELECT * FROM documents")[0]
            self.assertEqual((row["task_id"], row["archive_id"], row["record_id"]), ids)
            self.assertEqual(row["id"], did)
            self.assertEqual(row["is_starred"], 1)
            self.assertEqual(json.loads(row["tags_json"]), ["应保留"])
            self.assertEqual(row["rel_path"], f.relative_to(self.ws).as_posix())
            self.assertEqual(self.query("SELECT primary_doc_id FROM important_records")[0]["primary_doc_id"],
                             did if ids[2] else None)
            self.assertEqual("附件.md" in (start / "00_事项要求与进展.md").read_text(encoding="utf8"),
                             ids[0] is not None)

    def test_different_tail_or_ambiguous_content_never_inherits_metadata(self):
        t = self.new_task()
        folder = self.ws / t["folder_rel_path"]
        old = folder / "旧稿.txt"
        prefix = b"template " * 8192
        old.write_bytes(prefix + b"ALFA")
        self.sync()
        did = self.query("SELECT id FROM documents")[0]["id"]
        self.request("PUT", "/api/docs/%d" % did, {"is_starred": True, "tags": ["不应转移"]})
        st = old.stat()
        old.rename(self.base / "移出.txt")
        other = folder / "无关资料.txt"
        other.write_bytes(prefix + b"BETA")
        os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns + 200000000))
        self.assertEqual(self.sync()["renamed"], 0)
        row = self.query("SELECT id,tags_json,is_starred FROM documents")[0]
        self.assertNotEqual(row["id"], did)
        self.assertNotIn("不应转移", row["tags_json"])
        self.assertFalse(row["is_starred"])
        other.rename(folder / "新位置一.txt")
        shutil.copy2(folder / "新位置一.txt", folder / "新位置二.txt")
        self.assertEqual(self.sync()["renamed"], 0)

    def test_digest_and_parse_do_not_hold_writer_lock(self):
        f = self.ws / app.DEFAULT_TASK_CATEGORY / "锁外.md"
        f.write_bytes(b"ALFA")
        calls = []
        def check(fn):
            def checked(path):
                def probe():
                    acquired = app.DB_LOCK.acquire(timeout=0.5)
                    calls.append((fn.__name__, acquired))
                    if acquired:
                        app.DB_LOCK.release()
                thread = threading.Thread(target=probe)
                thread.start()
                thread.join()
                return fn(path)
            return checked

        with mock.patch.object(app, "_file_content_sig", check(app._file_content_sig)), \
             mock.patch.object(app, "extract_document_text", check(app.extract_document_text)):
            self.sync()
            self.sync()
        self.assertGreaterEqual(len(calls), 3)
        self.assertTrue(all(acquired for _, acquired in calls), calls)

    def test_scan_changed_while_parsing_retries_instead_of_caching_stale_text(self):
        f = self.ws / app.DEFAULT_TASK_CATEGORY / "在途修改.txt"
        f.write_bytes(b"ALFA")
        extract = app.extract_document_text
        def during_parse(path):
            result = extract(path)
            path.write_bytes(b"new text")
            return result
        with mock.patch.object(app, "extract_document_text", during_parse):
            self.assertGreater(self.sync()["deferred"], 0)
        self.sync()
        self.assertEqual(self.query("SELECT extracted_text FROM documents"), [{"extracted_text": "new text"}])

    def edit_readme(self, path, old, new, preserve_time=False):
        data = path.read_text(encoding="utf8")
        self.assertIn(old, data)
        st = path.stat()
        path.write_text(data.replace(old, new, 1), encoding="utf8")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + (0 if preserve_time else 2000000000)))

    def test_file_and_web_completion_share_schedule_transitions(self):
        t = self.new_task()
        folder = self.ws / t["folder_rel_path"]
        readme = folder / "00_事项要求与进展.md"
        for status in ("pending", "done"):
            self.request("POST", "/api/schedules", {
                "title": "阶段安排", "start_date": "2028-05-11", "task_id": t["id"], "status": status
            })
        self.edit_readme(readme, "🔄 进行中", "✅ 已完成（归档）")
        self.assertEqual(self.sync()["reverse_synced_tasks"], 1)
        self.assertEqual([r["status"] for r in self.query("SELECT status FROM schedules ORDER BY id")],
                         ["done", "done"])
        self.assertTrue(self.query("SELECT completed_at FROM tasks")[0]["completed_at"])
        self.edit_readme(readme, "✅ 已完成（归档）", "🔄 进行中")
        self.sync()
        self.assertEqual([r["status"] for r in self.query("SELECT status FROM schedules ORDER BY id")],
                         ["pending", "done"])
        self.assertFalse(self.query("SELECT completed_at FROM tasks")[0]["completed_at"])
        folder.rename(self.base / "移出事项")
        self.sync()
        self.assertFalse(self.query("SELECT * FROM tasks"))
        self.assertEqual([r["task_id"] for r in self.query("SELECT task_id FROM schedules")], [None, None])

    def test_pending_local_text_merges_with_pin_and_independent_web_progress(self):
        t = self.new_task()
        rm = self.ws / t["folder_rel_path"] / "00_事项要求与进展.md"
        url = "/api/tasks/%d" % t["id"]
        self.edit_readme(rm, "初始摘要", "本地新摘要", preserve_time=True)
        original = rm.read_bytes()
        self.request("PUT", url, {"is_pinned": True})
        self.assertEqual(rm.read_bytes(), original)
        self.assertEqual(self.query("SELECT summary FROM tasks")[0]["summary"], "本地新摘要")
        self.edit_readme(rm, "本地新摘要", "离线摘要", preserve_time=True)
        self.edit_readme(rm, "- （暂无进展记录）", "- 本地同事补录", preserve_time=True)
        self.request("PUT", url, {"append_progress": "页面补录"})
        self.sync()
        row = self.query("SELECT summary,progress_json FROM tasks")[0]
        self.assertEqual(row["summary"], "离线摘要")
        self.assertEqual([r["text"] for r in json.loads(row["progress_json"])], ["页面补录", "本地同事补录"])
        for text in ("离线摘要", "本地同事补录", "页面补录"):
            self.assertIn(text, rm.read_text(encoding="utf8"))

    def test_same_field_in_two_editors_never_overwrites_local_readme(self):
        for table, item, target, field, old in [
            ("tasks", self.new_task(), "tasks", "summary", "初始摘要"),
            ("archives", app.create_archive_record({"title": "会议存档", "notes_md": "原纪要"}),
             "archives", "notes_md", "原纪要"),
            ("important_records", app.upsert_important_record({"title": "记录", "content_md": "原正文"}),
             "records", "content_md", "原正文")
        ]:
            with self.subTest(table=table):
                rm = self.ws / item["folder_rel_path"] / app._README_SPECS[table][0]
                self.edit_readme(rm, old, "本地必须保留", preserve_time=True)
                before = rm.read_bytes()
                response = self.request("PUT", "/api/%s/%d" % (target, item["id"]), {field: "网页修改"}, status=409)
                self.assertEqual(response["code"], "readme_conflict")
                self.assertEqual(rm.read_bytes(), before)
                self.sync()
                self.assertEqual(self.query("SELECT " + field + " FROM " + table)[0][field], "本地必须保留")

    def test_local_change_between_edit_and_write_aborts_web_overwrite(self):
        t = self.new_task()
        rm = self.ws / t["folder_rel_path"] / "00_事项要求与进展.md"
        original = app._write_readme
        def edit_while_saving(*args):
            self.edit_readme(rm, "初始摘要", "保存时的本地编辑")
            return original(*args)
        with mock.patch.object(app, "_write_readme", side_effect=edit_while_saving):
            self.request("PUT", "/api/tasks/%d" % t["id"], {"summary": "过期网页"}, status=409)
        self.assertIn("保存时的本地编辑", rm.read_text(encoding="utf8"))
        self.sync()
        self.assertEqual(self.query("SELECT summary FROM tasks")[0]["summary"], "保存时的本地编辑")

    def test_failed_link_update_rolls_back_import_and_retries(self):
        t = self.new_task()
        rm = self.ws / t["folder_rel_path"] / "00_事项要求与进展.md"
        self.edit_readme(rm, "🔄 进行中", "✅ 已完成（归档）")
        with mock.patch.object(app, "sync_schedules_on_task_status_change", side_effect=RuntimeError("fixture")):
            self.sync()
        self.assertEqual(self.query("SELECT status FROM tasks")[0]["status"], "in_progress")
        self.sync()
        self.assertEqual(self.query("SELECT status FROM tasks")[0]["status"], "archived")

    def test_keep_on_disk_does_not_resurrect_bundles_and_supports_undo(self):
        for table, scope, obj, field, text in [
            ("archives", "archives", app.create_archive_record({"title": "会议", "notes_md": "纪要", "tags": ["原标签"]}),
             "notes_md", "纪要"),
            ("important_records", "records", app.upsert_important_record({"title": "记录", "content_md": "原正文", "tags": ["原标签"]}),
             "content_md", "原正文")
        ]:
            with self.subTest(scope=scope):
                folder = self.ws / obj["folder_rel_path"]
                doc = folder / "原附件.txt"
                doc.write_bytes(b"attachment")
                self.sync()
                doc_id = self.query("SELECT id FROM documents WHERE rel_path=?", doc.relative_to(self.ws).as_posix())[0]["id"]
                readme = folder / app._README_SPECS[table][0]
                before = readme.read_bytes()
                url = "/api/%s/%d" % (scope, obj["id"])
                self.request("DELETE", url + "?delete_disk=0")
                self.sync()
                app.init_db()
                self.sync()
                self.assertFalse(self.query("SELECT id FROM " + table))
                self.assertFalse(self.query("SELECT id FROM documents WHERE id=?", doc_id))
                self.assertEqual(readme.read_bytes(), before)
                self.assertEqual(doc.read_bytes(), b"attachment")
                self.request("POST", url + "/restore-kept", {})
                self.sync()
                row = self.query("SELECT * FROM " + table)[0]
                self.assertEqual(row["id"], obj["id"])
                self.assertEqual(row[field], text)
                self.assertEqual(json.loads(row["tags_json"]), ["原标签"])
                self.assertEqual(self.query("SELECT extracted_text FROM documents WHERE id=?", doc_id),
                                 [{"extracted_text": "attachment"}])
                self.request("POST", url + "/restore-kept", {}, status=409)

    def test_keep_file_is_stable_after_synchronization_and_replacement(self):
        folder = self.ws / app.DEFAULT_TASK_CATEGORY
        paths = [folder / "样稿一.txt", folder / "样稿二.txt"]
        for f in paths:
            f.write_bytes(b"original")
        self.sync()
        first, second = self.query("SELECT id FROM documents ORDER BY id")
        self.request("DELETE", "/api/docs/%d?delete_disk=0" % first["id"])
        self.request("POST", "/api/docs/batch", {"action": "delete", "doc_ids": [second["id"]], "delete_disk": False})
        self.sync()
        app.init_db()
        self.sync()
        self.assertFalse(self.query("SELECT id FROM documents"))
        self.assertTrue(all(f.read_bytes() == b"original" for f in paths))
        paths[0].write_bytes(b"new content")
        self.sync()
        self.assertEqual(self.query("SELECT extracted_text FROM documents"), [{"extracted_text": "new content"}])

    def test_category_merge_keeps_identical_files_and_ids_distinct(self):
        a = app.ensure_category_dir(self.ws, "甲分类")
        b = app.ensure_category_dir(self.ws, "乙分类")
        for root in (a, b):
            (root / "同名.txt").write_bytes(b"identical")
            (root / "同名_2.txt").write_text(root.name, encoding="utf8")
        self.sync()
        old = {d["id"]: d["extracted_text"] for d in self.query("SELECT id,extracted_text FROM documents")}
        self.request("PUT", "/api/categories", {"scope": "task", "old_name": a.name, "new_name": b.name})
        self.assertFalse(a.exists())
        for _ in range(2):
            self.sync()
        after = self.query("SELECT id,rel_path,category,extracted_text FROM documents")
        self.assertEqual({d["id"]: d["extracted_text"] for d in after}, old)
        self.assertEqual(len(set(d["rel_path"] for d in after)), 4)
        for d in after:
            self.assertEqual(d["category"], b.name)
            self.assertEqual((self.ws / d["rel_path"]).read_text(encoding="utf8"), old[d["id"]])

    def test_category_failure_rolls_back_every_moved_entry(self):
        a = app.ensure_category_dir(self.ws, "甲分类")
        b = app.ensure_category_dir(self.ws, "乙分类")
        for n in ("a.txt", "b.txt"):
            (a / n).write_bytes(n.encode())
        self.sync()
        before = self.query("SELECT id,rel_path FROM documents ORDER BY id")
        move = app._move_category_entry
        def fail_second(src, dst):
            if src.name == "b.txt" and src.parent == a:
                raise OSError("transaction fixture")
            move(src, dst)
        with mock.patch.object(app, "_move_category_entry", fail_second):
            err = self.request("PUT", "/api/categories", {"scope": "task", "old_name": a.name, "new_name": b.name}, status=409)
            self.assertEqual(err["code"], "category_move_conflict")
        self.assertEqual(self.query("SELECT id,rel_path FROM documents ORDER BY id"), before)
        self.assertFalse(list(b.glob("*.txt")))
        for n in ("a.txt", "b.txt"):
            self.assertEqual((a / n).read_bytes(), n.encode())

    def test_stale_target_index_rejects_merge_before_moving_files(self):
        a = app.ensure_category_dir(self.ws, "甲分类")
        b = app.ensure_category_dir(self.ws, "乙分类")
        for p in (a, b):
            (p / "材料.txt").write_text(p.name, encoding="utf8")
        self.sync()
        (b / "材料.txt").rename(self.base / "已挪走.txt")
        with mock.patch.object(app, "_move_category_entry") as move:
            self.request("PUT", "/api/categories", {"scope": "task", "old_name": a.name, "new_name": b.name}, status=409)
            move.assert_not_called()
        self.assertEqual((a / "材料.txt").read_text(encoding="utf8"), a.name)

    def test_shelf_categories_are_created_on_demand_only(self):
        for scope in ("record", "archive"):
            self.assertEqual(app.list_physical_categories(scope), [])
            self.request("POST", "/api/categories", {"scope": scope, "name": "临时"})
            self.request("PUT", "/api/categories", {"scope": scope, "old_name": "临时", "new_name": "修改后"})
            app.init_db()
            self.assertEqual(app.list_physical_categories(scope), ["修改后"])
            self.request("DELETE", "/api/categories?" + urlencode({"scope": scope, "name": "修改后"}))
        self.sync()
        app.init_db()
        data = self.request("GET", "/api/bootstrap?compact=1")
        self.assertEqual(data["archive_categories"], [])
        self.assertEqual(data["record_categories"], [])
        self.assertEqual(app.create_archive_record({"title": "会议记录"})["category"], "未分类")
        self.assertEqual(app.upsert_important_record({"title": "培训资料"})["category"], "未分类")

    def test_shelf_light_read_and_read_modify_conflict(self):
        a = app.create_archive_record({"title": "一条", "notes_md": "内容" * 700})
        r = app.upsert_important_record({"title": "另一条", "content_md": "内容" * 600,
            "files": [{"filename": "演示.txt", "raw_bytes": b"fixture"}]})
        self.assertEqual(a["id"], r["id"])
        data = self.request("GET", "/api/bootstrap?compact=1")
        self.assertNotIn("notes_md", data["archives"][0])
        self.assertTrue(len(data["archives"][0]["excerpt"]) <= 120)
        self.assertNotIn("content_md", data["important_records"][0])
        task_id = self.new_task()["id"]
        with mock.patch.object(app, "extract_structured_preview", side_effect=AssertionError("unexpected preview")):
            record = self.request("GET", "/api/records/1?light=1")["record"]
            self.assertEqual(record["content_md"], "内容" * 600)
            changed = self.request("PUT", "/api/records/1?light=1", {"archive_date": "2022-03-01",
                "linked_task_id": task_id, "expected_revision": record["revision"]})["record"]
            self.assertEqual(changed["archive_date"], "2022-03-01")
            self.assertNotEqual(changed["revision"], record["revision"])
        self.request("PUT", "/api/archives/1", {"notes_md": "最新", "expected_revision": a["revision"]})
        self.request("PUT", "/api/archives/1", {"notes_md": "过期", "expected_revision": a["revision"]}, status=409)
        self.assertEqual(self.request("GET", "/api/archives/1")["archive"]["notes_md"], "最新")
        self.request("POST", "/api/archives", {"title": "无效关联", "linked_task_id": 777}, status=409)
        self.assertEqual(len(self.query("SELECT id FROM archives")), 1)

    def test_all_files_shelf_filter_includes_both_owners(self):
        app.upsert_important_record({"title": "常用内容", "files": [
            {"filename": "旧文件.txt", "raw_bytes": b"source"}]})
        app.create_archive_record({"title": "会议材料", "files": [
            {"filename": "新文件.txt", "raw_bytes": b"attachment"}]})
        app.create_task_record({"title": "来文", "auto_ai": False, "files": [
            {"filename": "通知.txt", "raw_bytes": b"incoming", "doc_role": "incoming"}]})
        docs = self.request("GET", "/api/docs?doc_role=shelf&page=1")
        self.assertEqual(docs["total"], 2)
        self.assertEqual({d["filename"] for d in docs["documents"]}, {"旧文件.txt", "新文件.txt"})

    def test_lookup_terms_across_files_and_distinct_owner_ids(self):
        app.upsert_important_record({"title": "合成", "content_md": "甲" * 300 + "隐藏词"})
        a = app.create_archive_record({"title": "例会", "files": [
            {"filename": "出席名单.txt", "raw_bytes": "东区人员".encode()},
            {"filename": "正文.txt", "raw_bytes": "会商完成_%".encode()}]})
        self.new_task("通知 01")
        self.new_task("通知 02")
        def search(q, scope="shelf"):
            return self.request("GET", "/api/lookup?" + urlencode({"q": q, "scope": scope}))["hits"]
        self.assertEqual(list(search("合成 隐藏词")), ["r1"])
        self.assertEqual(list(search("例会 出席 东区 会商")), ["a1"])
        self.assertEqual(search("_%")["a1"]["file_id"], a["files"][1]["id"])
        self.assertEqual(search("#999"), {})
        self.assertEqual(list(search("通知 02", "tasks")), ["t2"])
        self.assertEqual(list(search("#1", "tasks")), ["t1"])
        self.assertFalse(search("例会 隐藏词"))

    def test_agent_context_and_paging_no_model(self):
        import wb
        task = app.create_task_record({"title": "专项核对", "summary": "核对依据", "checklist": ["通知各方"],
                                       "auto_ai": False, "raw_notice_text": "很长的来文" * 1000})
        app.create_archive_record({"title": "资料甲", "notes_md": "会议正文"})
        app.upsert_important_record({"title": "资料乙", "content_md": "历史底数"})
        self.request("POST", "/api/memories", {"mem_key": "demo", "scope": "draft", "kind": "rule",
                                                "title": "写稿", "rule_text": "仅在写稿使用"})
        with mock.patch.dict(os.environ, {"GW_PORT": str(self.httpd.server_port)}), \
             mock.patch.object(app, "synthesize_ai_search_answer", side_effect=AssertionError("model")), \
             mock.patch.object(wb, "init_db", side_effect=AssertionError("unexpected db init")):
            def tool(name, **params):
                res = wb.handle_mcp_request({"id": 1, "jsonrpc": "2.0", "method": "tools/call",
                    "params": {"name": name, "arguments": params}})["result"]
                self.assertFalse(res["isError"], res)
                return res["content"][0]["text"]
            self.assertNotIn("写稿", tool("wb_context", target="T1"))
            raw = tool("wb_context", target="T1", scene="draft")
            for term in ("仅在写稿使用", "通知各方", "核对依据"):
                self.assertIn(term, raw)
            self.assertNotIn("很长的来文", raw)
            self.assertIn("会议正文", tool("wb_context", target="A1"))
            self.assertIn("历史底数", tool("wb_context", target="R1"))
            self.assertIn("核对依据", tool("wb_get_task", task_id=task["id"]))
            self.assertNotIn("raw_notice_text", tool("wb_list_tasks"))
            self.assertNotIn("raw_notice_text", tool("wb_search", query="核对"))
            self.assertIn("raw_notice_text", tool("wb_list_tasks", full=True))
            self.assertIn("仅在写稿使用", tool("wb_mem_brief", scene="draft"))
            self.assertNotIn("仅在写稿使用", tool("wb_mem_brief", scene="task"))
            self.assertTrue(json.loads(tool("wb_add_archive", notes_md="随手保存", quick=True,
                                            task_id=1))["archive"]["is_quick"])
        self.request("GET", "/api/agent/context?target=bad", status=400)
        self.request("GET", "/api/agent/context?target=T54", status=404)
        self.request("GET", "/api/memories/brief?scene=bad", status=400)

    def test_v42_deleted_default_categories_never_resurrect_and_fallback_works(self):
        boot = self.request("GET", "/api/bootstrap")
        self.assertEqual(boot["version"], (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip())
        self.assertNotIn("90_历史资料", boot["categories"])
        self.assertEqual(boot["default_categories"]["task"], [])
        for cat in list(app.list_physical_categories("task")):
            self.delete_category("task", cat, 200)
        self.assertEqual(app.list_physical_categories("task"), [])
        app.init_db()
        self.assertEqual(app.list_physical_categories("task"), [])
        self.assertEqual(app.get_fallback_task_category(), "未分类")
        res = self.request("POST", "/api/docs/upload", {
            "files": [{"filename": "独立材料.txt", "content_base64": "aGVsbG8="}]
        })
        rows = self.query("SELECT id, category FROM documents ORDER BY id")
        self.assertEqual(rows[-1]["category"], "未分类")
        self.assertNotIn("90_历史资料", app.list_physical_categories("task"))
        self.assertNotIn("02_省及潍坊来文", app.list_physical_categories("task"))

    def test_v42_batch_star_and_unstar_documents(self):
        self.request("POST", "/api/docs/upload", {
            "files": [{"filename": "范文A.txt", "content_base64": "56S65L6L5paH5qGjQQ=="}]
        })
        self.request("POST", "/api/docs/upload", {
            "files": [{"filename": "范文B.txt", "content_base64": "56S65L6L5paH5qGjQg=="}]
        })
        ids = [r["id"] for r in self.query("SELECT id FROM documents ORDER BY id")]
        self.request("POST", "/api/docs/batch", {"doc_ids": ids, "action": "star", "value": True})
        rows = self.query("SELECT id, is_starred FROM documents WHERE id IN (?, ?) ORDER BY id", *ids)
        self.assertEqual([r["is_starred"] for r in rows], [1, 1])
        self.request("POST", "/api/docs/batch", {"doc_ids": ids, "action": "star", "value": False})
        rows = self.query("SELECT id, is_starred FROM documents WHERE id IN (?, ?) ORDER BY id", *ids)
        self.assertEqual([r["is_starred"] for r in rows], [0, 0])
