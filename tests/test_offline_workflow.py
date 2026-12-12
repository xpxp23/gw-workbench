"""A local-only affirmative workflow: ingest, find, preview, export, download."""
import base64
import io
import json
import threading
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.request import Request, urlopen
from xml.etree import ElementTree

import server


class OfflineWorkflowTests(unittest.TestCase):
    def test_upload_search_docx_export_and_ledger_without_model(self):
        with TemporaryDirectory(prefix="gw-offline-test-") as temp:
            root = Path(temp)
            data = root / "data"
            with patch.multiple(server, BASE_DIR=root, DATA_DIR=data, DB_PATH=data / "db.sqlite",
                                CONFIG_PATH=data / "config.json", _CONFIG_CACHE=(0.0, None)), patch.object(
                                    server, "get_lan_ip", return_value="127.0.0.1"):
                server.save_config({**server.DEFAULT_CONFIG, "workspace_root": str(root / "workspace"),
                                    "ai_api_base": "", "ai_api_key": "", "xkl_gw_cli": ""})
                server.init_db()
                with server.ThreadingHTTPServer(("127.0.0.1", 0), server.WorkbenchHTTPRequestHandler) as http:
                    worker = threading.Thread(target=http.serve_forever, daemon=True)
                    worker.start()
                    base = f"http://127.0.0.1:{http.server_address[1]}"

                    def call(path, value=None, raw=False):
                        body = json.dumps(value).encode() if value is not None else None
                        rq = Request(base + path, body, {"Content-Type":"application/json"})
                        with urlopen(rq, timeout=12) as resp:
                            return resp.read() if raw else json.load(resp)

                    try:
                        task = call("/api/tasks", {"title":"验收模拟任务", "auto_ai":False,
                                                  "summary":"工作流对照标记"})["task"]
                        self.assertTrue(task["id"])
                        text = "# 合成验收\n\n中文流程专用标记。\n"
                        doc = call("/api/docs/upload", {
                            "files":[{"filename":"合成验收.md",
                                      "content_base64":base64.b64encode(text.encode()).decode()}],
                        })["documents"][0]
                        found = call("/api/search?" + urllib.parse.urlencode({"q":"中文流程专用标记","scope":"full"}))
                        self.assertIn(doc["id"], {item["id"] for item in found["documents"]})
                        result = call(f"/api/docs/{doc['id']}/format-gw", {"mode":"report"})
                        self.assertTrue(result["ok"])
                        docx = call(f"/api/docs/{result['document']['id']}/download", raw=True)
                        with zipfile.ZipFile(io.BytesIO(docx)) as z:
                            self.assertIsNone(z.testzip())
                            xml = z.read("word/document.xml")
                        self.assertIn("中文流程专用标记", "".join(ElementTree.fromstring(xml).itertext()))
                        ledger = call("/api/export/ledger?format=csv", raw=True).decode("utf-8-sig")
                        self.assertIn("验收模拟任务", ledger)
                        self.assertEqual(call(f"/api/docs/{doc['id']}/download", raw=True), text.encode())
                    finally:
                        http.shutdown()
                        worker.join()


if __name__ == "__main__":
    unittest.main()
