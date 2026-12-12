"""旧稿检索、复制：真实回环服务、隔离临时库，不需要 Playwright。"""
import unittest
from unittest import mock
from urllib.parse import quote

import test_search_performance as fixtures


class ReferenceWorkflow(unittest.TestCase):
    setUp = fixtures.SearchPerformance.setUp
    http = fixtures.SearchPerformance.http

    def seed(self):
        app = self.app
        old = app.create_task_record({
            "title": "春季绿化工作纪要", "auto_ai": False, "status": "archived",
            "files": [{"filename": "春季绿化工作纪要参考旧稿.txt", "doc_role": "draft",
                       "raw_bytes": ("春季绿化工作纪要" + "草" * 300 + "Search_ME_底稿%").encode()}],
        })
        current = app.create_task_record({
            "title": "关于开展春季绿化工作纪要报送的通知", "auto_ai": False,
            "files": [{"filename": "本事项春季绿化工作纪要.txt", "doc_role": "draft",
                       "raw_bytes": "春季绿化工作纪要".encode()}],
        })
        return current["id"], old["drafted_files"][0]["id"]

    def test_filter_roles_and_rank_before_limit_even_without_fts(self):
        task, old = self.seed()
        get = self.http()
        route = "/api/tasks/%s/references" % task
        self.assertEqual([row["id"] for row in get(route)["reference_docs"]], [old])
        with self.app.db_conn() as c:
            for i in range(810):
                name = ("无关来文%d.txt" if i < 405 else "其他旧稿%d.txt") % i
                c.execute("INSERT INTO documents(filename,rel_path,doc_role,extracted_text,is_starred,"
                          "created_at,updated_at) VALUES(?,?,?,?,1,?,?)",
                          (name, name, "incoming" if i < 405 else "draft", "其余内容", self.stamp, self.stamp))
            c.execute("INSERT INTO documents(filename,rel_path,doc_role,created_at,updated_at)"
                      " VALUES('春季绿化工作纪要.png','图.png','draft',?,?)", (self.stamp, self.stamp))
            c.commit()
            enabled = self.app._has_fts(c)
        for mode in (enabled, False):
            with mock.patch.object(self.app, "_has_fts", return_value=mode):
                for q in ("", "春季绿化", "search_me_底稿%", "春季 纪要"):
                    data = get(route + "?q=" + quote(q))
                    self.assertEqual([row["id"] for row in data["reference_docs"]], [old])
                    self.assertIn("rel_path", data["reference_docs"][0])
                self.assertEqual(get(route + "?q=" + quote("不相关文件"))["reference_docs"], [])
        with self.app.DB_LOCK, self.app.db_conn() as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE documents SET doc_role='incoming' WHERE id=?", (old,))
            self.assertEqual(get(route, timeout=3)["reference_docs"][0]["id"], old)
            writer.rollback()

    def test_copy_repeated_and_identical_incoming_never_reclassified(self):
        task, old = self.seed()
        get = self.http()
        old_doc = get("/api/docs/%d/preview" % old)["document"]
        source = self.app.get_workspace_root() / old_doc["rel_path"]
        target = self.app.create_task_record({
            "title": "同名来文", "auto_ai": False,
            "files": [{"filename": source.name, "doc_role": "incoming", "raw_bytes": source.read_bytes()}],
        })
        route = "/api/tasks/%s/copy-doc" % target["id"]
        first = get(route, {"source_doc_id": old})
        again = get(route, {"source_doc_id": old})
        self.assertTrue(again["already_present"])
        self.assertEqual(first["document"]["id"], again["document"]["id"])
        self.assertEqual(len(again["task"]["drafted_files"]), 1)
        self.assertEqual(len(again["task"]["incoming_files"]), 1)
        self.assertNotEqual(again["document"]["id"], old)
        self.assertEqual(source.read_bytes(), (self.app.get_workspace_root() / again["document"]["rel_path"]).read_bytes())


if __name__ == "__main__":
    unittest.main()
