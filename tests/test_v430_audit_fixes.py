"""4.3.0 深度审查修复项专项回归测试（全离线，不触碰真实打印机或业务目录）。"""
import contextlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import gw_runtime
import server


class V430AuditFixesTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="gw-v430-fix-")))
        self.root = self.base / "workspace"
        self.root.mkdir()
        private_preview = self.base.resolve() / "private-preview"
        private_preview.mkdir(mode=0o700)
        stack.enter_context(mock.patch.object(server, "_external_preview_parent", return_value=private_preview))
        stack.enter_context(mock.patch.object(server, "_ensure_external_preview_timer"))
        stack.enter_context(mock.patch.multiple(
            server,
            DATA_DIR=self.base,
            DB_PATH=self.base / "test.db",
            CONFIG_PATH=self.base / "config.json",
            _STAGING_SESSIONS={},
            _TRAY_LAUNCHER=gw_runtime.TrayLauncher(),
            _PRINT_PREVIEW_CACHE={},
            _PRINT_ACTIVE=set(),
            _WORKSPACE_BINDING=None,
        ))
        server.save_config({"workspace_root": str(self.root), "categories": ["示例"]})
        server.init_db()
        self.ws = server._workspace_id(self.root)
        self.addCleanup(self._cleanup_previews)

    def _cleanup_previews(self):
        with server._STAGING_LOCK:
            server._prune_staging_sessions(float("inf"))

    def _start_server(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.WorkbenchHTTPRequestHandler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join, 2)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def _post_json(self, port, path, payload):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            body = json.dumps(payload).encode("utf-8")
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status, data
        finally:
            conn.close()

    def test_office_preview_reuses_same_source_across_settings_but_blocks_changed_source(self):
        pdf = self.base / "正文.pdf"
        docx = self.base / "附件1.docx"
        ofd = self.base / "附件2.ofd"
        pdf.write_bytes(b"%PDF-1.4 main")
        docx.write_bytes(b"docx-content-v1")
        ofd.write_bytes(b"ofd-content")

        calls = []

        def fake_run(cmd, **kwargs):
            if cmd[0] == "mock-lo":
                out = Path(cmd[cmd.index("--outdir") + 1])
                (out / (docx.stem + ".pdf")).write_bytes(b"%PDF-1.4 converted")
                return subprocess.CompletedProcess(cmd, 0)
            self.assertEqual(cmd[0], "lp")
            calls.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"request id is mock-q-{len(calls)} (1 file(s))", stderr=""
            )

        with mock.patch.object(server.shutil, "which", side_effect=lambda name: "mock-lo" if name in ("soffice", "libreoffice") else "mock-lp"), \
             mock.patch.object(server.subprocess, "run", side_effect=fake_run):
            specs = [
                {"kind": "external", "abs_path": str(pdf.resolve())},
                {"kind": "external", "abs_path": str(docx.resolve())},
                {"kind": "external", "abs_path": str(ofd.resolve())},
            ]
            scope = {"session_token": "office-preview-v430", "workspace_id": self.ws, "revision": 1}
            server._STAGING_SESSIONS[(scope["session_token"], self.ws)] = {
                "revision": 1, "specs": specs, "closed": False, "ts": time.time(),
            }
            req1 = {**scope, "printer": "mock-q", "copies": 1, "media": "A4", "duplex": "one-sided",
                    "allow_partial": False, "workspace_id": self.ws, "items": specs}
            pf1 = server._print_preflight(req1, self.root)
            self.assertTrue(pf1["can_print"])
            doc_sha = pf1["items"][1]["sha256"]
            prev = server._print_convert({
                **req1,
                "review_id": pf1["review_id"],
                "batch_id": pf1["batch_id"],
                "item": {**specs[1], "expected_sha256": doc_sha,
                         "preview_grant": pf1["items"][1]["preview_grant"]},
            }, self.root)
            server._PRINT_PREVIEW_CACHE[prev["preview_token"]]["viewed"] = True

            # Re-preflight with copies=2, duplex=two-sided-long-edge, allow_partial=True (excluding OFD)
            req2 = {**scope, "printer": "mock-q", "copies": 2, "media": "A4", "duplex": "two-sided-long-edge",
                    "allow_partial": True, "workspace_id": self.ws, "items": specs}
            pf2 = server._print_preflight(req2, self.root)
            submit_items = [
                {**specs[0], "expected_sha256": pf2["items"][0]["sha256"]},
                {**specs[1], "expected_sha256": pf2["items"][1]["sha256"],
                 "preview_confirmed": True, "preview_token": prev["preview_token"],
                 "preview_sha256": prev["preview_sha256"]},
                {**specs[2], "expected_sha256": pf2["items"][2]["sha256"]},
            ]
            res = server._print_submit({
                **req2,
                "batch_id": pf2["batch_id"],
                "review_id": pf2["review_id"],
                "excluded_keys": [pf2["items"][2]["key"]],
                "items": submit_items,
            }, self.root)
            self.assertEqual(res["status"], "sent_selected")
            self.assertEqual(len(calls), 4)  # 2 copies * 2 printable files

            # 纸型只作为作业参数；同窗口、同源版本仍可使用已经核对过的原稿 PDF。
            req3 = {**req2, "media": "A3", "items": submit_items}
            pf3 = server._print_preflight(req3, self.root)
            self.assertTrue(pf3["items"][1]["preview_valid"])
            def approved(request, pf, items):
                return {**request, "batch_id": pf["batch_id"], "review_id": pf["review_id"],
                        "excluded_keys": [pf["items"][2]["key"]], "items": items}

            res = server._print_submit(approved(req3, pf3, submit_items), self.root)
            self.assertEqual(res["status"], "sent_selected")
            self.assertEqual(len(calls), 8)
            self.assertTrue(all("media=A3" in cmd for cmd in calls[-4:]))

            # 原件不同，旧版面的 PDF 不得借新预检混入整套。
            docx.write_bytes(b"docx-content-v2")
            pf4 = server._print_preflight(req3, self.root)
            self.assertFalse(pf4["items"][1]["preview_valid"])
            changed = list(submit_items)
            changed[1] = {**changed[1], "expected_sha256": pf4["items"][1]["sha256"]}
            with self.assertRaises(server._PrintBlocked) as cm:
                server._print_submit(approved(req3, pf4, changed), self.root)
            self.assertEqual(cm.exception.payload["blocked_reason"], "preview_mismatch")
            self.assertEqual(len(calls), 8)

    def test_tray_launch_drains_large_stderr_without_deadlock_and_kills_timeout_orphan(self):
        port = self._start_server()
        # 1) Child signals ready then writes 256KB (>64KB pipe buffer) to stderr and exits cleanly
        noisy_script = self.base / "noisy_tray.py"
        done_flag = self.base / "noisy_done.txt"
        noisy_script.write_text(
            "import json, os, sys, time, urllib.request\n"
            "args = sys.argv\n"
            "port = int(args[args.index('--port') + 1])\n"
            "sess = args[args.index('--session') + 1]\n"
            "ws = args[args.index('--workspace') + 1]\n"
            "launch = args[args.index('--launch-id') + 1]\n"
            "body = json.dumps({'session_token': sess, 'workspace_id': ws, 'launch_id': launch, 'pid': os.getpid(), 'toolkit': 'gtk3'}).encode()\n"
            "req = urllib.request.Request(f'http://127.0.0.1:{port}/api/local/tray/ready', data=body, headers={'Content-Type': 'application/json'})\n"
            "urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5).read()\n"
            "sys.stderr.write('W' * (256 * 1024))\n"
            "sys.stderr.flush()\n"
            f"open({str(done_flag)!r}, 'w').write('ok')\n"
            "time.sleep(0.75)\n",
            encoding="utf-8",
        )

        real_popen = subprocess.Popen

        def launch_noisy(cmd, **kwargs):
            cmd = [cmd[0], str(noisy_script)] + cmd[2:]
            return real_popen(cmd, **kwargs)

        with mock.patch.object(server, "_staging_capabilities", return_value={"native_tray": True}), \
             mock.patch.object(server.subprocess, "Popen", side_effect=launch_noisy):
            status, data = self._post_json(port, "/api/local/tray/launch", {
                "session_token": "tok_noisy_1", "workspace_id": self.ws
            })
        self.assertEqual(status, 200)
        self.assertTrue(data["ready"])
        deadline = time.monotonic() + 3.0
        while not done_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(done_flag.exists(), "tray child deadlocked on stderr pipe!")

        # 2) Hanging child that never signals ready gets terminated on 504 timeout
        hung_script = self.base / "hung_tray.py"
        hung_script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
        spawned = []

        def launch_hung(cmd, **kwargs):
            cmd = [cmd[0], str(hung_script)] + cmd[2:]
            proc = real_popen(cmd, **kwargs)
            spawned.append(proc)
            return proc

        with mock.patch.object(server, "_staging_capabilities", return_value={"native_tray": True}), \
             mock.patch.object(server.subprocess, "Popen", side_effect=launch_hung):
            status, data = self._post_json(port, "/api/local/tray/launch", {
                "session_token": "tok_hung_1", "workspace_id": self.ws
            })
        self.assertEqual(status, 504)
        self.assertFalse(data["ready"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll(), "orphan tray process was not terminated on 504")

    def test_local_open_allows_registered_external_staging_file_and_blocks_arbitrary_path(self):
        port = self._start_server()
        ext_file = self.base / "外部公文.ofd"
        other_file = self.base / "未注册.ofd"
        unknown_file = self.base / "未知格式.dat"
        inert_shortcut = self.base / "示例快捷方式.lnk"
        inert_program = self.base / "示例扩展名.exe"
        ext_file.write_bytes(b"synthetic-ofd-data")
        other_file.write_bytes(b"unregistered")
        unknown_file.write_bytes(b"unknown")
        inert_shortcut.write_bytes(b"plain fixture; not a shortcut")
        inert_program.write_bytes(b"plain fixture; not a program")

        scope = {"session_token": "sess_ext_1", "workspace_id": self.ws}
        st, data = self._post_json(port, "/api/local/staging/sync", {
            **scope, "expected_revision": 0, "operations": [
                {"op": "add", "item": {"kind": "external", "abs_path": str(p)}}
                for p in [ext_file, unknown_file, inert_shortcut, inert_program]
            ],
        })
        self.assertEqual(st, 200, data)
        self.assertEqual([x["external_preview"] for x in data["items"]], [True, False, False, False])
        rev = data["revision"]
        request = lambda p, op="file": {**scope, "expected_revision": rev, "type": op, "staging_key": "ext:" + str(p.resolve())}
        launched = []
        class DummyProc:
            def wait(self):
                return 0

        def fake_popen(cmd, **kwargs):
            launched.append(cmd)
            return DummyProc()

        def fake_startfile(p):
            launched.append(["startfile", p])

        with mock.patch.object(server.shutil, "which", return_value="/test/reader"), \
             mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(server.os, "startfile", side_effect=fake_startfile, create=True):
            st, data = self._post_json(port, "/api/local/open", request(ext_file))
            self.assertEqual(st, 200, data)
            self.assertTrue(data["ok"] and data["launched"] and data["preview_copy"])
            preview = Path(launched[-1][-1])
            self.assertNotEqual(preview, ext_file)
            self.assertEqual(preview.suffix, ".ofd")
            self.assertEqual(preview.read_bytes(), ext_file.read_bytes())
            self.assertEqual(1, len(launched))

            for p, expected in [(other_file, 404), (unknown_file, 415), (inert_shortcut, 415), (inert_program, 415)]:
                with self.subTest(p=p.name):
                    st, data = self._post_json(port, "/api/local/open", request(p))
                    self.assertEqual(st, expected, data)
                    if expected == 415:
                        self.assertTrue(data["can_reveal"])
            self.assertEqual(1, len(launched))

            st, data = self._post_json(port, "/api/local/open", request(inert_shortcut, "folder"))
            self.assertEqual(st, 200, data)
            self.assertTrue(data["launched"])
            self.assertFalse(data["preview_copy"])
            self.assertIn(launched[-1][0], ["explorer", "peony", "open"])
            self.assertEqual(2, len(launched))

            for fields, expected in [
                ({"workspace_id": "wrong-ws"}, 409),
                ({"expected_revision": rev + 1}, 409),
                ({"rel_path": str(ext_file)}, 400),
            ]:
                st, data = self._post_json(port, "/api/local/open", {**request(ext_file), **fields})
                self.assertEqual(st, expected, data)
            ext_file.write_bytes(b"changed file fixture")
            st, data = self._post_json(port, "/api/local/open", request(ext_file))
            self.assertEqual(st, 409, data)
            st, _ = self._post_json(port, "/api/local/staging/sync", {**scope, "closed": True})
            self.assertEqual(st, 200)
            st, data = self._post_json(port, "/api/local/open", request(ext_file))
            self.assertEqual(st, 410, data)
            self.assertEqual(2, len(launched))

    def test_local_open_checks_session_after_preparing_external_copy(self):
        port = self._start_server()
        source = self.base / "外部材料.pdf"
        source.write_bytes(b"%PDF-1.4 synthetic")
        scope = {"session_token": "close_during_prepare", "workspace_id": self.ws}
        st, data = self._post_json(port, "/api/local/staging/sync", {
            **scope, "expected_revision": 0, "operations": [
                {"op": "add", "item": {"kind": "external", "abs_path": str(source)}},
            ],
        })
        self.assertEqual(st, 200, data)
        prepare = server._prepare_external_open_copy
        previews = []

        def prepare_then_close(path, identity):
            result = prepare(path, identity)
            previews.append(result[0])
            close_status, payload = self._post_json(port, "/api/local/staging/sync", {**scope, "closed": True})
            self.assertEqual(close_status, 200, payload)
            return result

        with mock.patch.object(server, "_prepare_external_open_copy", side_effect=prepare_then_close), \
             mock.patch.object(server.subprocess, "Popen") as popen, \
             mock.patch.object(server.os, "startfile", create=True) as startfile:
            st, data = self._post_json(port, "/api/local/open", {
                **scope, "type": "file", "staging_key": "ext:" + str(source.resolve()), "expected_revision": data["revision"],
            })
            self.assertEqual(st, 409, data)
            self.assertFalse(previews[0].exists())
            popen.assert_not_called()
            startfile.assert_not_called()

    def test_desktop_shell_captures_stderr_to_log_and_respects_timeout_env(self):
        fake_shell = self.base / "gw_desktop.py"
        fake_shell.write_text("import sys; sys.stderr.write('mock-webkit-error\\n'); sys.exit(1)\n", encoding="utf-8")
        with mock.patch.multiple(gw_runtime, BASE_DIR=self.base, DATA_DIR=self.base / "data"), \
             mock.patch.dict(os.environ, {"GW_DESKTOP_TIMEOUT": "3"}):
            ok = gw_runtime._open_desktop(8765)
        self.assertFalse(ok)
        log_path = self.base / "data" / "desktop_shell.log"
        self.assertTrue(log_path.is_file())
        self.assertIn("mock-webkit-error", log_path.read_text(encoding="utf-8"))


    def test_external_preview_copy_preserves_sanitized_filename_and_tray_default_timeout(self):
        source = self.base / "2026年防汛工作汇报.docx"
        source.write_bytes(b"synthetic docx body")
        identity = server._external_open_identity(source)
        snap, claim = server._prepare_external_open_copy(source, identity)
        try:
            self.assertEqual(snap.name, "2026年防汛工作汇报.docx")
            self.assertEqual(snap.read_bytes(), b"synthetic docx body")
        finally:
            server._finish_external_preview(snap, claim, False)
        self.assertFalse(snap.exists())
        self.assertGreaterEqual(gw_runtime.TrayLauncher().timeout, 9.0)


if __name__ == "__main__":
    unittest.main()
