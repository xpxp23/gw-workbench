import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import server
import workbench_progress as progress


class ProgressIntegrityTests(unittest.TestCase):
    def test_multiline_legacy_readme_round_trip(self):
        before = progress.normalize([{"time": "12-12 09:00", "text": "首行\n\n- 第二行\n## 四、不是章节"}], 3)
        encoded = "\n".join(progress.format_markdown(before, 3))
        restored = progress.parse_markdown(encoded, before, 3, "12-12 10:30")
        self.assertEqual(restored, before)
        legacy = progress.parse_markdown("- 首行", [{"time": "12-12 09:00", "text": "首行"}], 3, "12-12 10:30")
        self.assertEqual(legacy[0]["time"], "12-12 09:00")

    def test_legacy_identical_lines_remain_independently_editable(self):
        base = [{"time":"12-12 09:00","text":"相同"}] * 2
        rows = progress.serialized(base, 1)
        self.assertNotEqual(rows[0]["id"], rows[1]["id"])
        request = {"edit_progress": {**rows[1], "text": "只改第二条"}}
        after = progress.apply(base, 1, request, "")
        self.assertEqual([row["text"] for row in after], ["相同","只改第二条"])
        with self.assertRaises(progress.ProgressConflict):
            progress.apply(after, 1, request, "")

    def test_http_two_clients_keep_new_progress_and_reject_stale_writes(self):
        with TemporaryDirectory(prefix="gw-progress-") as temp:
            root = Path(temp)
            data = root / "data"
            with patch.multiple(server, BASE_DIR=root, DATA_DIR=data, DB_PATH=data / "db.sqlite",
                                CONFIG_PATH=data / "config.json", _CONFIG_CACHE=(0.0, None)):
                server.save_config({**server.DEFAULT_CONFIG, "workspace_root": str(root / "workspace"),
                                    "ai_api_base": "", "ai_api_key": ""})
                server.init_db()
                with server.ThreadingHTTPServer(("127.0.0.1", 0), server.WorkbenchHTTPRequestHandler) as http:
                    thread = threading.Thread(target=http.serve_forever, daemon=True)
                    thread.start()
                    base = "http://127.0.0.1:" + str(http.server_address[1])
                    def request(path, payload=None, method=None):
                        data_bytes = json.dumps(payload).encode() if payload is not None else None
                        req = Request(base + path, data_bytes, {"Content-Type": "application/json"}, method=method)
                        with urlopen(req, timeout=6) as response:
                            return json.load(response)
                    try:
                        created = request("/api/tasks", {"title":"合成待办", "auto_ai":False,
                                                         "progress_logs":[{"time":"12-12 09:00","text":"起稿"}]})
                        tid = created["task"]["id"]
                        uri = f"/api/tasks/{tid}"
                        current = request(uri)["task"]
                        original = current["progress_logs"][0]
                        newer = request(uri, {"append_progress":"第二人追加"}, "PUT")["task"]["progress_logs"][0]
                        changed = request(uri, {"edit_progress":{**original,"text":"起稿已修改"}}, "PUT")["task"]
                        self.assertEqual([x["text"] for x in changed["progress_logs"]], ["第二人追加","起稿已修改"])
                        with self.assertRaises(HTTPError) as cm:
                            request(uri, {"delete_progress":original}, "PUT")
                        self.assertEqual(cm.exception.code, 409)
                        with self.assertRaises(HTTPError) as cm:
                            request(uri, {"clear_progress":True,"progress_revision":current["progress_revision"]}, "PUT")
                        self.assertEqual(cm.exception.code, 409)
                        request(uri, {"delete_progress":newer}, "PUT")
                        request(uri, {"append_progress":"撤销前新增"}, "PUT")
                        restored = request(uri, {"restore_progress":{"entries":[newer]}}, "PUT")["task"]
                        self.assertEqual({x["text"] for x in restored["progress_logs"]}, {"第二人追加","起稿已修改","撤销前新增"})
                        progress_note = "带缩进的合成第一行\n\n- 保留第二行"
                        appended = request(uri, {"append_progress":progress_note}, "PUT")["task"]
                        note_id = appended["progress_logs"][0]["id"]
                        with server.db_conn() as conn:
                            folder = conn.execute("SELECT folder_rel_path FROM tasks WHERE id=?", (tid,)).fetchone()[0]
                        path = root / "workspace" / folder / "00_事项要求与进展.md"
                        stamp = path.stat().st_mtime
                        path.write_text(path.read_text(encoding="utf-8").replace("（暂无摘要）","线下新增摘要"), encoding="utf-8")
                        os.utime(path, (stamp + 2, stamp + 2))
                        request("/api/sync", {})
                        from_disk = request(uri)["task"]
                        self.assertEqual(from_disk["summary"], "线下新增摘要")
                        saved = next(x for x in from_disk["progress_logs"] if x["id"] == note_id)
                        self.assertEqual(saved["text"], progress_note)
                        stamp = path.stat().st_mtime
                        prior = path.read_text(encoding="utf-8")
                        path.write_text(prior.replace("常态化/无明确截止期","2027-02-29"), encoding="utf-8")
                        os.utime(path,(stamp+3,stamp+3))
                        request("/api/sync", {})
                        self.assertEqual(request(uri)["task"]["deadline"], "")
                        path.write_text(prior.replace("常态化/无明确截止期","2028-02-29"), encoding="utf-8")
                        os.utime(path,(stamp+4,stamp+4))
                        request("/api/sync", {})
                        self.assertEqual(request(uri)["task"]["deadline"], "2028-02-29")
                    finally:
                        http.shutdown()
                        thread.join()


if __name__ == "__main__":
    unittest.main()
