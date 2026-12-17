import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import server


class TestV43AuditAndStaging(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gw_v43_test_"))
        self.orig_data_dir = server.DATA_DIR
        self.orig_db_path = server.DB_PATH
        self.orig_config_path = server.CONFIG_PATH
        server.DATA_DIR = self.tmp / "data"
        server.DATA_DIR.mkdir(parents=True, exist_ok=True)
        server.DB_PATH = server.DATA_DIR / "workbench.db"
        server.CONFIG_PATH = server.DATA_DIR / "config.json"
        self.ws_root = self.tmp / "workspace_files"
        self.ws_root.mkdir(parents=True, exist_ok=True)
        server.save_config({
            "workspace_root": str(self.ws_root),
            "port": 0,
            "categories": ["01_综合", "02_综合", "03_党建"],
        })
        server.init_db()

        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.WorkbenchHTTPRequestHandler)
        self.port = self.httpd.server_address[1]
        self.srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server.DATA_DIR = self.orig_data_dir
        server.DB_PATH = self.orig_db_path
        server.CONFIG_PATH = self.orig_config_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method: str, path: str, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        ctype = resp.getheader("Content-Type", "")
        conn.close()
        if "application/json" in ctype:
            return status, json.loads(data.decode("utf-8"))
        return status, data

    def _insert_doc(self, rel_path: str, content: bytes, category="01_综合", task_id=None, archive_id=None, record_id=None):
        abs_p = self.ws_root / rel_path
        abs_p.parent.mkdir(parents=True, exist_ok=True)
        abs_p.write_bytes(content)
        st = abs_p.stat()
        with server.db_conn() as conn:
            cur = conn.execute(
                """INSERT INTO documents
                   (task_id, archive_id, record_id, category, filename, rel_path, doc_role, file_size, mtime, content_hash, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'reference', ?, ?, ?, datetime('now','localtime'), datetime('now','localtime'))""",
                (task_id, archive_id, record_id, category, abs_p.name, rel_path, st.st_size, st.st_mtime, server._file_content_sig(abs_p)),
            )
            doc_id = cur.lastrowid
            conn.commit()
        return doc_id, abs_p

    # 1. 暂存会话 + 工作区严格隔离 + 外部文件同步进入批打
    def test_01_staging_session_and_workspace_isolation_with_external_file(self):
        d1, _ = self._insert_doc("01_综合/doc1.pdf", b"%PDF-1.4 one")
        d2, _ = self._insert_doc("01_综合/doc2.pdf", b"%PDF-1.4 two")
        ext_file = self.tmp / "external_notice.pdf"
        ext_file.write_bytes(b"%PDF-1.4 external")
        ws_id = server._workspace_id(self.ws_root)

        st, r_a = self._req("POST", "/api/local/staging/sync", {
            "session_token": "tab_A",
            "workspace_id": ws_id,
            "items": [{"kind": "doc", "doc_id": d1}, {"kind": "external", "abs_path": str(ext_file)}],
        })
        self.assertEqual(st, 200)
        self.assertEqual(len(r_a["items"]), 2)

        # 另一个标签页 tab_B 写入不会影响 tab_A
        st, _ = self._req("POST", "/api/local/staging/sync", {
            "session_token": "tab_B",
            "workspace_id": ws_id,
            "items": [{"kind": "doc", "doc_id": d2}],
        })
        self.assertEqual(st, 200)

        # 关闭 tab_B 不应影响 tab_A
        self._req("POST", "/api/local/staging/sync", {
            "session_token": "tab_B",
            "workspace_id": ws_id,
            "closed": True,
        })
        st, get_a = self._req("GET", f"/api/local/staging?session=tab_A&workspace_id={ws_id}")
        self.assertEqual(st, 200)
        self.assertEqual([x["filename"] for x in get_a["items"]], ["doc1.pdf", "external_notice.pdf"])

        # 不同 workspace_id 也完全隔离
        st, get_other_ws = self._req("GET", "/api/local/staging?session=tab_A&workspace_id=ws_2")
        self.assertEqual(st, 409)
        self.assertTrue(get_other_ws["closed"])
        self.assertTrue(get_other_ws["workspace_mismatch"])

        # 外部文件可正常进入 preflight
        st, pf = self._req("POST", "/api/local/print/preflight", {
            "items": [{"kind": "doc", "doc_id": d1}, {"kind": "external", "abs_path": str(ext_file)}],
        })
        self.assertEqual(st, 200)
        self.assertTrue(pf["can_print"])
        self.assertEqual(len(pf["items"]), 2)
        self.assertTrue(all(x.get("sha256") for x in pf["items"]))

    # 2. 原生拖柄路径解析 & 无 fcntl 硬依赖 & 托盘失败不误报就绪
    def test_02_resolve_paths_and_tray_honest_readiness(self):
        d1, p1 = self._insert_doc("01_综合/drag_me.pdf", b"%PDF-1.4 drag")
        st, res = self._req("POST", "/api/local/resolve-paths", {"doc_ids": [d1, 999999]})
        self.assertEqual(st, 200)
        self.assertEqual(res["paths"], [str(p1)])
        self.assertEqual(len(res["missing"]), 1)

        # gw_tray.py 不应包含顶层 import fcntl
        tray_src = (Path(__file__).resolve().parent.parent / "gw_tray.py").read_text(encoding="utf-8")
        self.assertIn("except ImportError:\n    fcntl = None", tray_src)

        # 缺少 session_token 应返回 400
        st, res = self._req("POST", "/api/local/tray/launch", {})
        self.assertEqual(st, 400)
        self.assertFalse(res.get("ready"))

    # 3. 批打：缺件阻断、版本锁阻断、未核对 Office 阻断、预览确认后打印、真正按套依次提交 vs 逐份提交
    def test_03_batch_print_safety_and_collated_sets(self):
        d1, p1 = self._insert_doc("01_综合/正文.pdf", b"%PDF-1.4 main")
        d2, p2 = self._insert_doc("01_综合/附件1.pdf", b"%PDF-1.4 att1")
        d_doc, p_doc = self._insert_doc("01_综合/请示.docx", b"PK\x03\x04fake-docx")

        # 3a. 缺件默认阻止整批
        st, res = self._req("POST", "/api/local/print", {
            "items": [{"kind": "doc", "doc_id": d1}, {"kind": "doc", "doc_id": 888888}],
        })
        self.assertEqual(st, 409)
        self.assertEqual(res["blocked_reason"], "missing_files")
        self.assertEqual(len(res["missing"]), 1)

        # 3b. 预检后文件被改动 -> version_mismatch 阻止整批
        _, pf = self._req("POST", "/api/local/print/preflight", {"items": [{"kind": "doc", "doc_id": d1}]})
        old_sig = pf["items"][0]["sha256"]
        p1.write_bytes(b"%PDF-1.4 main-MODIFIED")
        st, res = self._req("POST", "/api/local/print", {
            "items": [{"kind": "doc", "doc_id": d1, "expected_sha256": old_sig}],
        })
        self.assertEqual(st, 409)
        self.assertEqual(res["blocked_reason"], "version_mismatch")

        # 3c. 模拟 lp 与 soffice：验证按套依次提交、逐份提交、以及 Office 预览锁版
        lp_calls = []

        def fake_which(cmd):
            if cmd in ("lp", "soffice"):
                return f"/usr/bin/{cmd}"
            return None

        def fake_run(cmd, *args, **kwargs):
            if cmd[0].endswith("soffice"):
                outdir = Path(cmd[cmd.index("--outdir") + 1])
                (outdir / "请示.pdf").write_bytes(b"%PDF-1.4 converted-office")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
            if cmd[0] == "lp":
                lp_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="request id is MOCK-1", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(server.shutil, "which", side_effect=fake_which), \
             mock.patch.object(server.subprocess, "run", side_effect=fake_run):
            # 未做预览确认的 docx 绝不提交 lp，且默认 409 阻止整批以防打出残套
            st, res = self._req("POST", "/api/local/print", {
                "items": [{"kind": "doc", "doc_id": d_doc}],
                "copies": 1,
            })
            self.assertEqual(st, 409)
            self.assertEqual(res["blocked_reason"], "incomplete_set")
            self.assertEqual(lp_calls, [])

            # 批号、预检摘要和选项绑定；未读 PDF 或未明确确认都不能进入队列。
            cfg = {"printer": "MOCK", "copies": 2, "set_mode": "collated_sets"}
            specs = [{"kind": "doc", "doc_id": n} for n in (d1, d2, d_doc)]
            ws_id = server._workspace_id(self.ws_root)
            scope = {"workspace_id": ws_id, "session_token": "print-preview-test", "revision": 1}
            with server._STAGING_LOCK:
                server._STAGING_SESSIONS[(scope["session_token"], ws_id)] = {
                    "revision": 1, "specs": specs, "closed": False, "ts": server.time.time(),
                }
            self.addCleanup(server._STAGING_SESSIONS.pop, (scope["session_token"], ws_id), None)
            st, pf = self._req("POST", "/api/local/print/preflight", {**scope, **cfg, "items": specs})
            self.assertEqual(st, 200, pf)
            for spec, it in zip(specs, pf["items"]):
                spec["expected_sha256"] = it["sha256"]
            st, prev = self._req("POST", "/api/local/print/convert-preview", {
                **scope, "item": {**specs[-1], "preview_grant": pf["items"][-1]["preview_grant"]},
            })
            self.assertEqual(st, 200, f"convert-preview failed: {prev}")
            st_pdf, pdf_bytes = self._req("GET", prev["preview_url"])
            self.assertEqual(st_pdf, 200)
            self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))

            # 按套依次提交 2 套：[正文.pdf, 附件1.pdf, 请示(已核对PDF)]
            lp_calls.clear()
            specs[-1].update(preview_confirmed=True, preview_token=prev["preview_token"],
                             preview_sha256=prev["preview_sha256"])
            st, res = self._req("POST", "/api/local/print", {
                **scope, **cfg, "items": specs, "batch_id": pf["batch_id"], "review_id": pf["review_id"],
            })
            self.assertEqual(st, 200)
            self.assertEqual(len(lp_calls), 6)
            # 验证顺序确为：第1套(正文, 附件1, 请示.pdf) -> 第2套(正文, 附件1, 请示.pdf)
            submitted_names = [Path(c[-1]).name for c in lp_calls]
            self.assertEqual(submitted_names, ["正文.pdf", "附件1.pdf", "请示.pdf", "正文.pdf", "附件1.pdf", "请示.pdf"])
            self.assertTrue(all(c[c.index("-n") + 1] == "1" for c in lp_calls))

            # 逐份提交模式：每个文件提交 1 次 lp -n 2
            lp_calls.clear()
            cfg.update(set_mode="per_file")
            _, pf = self._req("POST", "/api/local/print/preflight", {**cfg, "items": specs[:2]})
            st, res = self._req("POST", "/api/local/print", {
                **cfg, "items": specs[:2], "batch_id": pf["batch_id"], "review_id": pf["review_id"],
            })
            self.assertEqual(st, 200)
            self.assertEqual(len(lp_calls), 2)
            self.assertTrue(all(c[c.index("-n") + 1] == "2" for c in lp_calls))

    # 4. 资料库 compact=1 首屏 + 前端 unpackWorkbenchIndex 不重复附加附件
    def test_04_bootstrap_compact_and_unpack_no_duplicate_attachments(self):
        with server.db_conn() as conn:
            cur_a = conn.execute(
                "INSERT INTO archives (title, category, archive_date, folder_rel_path, notes_md, created_at, updated_at) VALUES ('归档A', '默认资料', '2026-01-01', '资料存档/默认资料/归档A', '', datetime('now','localtime'), datetime('now','localtime'))"
            )
            aid = cur_a.lastrowid
            cur_r = conn.execute(
                "INSERT INTO important_records (title, category, content_md, folder_rel_path, created_at, updated_at) VALUES ('记录R', '默认记录', '', '重要事项记录/默认记录/记录R', datetime('now','localtime'), datetime('now','localtime'))"
            )
            rid = cur_r.lastrowid
            conn.commit()
        self._insert_doc("资料存档/默认资料/归档A/a1.pdf", b"%PDF-1.4 a1", category="默认资料", archive_id=aid)
        self._insert_doc("重要事项记录/默认记录/记录R/r1.pdf", b"%PDF-1.4 r1", category="默认记录", record_id=rid)

        st, boot = self._req("GET", "/api/bootstrap?compact=1")
        self.assertEqual(st, 200)
        self.assertTrue(boot.get("workspace_id"))

        # 用真实前端 unpackWorkbenchIndex 函数解包验证零重复
        idx_html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
        start = idx_html.index("function unpackWorkbenchIndex(data)")
        end = idx_html.index("const _fullTaskRequests", start)
        fn_src = idx_html[start:end]
        node_code = f"{fn_src}\nconst out = unpackWorkbenchIndex({json.dumps(boot)});\nconsole.log(JSON.stringify({{af: out.archives.find(x=>x.id==={aid}).files.length, ao: out.archives.find(x=>x.id==={aid}).other_docs.length, rf: out.important_records.find(x=>x.id==={rid}).files.length}}));"
        proc = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=True)
        counts = json.loads(proc.stdout.strip())
        self.assertEqual(counts, {"af": 1, "ao": 1, "rf": 1})

    # 5. ZIP 全局输出名去重（test.pdf + test.pdf + test_2.pdf 不重名）& 失效文件报错
    def test_05_staging_zip_global_dedup_and_missing_reject(self):
        d1, _ = self._insert_doc("01_综合/sub1/test.pdf", b"%PDF-1.4 A")
        d2, _ = self._insert_doc("01_综合/sub2/test.pdf", b"%PDF-1.4 B")
        d3, _ = self._insert_doc("01_综合/sub3/test_2.pdf", b"%PDF-1.4 C")

        st, zbytes = self._req("POST", "/api/staging/zip", {"doc_ids": [d1, d2, d3]})
        self.assertEqual(st, 200)
        with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
            names = zf.namelist()
        self.assertEqual(len(names), 3)
        self.assertEqual(len(set(n.lower() for n in names)), 3, f"ZIP 出现重名条目: {names}")

        # 含失效 doc_id 必须明确报错而不是静默漏件
        st, err = self._req("POST", "/api/staging/zip", {"doc_ids": [d1, 777777]})
        self.assertEqual(st, 400)
        self.assertEqual(len(err.get("missing") or []), 1)

    # 6. 高精度 mtime 指纹：同大小、5ms 内真实修改必须重算哈希
    def test_06_strict_mtime_detects_sub_20ms_same_size_edit(self):
        d1, p1 = self._insert_doc("01_综合/same_size.txt", b"AAAA1111")
        old_st = p1.stat()
        old_hash = server._file_content_sig(p1)
        existing = {"01_综合/same_size.txt": (old_st.st_mtime, old_st.st_size, old_hash, "")}

        # 修改为相同长度的不同内容，仅将 mtime 推进 0.005s (5ms)
        p1.write_bytes(b"BBBB2222")
        os.utime(p1, (old_st.st_atime, old_st.st_mtime + 0.005))

        rec = server._prepare_doc(p1, "01_综合/same_size.txt", existing)
        self.assertNotEqual(rec.signature, old_hash)
        self.assertEqual(rec[2][0], "BBBB2222")

    # 7. 阻断从「全部文件」把资料库附件直接 move_category 搬移原件
    def test_07_block_move_category_for_library_attachments(self):
        with server.db_conn() as conn:
            aid = conn.execute(
                "INSERT INTO archives (title, category, archive_date, folder_rel_path, notes_md, created_at, updated_at) VALUES ('资料卡', '默认资料', '2026-01-01', '资料存档/默认资料/资料卡', '', datetime('now','localtime'), datetime('now','localtime'))"
            ).lastrowid
            conn.commit()
        doc_id, abs_p = self._insert_doc("资料存档/默认资料/资料卡/不可搬走.pdf", b"%PDF-1.4 stay", category="默认资料", archive_id=aid)

        st, res = self._req("POST", "/api/docs/batch", {
            "doc_ids": [doc_id],
            "action": "move_category",
            "category": "03_党建",
        })
        self.assertEqual(st, 400)
        self.assertTrue(abs_p.exists())
        self.assertIn("资料库附件", res.get("error", ""))

    # 8. 旧用户偏好自动解除隐藏「全部事项」（一次性迁移）
    def test_08_preferences_migration_unhides_all_once(self):
        pref_src = (Path(__file__).resolve().parent.parent / "static" / "preferences.js").read_text(encoding="utf-8")
        # 提取 defaults 与 normalize 进行独立验证
        node_code = """
        const fs = require('fs');
        const src = fs.readFileSync('static/preferences.js', 'utf8');
        const m = src.match(/const sections = [\\s\\S]*?function normalize\\(value\\)\\{[\\s\\S]*?\\n\\}/);
        const SORT_LABELS = {deadline_asc: '按期限'};
        const escapeHtml = s => s;
        eval(m[0] + '; global._norm = normalize;');
        const migrated = global._norm({hidden: ['all', 'memories']});
        const respected = global._norm({hidden: ['all', 'memories'], allUnhiddenV43: true});
        console.log(JSON.stringify({migratedHidden: migrated.hidden, respectedHidden: respected.hidden}));
        """
        proc = subprocess.run(
            ["node", "-e", node_code],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True, text=True, check=True,
        )
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["migratedHidden"], ["memories"])
        self.assertEqual(out["respectedHidden"], ["all", "memories"])


    # 9. gw_runtime --app Linux 分支无 NameError，且失败时可正常降级浏览器
    def test_09_runtime_app_launch_no_nameerror_and_fallback(self):
        import gw_runtime
        opened_urls, commands = [], []
        class FakeProc:
            pid = 333
            def __init__(self, rc=None):
                self.rc = rc
            def poll(self):
                return self.rc
            def terminate(self):
                self.rc = 1
            def wait(self, timeout=None):
                return self.rc
        def launch(cmd, **kw):
            commands.append(cmd)
            receipt_path = Path(cmd[cmd.index("--ready-file") + 1])
            receipt_path.write_text(json.dumps({"pid": 333, "ready": True}), encoding="utf-8")
            return FakeProc()
        with mock.patch.object(gw_runtime.sys, "platform", "linux"), \
             mock.patch.object(gw_runtime, "DATA_DIR", self.tmp / "desktop-logs"), \
             mock.patch.object(gw_runtime.webbrowser, "open", side_effect=lambda url: opened_urls.append(url) or True):
            with mock.patch.object(gw_runtime.subprocess, "Popen", side_effect=launch):
                gw_runtime._open(8765, prefer_app=True)
            self.assertTrue(commands[0][1].endswith("gw_desktop.py"))
            self.assertEqual(opened_urls, [])
            with mock.patch.object(gw_runtime.subprocess, "Popen", return_value=FakeProc(1)):
                gw_runtime._open(8765, prefer_app=True)
            self.assertEqual(opened_urls, ["http://127.0.0.1:8765"])

    # 10. 桌面壳同源校验 + 无任意路径直拖 + 混合清单严格校验绝不静默漏件
    def test_10_desktop_bridge_origin_and_strict_mixed_session_drag(self):
        import gw_desktop
        src = (Path(__file__).resolve().parent.parent / "gw_desktop.py").read_text(encoding="utf-8")
        self.assertNotIn("startDragPaths", src)

        self.assertTrue(gw_desktop._is_trusted_origin(f"http://127.0.0.1:{self.port}/", self.port))
        self.assertTrue(gw_desktop._is_trusted_origin(f"http://localhost:{self.port}/index.html", self.port))
        self.assertFalse(gw_desktop._is_trusted_origin("https://evil.example/", self.port))
        self.assertFalse(gw_desktop._is_trusted_origin("http://127.0.0.1:9999/", self.port))

        d1, p1 = self._insert_doc("01_综合/mix_doc.pdf", b"%PDF-1.4 mix")
        ext_f = self.tmp / "mix_ext.pdf"
        ext_f.write_bytes(b"%PDF-1.4 ext")
        ws_id = server._workspace_id(self.ws_root)

        st, _ = self._req("POST", "/api/local/staging/sync", {
            "session_token": "desk_s1",
            "workspace_id": ws_id,
            "items": [{"kind": "doc", "doc_id": d1}],
        })
        self.assertEqual(st, 200)

        # 通过桌面壳接口追加外部文件到同一会话
        ok, snapshot = gw_desktop._append_external_files_to_session(self.port, "desk_s1", ws_id, [str(ext_f)])
        self.assertTrue(ok, snapshot)
        revision = snapshot["revision"]
        keys = [item["key"] for item in snapshot["items"]]
        self.assertEqual(len(keys), 2)

        paths, err = gw_desktop._resolve_session_paths_strict(self.port, "desk_s1", ws_id, revision, keys)
        self.assertIsNone(err)
        self.assertEqual([Path(p).name for p in paths], ["mix_doc.pdf", "mix_ext.pdf"])
        changed, err = gw_desktop._resolve_session_paths_strict(self.port, "desk_s1", ws_id, revision, keys[::-1])
        self.assertEqual(changed, [])
        self.assertIsNotNone(err)
        changed, err = gw_desktop._resolve_session_paths_strict(self.port, "desk_s1", ws_id, revision - 1, keys)
        self.assertEqual(changed, [])
        self.assertIsNotNone(err)

        ext_f.unlink()
        paths2, err2 = gw_desktop._resolve_session_paths_strict(self.port, "desk_s1", ws_id, revision, keys)
        self.assertEqual(paths2, [])
        self.assertIsNotNone(err2)

    # 11. 成套打印：未核对附件默认 409 阻止残套；显式 allow_partial + batch_id 防重复提交多打
    def test_11_incomplete_set_blocked_and_batch_idempotency(self):
        d1, _ = self._insert_doc("01_综合/正文A.pdf", b"%PDF-1.4 mainA")
        d_word, _ = self._insert_doc("01_综合/未核对附件.docx", b"PKword")
        lp_calls = []

        def fake_which(cmd):
            return "/usr/bin/lp" if cmd == "lp" else None

        def fake_run(cmd, *args, **kwargs):
            lp_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="request id is MOCK-99", stderr="")

        with mock.patch.object(server.shutil, "which", side_effect=fake_which),              mock.patch.object(server.subprocess, "run", side_effect=fake_run):
            # 11a. 正文 PDF + 未核对 Word，未勾选 allow_partial -> 必须 409 整批阻断，lp 调用 0 次
            st, res = self._req("POST", "/api/local/print", {
                "batch_id": "b_incomplete_1",
                "items": [{"kind": "doc", "doc_id": d1}, {"kind": "doc", "doc_id": d_word}],
                "copies": 2,
                "set_mode": "collated_sets",
            })
            self.assertEqual(st, 409)
            self.assertEqual(res["blocked_reason"], "incomplete_set")
            self.assertEqual(lp_calls, [])

            # 11b. 显式核对并确认本次排除的准确条目，仅打正文 2 套。
            req = {"allow_partial": True, "printer": "MOCK", "copies": 2, "set_mode": "collated_sets",
                   "items": [{"kind": "doc", "doc_id": d1}, {"kind": "doc", "doc_id": d_word}]}
            _, pf = self._req("POST", "/api/local/print/preflight", req)
            for spec, it in zip(req["items"], pf["items"]):
                spec["expected_sha256"] = it["sha256"]
            req.update(batch_id=pf["batch_id"], review_id=pf["review_id"])
            st, res = self._req("POST", "/api/local/print", req)
            self.assertEqual((st, res["blocked_reason"]), (409, "exclusion_mismatch"))
            self.assertEqual(lp_calls, [])
            req["excluded_keys"] = [pf["items"][1]["key"]]
            st, res = self._req("POST", "/api/local/print", req)
            self.assertEqual(st, 200)
            self.assertEqual(len(lp_calls), 2)

            # 11c. 相同 batch_id 重复提交 -> 必须 409 拦截，绝不二次下发 lp
            st, dup = self._req("POST", "/api/local/print", req)
            self.assertEqual(st, 409)
            self.assertEqual(dup["blocked_reason"], "duplicate_submitted")
            self.assertEqual(len(lp_calls), 2)

    # 12. 同篮乐观锁防覆盖 + 已关闭会话拒绝迟到同步复活
    def test_12_staging_optimistic_concurrency_and_closed_tombstone(self):
        d1, _ = self._insert_doc("01_综合/c1.pdf", b"%PDF-1.4 c1")
        d2, _ = self._insert_doc("01_综合/c2.pdf", b"%PDF-1.4 c2")
        ext_f = self.tmp / "c_ext.pdf"
        ext_f.write_bytes(b"%PDF-1.4 cext")
        ws_id = server._workspace_id(self.ws_root)

        # 网页写入 rev=1
        st, r1 = self._req("POST", "/api/local/staging/sync", {
            "session_token": "conc_1",
            "workspace_id": ws_id,
            "items": [{"kind": "doc", "doc_id": d1}],
        })
        self.assertEqual(st, 200)
        self.assertEqual(r1["revision"], 1)

        # 原生窗基于 rev=1 追加外部文件 -> rev=2
        st, r2 = self._req("POST", "/api/local/staging/sync", {
            "session_token": "conc_1",
            "workspace_id": ws_id,
            "expected_revision": 1,
            "items": [{"kind": "doc", "doc_id": d1}, {"kind": "external", "abs_path": str(ext_f)}],
        })
        self.assertEqual(st, 200)
        self.assertEqual(r2["revision"], 2)

        # 网页拿旧版本 rev=1 再加 d2 -> 必须 409 冲突并返回最新 rev=2 清单，不覆盖外部文件
        st, r_conf = self._req("POST", "/api/local/staging/sync", {
            "session_token": "conc_1",
            "workspace_id": ws_id,
            "expected_revision": 1,
            "items": [{"kind": "doc", "doc_id": d1}, {"kind": "doc", "doc_id": d2}],
        })
        self.assertEqual(st, 409)
        self.assertTrue(r_conf.get("conflict"))
        self.assertEqual(r_conf["revision"], 2)
        self.assertEqual(len(r_conf["items"]), 2)

        # 关闭会话后，迟到请求必须返回 410，不能复活会话
        st, _ = self._req("POST", "/api/local/staging/sync", {
            "session_token": "conc_1",
            "workspace_id": ws_id,
            "closed": True,
        })
        self.assertEqual(st, 200)
        st, r_late = self._req("POST", "/api/local/staging/sync", {
            "session_token": "conc_1",
            "workspace_id": ws_id,
            "items": [{"kind": "doc", "doc_id": d1}],
        })
        self.assertEqual(st, 410)
        self.assertTrue(r_late.get("closed"))

    # 13. 资料库统一分类改名：单事务跨 archive + record，半途失败整批回滚不拆成两半
    def test_13_unified_library_category_atomic_rename_and_rollback(self):
        arch_dir = self.ws_root / server.ARCHIVE_ROOT_DIRNAME / "共用分类" / "归档包1"
        rec_dir = self.ws_root / server.RECORD_ROOT_DIRNAME / "共用分类" / "记录包1"
        arch_dir.mkdir(parents=True, exist_ok=True)
        rec_dir.mkdir(parents=True, exist_ok=True)
        with server.db_conn() as conn:
            aid = conn.execute(
                "INSERT INTO archives (title, category, archive_date, folder_rel_path, notes_md, created_at, updated_at) VALUES ('归档包1', '共用分类', '2026-01-01', ?, '', datetime('now','localtime'), datetime('now','localtime'))",
                (f"{server.ARCHIVE_ROOT_DIRNAME}/共用分类/归档包1",),
            ).lastrowid
            rid = conn.execute(
                "INSERT INTO important_records (title, category, content_md, folder_rel_path, created_at, updated_at) VALUES ('记录包1', '共用分类', '', ?, datetime('now','localtime'), datetime('now','localtime'))",
                (f"{server.RECORD_ROOT_DIRNAME}/共用分类/记录包1",),
            ).lastrowid
            conn.commit()
        self._insert_doc(f"{server.ARCHIVE_ROOT_DIRNAME}/共用分类/归档包1/a.pdf", b"%PDF-1.4 a", category="共用分类", archive_id=aid)
        self._insert_doc(f"{server.RECORD_ROOT_DIRNAME}/共用分类/记录包1/r.pdf", b"%PDF-1.4 r", category="共用分类", record_id=rid)

        # 13a. 模拟第二侧移动抛出 OSError -> 必须整体回滚，第一侧目录与数据库都恢复为「共用分类」
        orig_move_entry = server._move_category_entry
        call_no = {"n": 0}

        def flaky_move(src, dst):
            call_no["n"] += 1
            if call_no["n"] == 2:
                raise OSError("simulated locked record dir")
            return orig_move_entry(src, dst)

        with mock.patch.object(server, "_move_category_entry", side_effect=flaky_move):
            st, err = self._req("PUT", "/api/categories", {
                "scope": "library_unified",
                "old_name": "共用分类",
                "new_name": "新共用分类",
            })
        self.assertNotEqual(st, 200)
        self.assertTrue((self.ws_root / server.ARCHIVE_ROOT_DIRNAME / "共用分类" / "归档包1" / "a.pdf").is_file())
        self.assertFalse((self.ws_root / server.ARCHIVE_ROOT_DIRNAME / "新共用分类").exists())
        with server.db_conn() as conn:
            self.assertEqual(conn.execute("SELECT category FROM archives WHERE id=?", (aid,)).fetchone()[0], "共用分类")
            self.assertEqual(conn.execute("SELECT category FROM important_records WHERE id=?", (rid,)).fetchone()[0], "共用分类")

        # 13b. 正常执行 -> 两侧同步原子改名为「新共用分类」
        st, ok_res = self._req("PUT", "/api/categories", {
            "scope": "library_unified",
            "old_name": "共用分类",
            "new_name": "新共用分类",
        })
        self.assertEqual(st, 200)
        self.assertTrue((self.ws_root / server.ARCHIVE_ROOT_DIRNAME / "新共用分类" / "归档包1" / "a.pdf").is_file())
        self.assertTrue((self.ws_root / server.RECORD_ROOT_DIRNAME / "新共用分类" / "记录包1" / "r.pdf").is_file())

    # 14. 批量移动普通独立文件：第二份因占用失败时，第一份必须撤回原位，磁盘与 DB 零漂移
    def test_14_batch_move_standalone_files_rolls_back_disk_on_mid_failure(self):
        d1, p1 = self._insert_doc("01_综合/standalone_1.pdf", b"%PDF-1.4 s1", category="01_综合")
        d2, p2 = self._insert_doc("01_综合/standalone_2.pdf", b"%PDF-1.4 s2", category="01_综合")

        orig_move = server._move_category_entry
        move_cnt = {"n": 0}

        def flaky_shutil_move(src, dst, *a, **kw):
            move_cnt["n"] += 1
            if move_cnt["n"] == 2:
                raise PermissionError("simulated file busy on second doc")
            return orig_move(src, dst, *a, **kw)

        with mock.patch.object(server, "_move_category_entry", side_effect=flaky_shutil_move):
            st, res = self._req("POST", "/api/docs/batch", {
                "doc_ids": [d1, d2],
                "action": "move_category",
                "category": "03_党建",
            })

        self.assertEqual(st, 409)
        self.assertFalse(res.get("ok"))
        # 第一份文件必须已被撤回原位，目标目录不应残留
        self.assertTrue(p1.is_file(), "第一份文件未撤回原位！")
        self.assertTrue(p2.is_file())
        self.assertFalse((self.ws_root / "03_党建" / "standalone_1.pdf").exists())
        with server.db_conn() as conn:
            r1 = conn.execute("SELECT category, rel_path FROM documents WHERE id=?", (d1,)).fetchone()
            r2 = conn.execute("SELECT category, rel_path FROM documents WHERE id=?", (d2,)).fetchone()
            self.assertEqual((r1["category"], r1["rel_path"]), ("01_综合", "01_综合/standalone_1.pdf"))
            self.assertEqual((r2["category"], r2["rel_path"]), ("01_综合", "01_综合/standalone_2.pdf"))

if __name__ == "__main__":
    unittest.main()
