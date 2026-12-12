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
