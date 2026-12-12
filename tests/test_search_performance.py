"""应用主路径回归。仅使用临时空库和合成文本：python -m unittest discover -s tests"""
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.request import ProxyHandler, Request, build_opener


class SearchPerformance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        root = Path(__file__).resolve().parents[1]
        # 不导入运行目录的服务实例，不读写已有的 data 或 workspace_files。
        for fname in list(root.glob("*.py")) + [root / "VERSION"]:
            shutil.copyfile(fname, work / fname.name)
        sys.path.insert(0, str(work))
        self.addCleanup(sys.path.remove, str(work))
        spec = importlib.util.spec_from_file_location("_test_gw_server", work / "server.py")
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)
        self.assertEqual(self.app.BASE_DIR, work.resolve())
        self.app.get_lan_ip = lambda: "127.0.0.1"
        self.app.init_db()
        self.stamp = "2026-01-01 00:00:00"

    def add_doc(self, name, content, category="专项"):
        with self.app.db_conn() as conn:
            row = conn.execute(
                "INSERT INTO documents(filename,rel_path,category,extracted_text,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?)", (name, name, category, content, self.stamp, self.stamp))
            self.app._sync_fts_doc(conn, row.lastrowid)
            conn.commit()
            return row.lastrowid

    def http(self):
        srv = self.app.ThreadingHTTPServer(("127.0.0.1", 0), self.app.WorkbenchHTTPRequestHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def get(path, payload=None, timeout=15):
            request = Request("http://127.0.0.1:%d%s" % (srv.server_port, path),
                              data=json.dumps(payload).encode() if payload is not None else None,
                              headers={"Content-Type": "application/json"})
            with build_opener(ProxyHandler({})).open(request, timeout=timeout) as res:
                return json.load(res)
        return get

    def test_context_rank_before_serialization_and_starred_attachment_order(self):
        app, stamp = self.app, self.stamp
        with app.db_conn() as c:
            for i in range(1, 19):
                title = "督办 年报" if i == 1 else "督办"
                c.execute("INSERT INTO tasks(id,title,summary,folder_rel_path,created_at,updated_at) "
                          "VALUES(?,?,'年报',?,?,?)", (i, title, f"待办/{i}", stamp, stamp))
                c.execute("INSERT INTO archives(id,title,archive_date,notes_md,folder_rel_path,created_at,updated_at) "
                          "VALUES(?,?,'2026-01-01','年报',?,?,?)", (i, title, f"存档/{i}", stamp, stamp))
                c.execute("INSERT INTO important_records(id,title,content_md,folder_rel_path,created_at,updated_at) "
                          "VALUES(?,?,'年报',?,?,?)", (i, title, f"重要/{i}", stamp, stamp))
                for j in range(3):
                    filename = f"草稿{i}-{j}.txt"
                    d = c.execute(
                        "INSERT INTO documents(task_id,filename,rel_path,doc_role,is_starred,created_at,updated_at) "
                        "VALUES(?,?,?,'draft',?,?,?)", (i, filename, filename, int(j == 1), stamp, stamp))
                    app._sync_fts_doc(c, d.lastrowid)
            c.commit()
            with mock.patch.object(app, "serialize_doc_light", wraps=app.serialize_doc_light) as doc_serialized:
                tasks, docs, archives, records = app._context_search(
                    c, ["督办", "年报"], "", app.get_workspace_root(), with_chunk=False)
                self.assertEqual(doc_serialized.call_count, 30)  # 只做入选 10 项的附件
        self.assertFalse(docs)
        self.assertEqual([r["id"] for r in tasks], [1, *range(18, 9, -1)])
        for group in (archives, records):
            self.assertEqual([r["id"] for r in group], [1, *range(18, 11, -1)])
        self.assertEqual([d["id"] for d in tasks[0]["drafted_files"]], [2, 3, 1])

    def test_context_applies_category_before_candidate_limit_with_or_without_fts(self):
        app = self.app
        body = "例行检查" + "甲" * 2100
        wanted = self.add_doc("甲.txt", body, "甲组")
        with app.db_conn() as c:
            for i in range(205):
                name = f"乙{i}.txt"
                row = c.execute(
                    "INSERT INTO documents(filename,rel_path,category,extracted_text,created_at,updated_at) "
                    "VALUES(?,?,'乙组','例行检查',?,?)", (name, name, self.stamp, self.stamp))
                app._sync_fts_doc(c, row.lastrowid)
            c.commit()
            for enabled in (app._has_fts(c), False):
                with mock.patch.object(app, "_has_fts", return_value=enabled):
                    for with_chunk in (False, True):
                        docs = app._context_search(c, ["例行检查"], "甲组", app.get_workspace_root(),
                                                   with_chunk=with_chunk)[1]
                        self.assertEqual([d["id"] for d in docs], [wanted])
                        if with_chunk:
                            self.assertEqual(docs[0]["extracted_text_chunk"], body[:2000])
                        else:
                            self.assertNotIn("extracted_text_chunk", docs[0])

    def test_context_http_reads_committed_snapshot_with_writer_active(self):
        app = self.app
        post = self.http()
        with app.db_conn() as c:
            c.execute("INSERT INTO tasks(title,folder_rel_path,created_at,updated_at) "
                      "VALUES ('已提交的例行检查','甲',?,?)", (self.stamp, self.stamp))
            c.execute("INSERT INTO agent_memories(mem_key,title,rule_text,created_at,updated_at) "
                      "VALUES ('sample','规则','示例内容',?,?)", (self.stamp, self.stamp))
            c.commit()
        stub = mock.Mock(return_value={"answer": "", "engine": "local-test"})
        with app.DB_LOCK, app.db_conn() as writer, mock.patch.object(app, "synthesize_ai_search_answer", stub):
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE tasks SET title='未提交的例行检查'")
            # 真实回环请求在另一个线程中执行：若再次申请 DB_LOCK，会超时而非通过。
            for path in ("/api/ai/search", "/api/agent/context-search"):
                response = post(path, {"query": "例行检查"}, timeout=3)
                self.assertEqual(response["engine"], "local-test")
                self.assertEqual(response["tasks"][0]["title"], "已提交的例行检查")
                self.assertIn("示例内容", stub.call_args[1]["memory_prompt"])
            writer.rollback()

    def test_compact_index_keeps_filters_and_defers_only_detail(self):
        app, get = self.app, self.http()
        with app.db_conn() as c:
            c.execute("INSERT INTO tasks(id,title,folder_rel_path,raw_notice_text,summary,created_at,updated_at) "
                      "VALUES(1,'测试','01/新任务','完整通知','摘要',?,?)", (self.stamp, self.stamp))
            c.execute("INSERT INTO documents(task_id,filename,rel_path,doc_role,created_at,updated_at) "
                      "VALUES (1,'附件.txt','01/新任务/二级/附件.txt','draft',?,?)", (self.stamp, self.stamp))
            c.commit()
        base = get("/api/bootstrap?compact=1")
        self.assertNotIn("raw_notice_text", base["tasks"][0])
        self.assertNotIn("summary", base["tasks"][0])
        self.assertTrue(base["tasks"][0]["has_notice"])
        files = base["task_file_index"]
        f = dict(zip(files["columns"], files["rows"][0]))
        self.assertEqual(f["rel_path"], "01/新任务/二级/附件.txt")
        self.assertEqual(f["filename"], "附件.txt")
        page = get("/api/tasks?view=workbench&ids=1")["tasks"][0]
        self.assertEqual(page["summary"], "摘要")
        self.assertNotIn("raw_notice_text", page)
        self.assertEqual(get("/api/tasks/1")["task"]["raw_notice_text"], "完整通知")
        for suffix in ("", "?compact=1&include_all_docs=1"):
            legacy = get("/api/bootstrap" + suffix)
            self.assertEqual(legacy["tasks"][0]["raw_notice_text"], "完整通知")
            self.assertEqual(legacy["tasks"][0]["drafted_files"][0]["filename"], "附件.txt")
            self.assertEqual(len(legacy["documents"]), 1)
            self.assertEqual(legacy["state_hash"], base["state_hash"])

    def test_exact_cjk_title_literal_and_late_excerpt(self):
        first = self.add_doc("A.txt", "会议纪要，甲组。")
        self.add_doc("B.txt", "会议纪要，乙组。")
        self.add_doc("C.txt", "审查意见和查核程序")
        self.add_doc("D.txt", "年度汇总。" * 3600 + "尾部独词")
        self.add_doc("2026_11.17会议.txt", "第11.17会议记录；进度 30%")
        search = self.app.execute_search
        self.assertEqual([d["id"] for d in search("会议 甲", limit=1)[1]], [first])
        self.assertFalse(search("审查核")[1])
        self.assertIn("尾部独词", search("尾部独词")[1][0]["snippet"])
        self.assertEqual(len(search("11.17会议")[1]), 1)
        self.assertEqual(len(search("%")[1]), 1)
        self.assertFalse(search("专项", scope="title")[1])
        self.assertEqual(len(search("会议", scope="title")[1]), 1)
        self.assertFalse(search("会议", category="别组")[1])
        self.assertEqual([d["id"] for d in search("会议 甲", compact=True)[1]], [first])

    def test_fts_rebuilds_legacy_and_equal_count_mismatch(self):
        app = self.app
        doc_id = self.add_doc("正文.txt", "迁移前的正文")
        with app.db_conn() as c:
            if not app._has_fts(c):
                self.skipTest("SQLite 无 FTS5，降级路径由其他用例覆盖")
            c.execute("DELETE FROM documents_fts")
            c.execute("INSERT INTO documents_fts(rowid,doc_id,filename) VALUES(70,?,?)", (doc_id, "旧文件"))
            c.execute("UPDATE workbench_state SET fts_version=3")
            c.commit()
        for _ in range(2):
            app.init_db()
            self.assertEqual(len(app.execute_search("迁移前")[1]), 1)
            with app.db_conn() as c:
                self.assertEqual([tuple(r) for r in c.execute("SELECT rowid,doc_id FROM documents_fts")],
                                 [(doc_id, doc_id)])
                # 第二轮模拟行数相同但 ID 错位。
                c.execute("UPDATE documents_fts SET doc_id=9999 WHERE rowid=?", (doc_id,))
                c.commit()
        app.init_db()
        with app.db_conn() as c:
            c.execute("UPDATE documents SET extracted_text='重写后的正文' WHERE id=?", (doc_id,))
            app._sync_fts_doc(c, doc_id)
            c.commit()
        self.assertFalse(app.execute_search("迁移前")[1])
        self.assertTrue(app.execute_search("重写后")[1])

    def test_no_fts5_falls_back_for_search_and_removal(self):
        class NoModule(sqlite3.Cursor):
            def execute(self, sql, *args):
                if "using fts5" in sql.lower():
                    raise sqlite3.OperationalError("no such module: fts5")
                return super().execute(sql, *args)

        class Conn(sqlite3.Connection):
            def cursor(self):
                return super().cursor(factory=NoModule)

        app = self.app
        app.DB_PATH = app.DATA_DIR / "nofts.db"
        app.save_config({**app.load_config(), "workspace_root": "workspace-nofts"})
        connect = sqlite3.connect
        with mock.patch.object(sqlite3, "connect", lambda *a, **k: connect(*a, factory=Conn, **k)):
            app.init_db()
            specimen = app.get_workspace_root() / app.DEFAULT_TASK_CATEGORY / "例行样本.txt"
            specimen.write_text("签批测试", encoding="utf-8")
            self.assertEqual(app.sync_filesystem(force=True)["added"], 1)
            self.assertEqual(len(app.execute_search("签批")[1]), 1)
            specimen.rename(app.BASE_DIR / "moved.txt")
            self.assertEqual(app.sync_filesystem(force=True)["removed"], 1)
            self.assertFalse(app.execute_search("签批")[1])

    def test_many_owners_and_legacy_sqlite_without_getlimit(self):
        app = self.app
        self.assertEqual([len(b) for b in app._id_batches(object(), list(range(1001)))], [400, 400, 201])
        with app.db_conn() as c:
            c.executemany("INSERT INTO archives(title,archive_date,folder_rel_path,created_at,updated_at) "
                          "VALUES (?,'2026-01-01',?,?,?)",
                          [(f"资料{i}", f"arc/{i}", self.stamp, self.stamp) for i in range(1001)])
            c.executemany("INSERT INTO important_records(title,folder_rel_path,created_at,updated_at) "
                          "VALUES (?,?,?,?)",
                          [(f"资料{i}", f"rec/{i}", self.stamp, self.stamp) for i in range(1001)])
            c.commit()
        original = app.get_db

        def legacy():
            conn = original()
            if hasattr(conn, "setlimit"):
                conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
            return conn

        with mock.patch.object(app, "get_db", legacy):
            for compact in (False, True):
                for limit in (5, 1000):
                    _, _, archives, records = app.execute_search("资料", limit=limit, compact=compact)
                    self.assertEqual((len(archives), len(records)), (limit, limit))
            self.assertFalse(app.execute_search("这是零命中")[2])

    def test_paired_revision_same_timestamp_change_and_rollback(self):
        app, get = self.app, self.http()
        with app.db_conn() as c:
            c.execute("INSERT INTO tasks(title,folder_rel_path,created_at,updated_at) VALUES ('甲','01/',?,?)",
                      (self.stamp, self.stamp))
            c.commit()
        first = get("/api/bootstrap")
        self.assertEqual(first["state_hash"], get("/api/state-hash")["hash"])
        with app.db_conn() as c:
            c.execute("UPDATE tasks SET title='乙'")
            c.rollback()
        self.assertEqual(first["state_hash"], get("/api/state-hash")["hash"])
        with app.db_conn() as c:
            c.execute("UPDATE tasks SET title='乙'")
            c.commit()
        second = get("/api/bootstrap")
        self.assertEqual(second["tasks"][0]["title"], "乙")
        self.assertNotEqual(first["state_hash"], second["state_hash"])
        self.assertEqual(second["state_hash"], get("/api/state-hash")["hash"])
        app.save_config({**app.load_config(), "lan_notice": "新公告"})
        self.assertNotEqual(second["state_hash"], get("/api/state-hash")["hash"])


if __name__ == "__main__":
    unittest.main()
