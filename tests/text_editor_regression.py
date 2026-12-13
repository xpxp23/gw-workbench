"""纯合成回归：python tests/text_editor_regression.py [--browser]

可选浏览器测试需要 Playwright 和 Chromium；可通过 GW_TEST_CHROMIUM 指定可执行文件。
只复制代码和静态资源到新目录，不加载工作台的真实数据、配置或附件。
"""

import codecs
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch


def request(port, path, data=None, expected=200):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        payload = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        client.request("GET" if payload is None else "POST", "/api/docs/" + path,
                       payload, {"Content-Type": "application/json"})
        response = client.getresponse()
        result = json.loads(response.read().decode())
        assert response.status == expected, (path, response.status, str(result)[:200])
        return result
    finally:
        client.close()


def regress(s, port, ws):
    editor = s.text_editor
    doc = request(port, "save-text", dict(content="索引摘要", filename="原件.markdown"))["document"]
    doc_id = doc["id"]
    source = str(doc_id) + "/edit-source"
    preview = str(doc_id) + "/preview"
    fmt = str(doc_id) + "/format-gw"
    path = ws / doc["rel_path"]
    assert path.name == "原件.markdown"

    def save(rev, value, status=200):
        return request(port, "save-text", dict(doc_id=doc_id, expected_revision=rev, content=value), status)

    for bom, encoding, eol in ((codecs.BOM_UTF8, "utf-8", "\r\n"), (b"", "gb18030", "\n"),
                              (codecs.BOM_UTF16_LE, "utf-16-le", "\r"), (codecs.BOM_UTF16_BE, "utf-16-be", "\r\n")):
        text = "    格式,  保留  " + eol * 2
        raw = bom + text.encode(encoding)
        path.write_bytes(raw)
        rev = request(port, source)
        assert rev["content"] == text
        normalized = text.replace(eol, "\n")
        same = save(rev["revision"], normalized)
        assert path.read_bytes() == raw and rev["revision"] == same["revision"]
        saved = save(rev["revision"], normalized + "新稿")
        assert path.read_bytes() == raw + "新稿".encode(encoding)
        assert saved["revision"] == request(port, source)["revision"]
        assert any(p.read_bytes() == raw for p in (s.DATA_DIR / "text-history").rglob("*.bak"))

    # 严格限制输入、编码后的字节及原件大小；不能将截断预览、坏字节或混合换行写回。
    limit = editor.MAX_BYTES
    for size in [limit-1, limit]:
        data = b" " * (size-3) + "尾".encode()
        path.write_bytes(data)
        assert request(port, source)["content"].encode() == data
    rev = request(port, source)["revision"]
    save(rev, "中" * (limit // 3 + 1), 413)
    assert path.read_bytes() == data
    for raw, code in [(data + b"!", 413), (b"\xff", 422), (b"\x00\x07", 422), (b"A\r\nB\n", 422)]:
        path.write_bytes(raw)
        blocked = request(port, source, expected=code)
        assert "revision" not in blocked
        summary = request(port, preview)["document"]
        assert not summary["is_editable_text"] and summary["edit_block_reason"]
        save(rev, "错误摘要", 413 if code == 413 else 409)
        if code == 413:
            request(port, fmt, {}, 413)
        assert path.read_bytes() == raw
    path.write_bytes(b"X" * 70000 + b"A")
    rev = request(port, source)["revision"]
    old = path.stat()
    path.write_bytes(b"X" * 70000 + b"B")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    save(rev, "旧稿", 409)
    request(port, fmt, dict(expected_revision=rev), 409)
    assert path.read_bytes().endswith(b"B")
    request(port, "save-text", dict(doc_id=doc_id, content="无版本"), 428)
    request(port, "save-text", dict(doc_id=doc_id, expected_revision=request(port, source)["revision"]), 400)
    assert path.read_bytes().endswith(b"B")

    # 并发窗口：同一基线最多一次成功。未同步的外部修改也必须进入排版输入。
    path.write_bytes(b"base")
    rev = request(port, source)["revision"]
    def concurrent(value):
        try:
            save(rev, value)
            return 200
        except AssertionError as exc:
            if exc.args[0][1] == 409:
                return 409
            raise
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(concurrent, ["甲", "乙"])) == [200, 409]
    assert path.read_text() in ("甲", "乙")
    path.write_bytes(codecs.BOM_UTF8 + b"    fresh\r\n\r\n")
    def format_stub(**opts):
        assert opts["raw_text"] == "    fresh\r\n\r\n"
        opts["output_path"].write_bytes(b"synthetic")
    with patch.object(s, "build_gb9704_docx", format_stub), \
            patch.object(s, "extract_document_text", return_value=("synthetic", "docx")):
        request(port, fmt, {})

    before = set(ws.rglob("*.docx"))
    rev = request(port, source)["revision"]
    def change_during_format(**opts):
        opts["output_path"].write_bytes(b"stale")
        path.write_bytes(b"desktop during export")
    with patch.object(s, "build_gb9704_docx", change_during_format):
        request(port, fmt, dict(expected_revision=rev), 409)
    assert set(ws.rglob("*.docx")) == before

    # 临时文件落盘后替换失败、或另一软件刚修改原件，都必须保留原件。
    rev = request(port, source)["revision"]
    original = path.read_bytes()
    real_replace = os.replace
    def fail_publish(src, dest):
        if dest == path:
            raise OSError("synthetic filesystem error")
        return real_replace(src, dest)
    with patch.object(os, "replace", fail_publish):
        save(rev, "不应写入", 500)
    assert path.read_bytes() == original
    def external_update(src, dest):
        real_replace(src, dest)
        if dest.suffix == ".bak":
            path.write_bytes(b"desktop")
    with patch.object(os, "replace", external_update):
        save(rev, "不应写入", 409)
    assert path.read_bytes() == b"desktop"
    assert not list(ws.rglob(".gw-text-*"))
    try:
        editor.create(path, b"no")
        raise AssertionError("no-clobber creation failed")
    except editor.EditError as exc:
        assert exc.status == 409 and path.read_bytes() == b"desktop"
    other = request(port, "save-text", dict(content="desktop", filename=path.name))["document"]
    assert other["id"] != doc_id and path.read_bytes() == b"desktop"
    # 真实内置排版器必须使用最新 CSV 原件，而不是 DB 中较早的抽取文本。
    task = s.create_task_record(dict(title="合成材料", auto_ai=False, summary="合成例子", status="pending", files=[]))
    draft = request(port, "save-text", dict(content="旧索引", filename="关联稿.csv", task_id=task["id"]))["document"]
    assert draft["task_id"] == task["id"] and draft["file_type"] == "CSV表格(.csv)"
    csv_path = ws / draft["rel_path"]
    csv_text = "  格式,一  \r\n\r\n最新内容,末行测试  \r\n\r\n"
    csv_path.write_bytes(csv_text.encode("gb18030"))
    src = request(port, str(draft["id"]) + "/edit-source")
    assert src["encoding"] == "GB18030" and src["content"] == csv_text
    exported = request(port, str(draft["id"]) + "/format-gw", {"expected_revision": src["revision"]})["document"]
    assert exported["task_id"] == task["id"]
    with zipfile.ZipFile(ws / exported["rel_path"]) as docx:
        xml = docx.read("word/document.xml").decode()
        assert "末行测试" in xml and "旧索引" not in xml
    new_text = csv_text.replace("末行测试", "末行编辑结果")
    saved = request(port, "save-text", dict(content=new_text.replace("\r\n", "\n"), doc_id=draft["id"],
                                             expected_revision=src["revision"]))
    assert saved["task"]["id"] == task["id"] and csv_path.read_bytes() == new_text.encode("gb18030")
    print("OK: HTTP, encodings, limits, conflicts, exact export, failed writes, backup and new copies")
    return doc_id, path


def browser_regress(port, doc_id, path):
    from playwright.sync_api import sync_playwright
    base = "http://127.0.0.1:%s" % port
    text = "#drawerEditorTextarea"
    name = "#drawerEditorFilename"
    errors = []
    path.write_bytes(codecs.BOM_UTF8 + "    合成原文  \r\n\r\n".encode())

    def page():
        p = context.new_page()
        p.on("pageerror", lambda error: errors.append(str(error)))
        p.set_default_timeout(6500)
        p.goto(base + "/?layout=classic")
        p.wait_for_function("typeof STATE !== 'undefined' && STATE.can_edit && STATE.workspace_root")
        p.click("#tabBtnLibrary")
        return p

    def open_file(p, filename):
        p.locator("#libraryTableBody").get_by_text(filename, exact=True).first.click()
        p.click("#drawerTabEditBtn")
        p.wait_for_selector(text)

    def new_draft(p):
        p.get_by_text("在线新建材料", exact=True).click()
        p.wait_for_selector(text)

    def close(p, dirty=False):
        p.click("#previewDrawer [aria-label='关闭抽屉']")
        if dirty:
            p.click("#customDialogConfirmBtn")
        p.wait_for_selector("#previewDrawer", state="hidden")

    def settled(p):
        p.wait_for_function("drawerEditor && !drawerEditor.pending && !STATE.editorDirty")

    def hold_save(p):
        p.evaluate("""() => {
          window.baseFetch = window.fetch;
          window.saveCalls = 0;
          window.formatCalls = 0;
          window.fetch = async (...args) => {
            if (String(args[0]).endsWith('/format-gw')) ++window.formatCalls;
            const res = await window.baseFetch(...args);
            if (String(args[0]).endsWith('/save-text') && ++window.saveCalls === 1)
              await new Promise(resolve => { window.resumeSave = resolve; });
            return res;
          };
        }""")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM"), headless=True)
        context = browser.new_context(locale="zh-CN", timezone_id="Asia/Shanghai", viewport={"width": 1366, "height": 768})
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/")
                      and "/api/ai/" not in route.request.url else route.abort())
        a, b = page(), page()
        for p in [a, b]:
            open_file(p, path.name)
            assert p.input_value(text) == "    合成原文  \n\n"
        a.fill(text, "    甲  \n\n")
        a.press(text, "Control+s")
        settled(a)
        assert path.read_bytes() == codecs.BOM_UTF8 + "    甲  \r\n\r\n".encode()
        b.fill(text, "乙")
        b.click("#editorSave")
        b.wait_for_function("!drawerEditor.pending && drawerEditor.copyOnly && STATE.editorDirty")
        assert b.input_value(text) == "乙" and path.read_text(encoding="utf-8-sig") == "    甲  \n\n"
        b.click("#editorSaveCopy")
        b.fill("#customDialogInput", "乙副本.markdown")
        b.click("#customDialogConfirmBtn")
        settled(b)
        assert path.with_name("乙副本.markdown").read_text() == "乙"
        assert path.read_bytes() == codecs.BOM_UTF8 + "    甲  \r\n\r\n".encode()
        close(a)
        close(b)
        new_draft(a)
        a.fill(name, "延时新稿.md")
        assert a.evaluate("STATE.editorDirty")
        assert a.locator("#editorSave").evaluate("(el) => el.getBoundingClientRect().bottom <= innerHeight")
        hold_save(a)
        a.fill(text, "A")
        a.click("#editorExport")
        a.wait_for_function("!!window.resumeSave")
        a.fill(text, "AB")
        a.press(text, "Control+s")
        a.click("#previewDrawer [aria-label='关闭抽屉']")
        assert a.is_visible(text)
        a.evaluate("window.resumeSave()")
        a.wait_for_function("!drawerEditor.pending && STATE.editorDirty && !!drawerEditor.docId")
        assert a.input_value(text) == "AB"
        assert a.evaluate("window.saveCalls === 1 && !window.formatCalls")
        saved_id = a.evaluate("drawerEditor.docId")
        assert request(port, str(saved_id) + "/edit-source")["content"] == "A"
        close(a, True)
        open_file(a, "延时新稿.md")
        a.click("#editorRecover")
        assert a.input_value(text) == "AB" and a.is_visible("#editorDirtyBadge")
        a.press(text, "Control+s")
        settled(a)
        assert a.evaluate("drawerEditor.docId") == saved_id
        assert request(port, str(saved_id) + "/edit-source")["content"] == "AB"
        close(a)
        for p, title in [(a, "独立一.md"), (b, "独立二.md")]:
            new_draft(p)
            p.fill(name, title)
            p.fill(text, "未提交：" + title)
        close(a, True)
        close(b, True)
        a.reload()
        a.wait_for_function("STATE.can_edit && STATE.workspace_root")
        a.click("#tabBtnLibrary")
        new_draft(a)
        select = a.locator("#editorBackupSelect")
        entries = select.locator("option").all_text_contents()
        assert any("独立一" in item for item in entries) and any("独立二" in item for item in entries), entries
        select.select_option(index=next(i for i, item in enumerate(entries) if "独立一" in item))
        a.click("#editorRecover")
        assert a.input_value(text) == "未提交：独立一.md" and a.input_value(name) == "独立一.md"
        a.click("#editorSave")
        settled(a)
        close(a)
        open_file(a, path.name)
        a.fill(text, "旧版草稿")
        close(a, True)
        path.write_bytes(b"other desktop")
        open_file(a, path.name)
        a.click("#editorRecover")
        assert a.input_value(text) == "旧版草稿" and a.is_disabled("#editorSave")
        a.press(text, "Control+s")
        assert path.read_bytes() == b"other desktop"
        close(a, True)
        browser.close()
        assert not errors, errors
        print("OK: Chromium, two windows, real Ctrl+S, save-copy, in-flight edits, skipped export, scoped recovery")


def main():
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="gw-editor-") as tmp:
        app = Path(tmp)
        for f in (*root.glob("*.py"), root / "VERSION"):
            shutil.copyfile(f, app / f.name)
        (app / "static").mkdir()
        shutil.copytree(root / "static", app / "static", dirs_exist_ok=True)
        sys.path.insert(0, tmp)
        import server as s
        assert Path(s.__file__).resolve().parent == app.resolve()
        s.get_lan_ip = lambda: "127.0.0.1"
        s.init_db()
        ws = s.get_workspace_root()
        assert app.resolve() in ws.resolve().parents

        class Handler(s.WorkbenchHTTPRequestHandler):
            def log_message(self, *args):
                pass

        with s.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as host:
            thread = threading.Thread(target=host.serve_forever, daemon=True)
            thread.start()
            try:
                port = host.server_port
                doc_id, path = regress(s, port, ws)
                if "--browser" in sys.argv:
                    browser_regress(port, doc_id, path)
            finally:
                host.shutdown()
                thread.join()
        sys.path.remove(tmp)


if __name__ == "__main__":
    main()
