"""Isolated interactive regressions, optional Playwright/Chromium only.

Run: python tests/ux_browser_smoke.py
Set GW_TEST_CHROMIUM to a local browser executable if not using Playwright's
installed Chromium. Never initialize the project's actual database or workspace.
"""
import base64
import io
import os
import shutil
import sys
import tempfile
import threading
import time
import wave
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


@contextmanager
def sandbox():
    root = Path(__file__).resolve().parents[1]
    original = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="gw-ui-test-") as tmp:
        for src in [*root.glob("*.py"), root / "VERSION"]:
            shutil.copyfile(src, Path(tmp) / src.name)
        shutil.copytree(root / "static", Path(tmp) / "static")
        sys.path.insert(0, tmp)
        os.chdir(tmp)
        try:
            import server

            assert Path(server.__file__).resolve().parent == Path(tmp).resolve()
            server.get_lan_ip = lambda: "127.0.0.1"
            server.init_db()
            app = server.ThreadingHTTPServer(("127.0.0.1", 0), server.WorkbenchHTTPRequestHandler)
            thread = threading.Thread(target=app.serve_forever, daemon=True)
            thread.start()
            try:
                yield server, "http://127.0.0.1:%d" % app.server_address[1]
            finally:
                app.shutdown()
                app.server_close()
                thread.join()
        finally:
            os.chdir(original)
            sys.path.remove(tmp)


def hold_first(page, pattern, method):
    """Let the actual local server finish the operation but delay its response."""
    queue = []
    taken = False

    def intercept(route):
        nonlocal taken
        if route.request.method == method and not taken:
            taken = True
            queue.append((route, route.fetch()))
        else:
            route.fallback()

    page.route(pattern, intercept)

    def release():
        # Seeing the outgoing request does not imply its loopback response has
        # been captured yet. Advance Playwright's event loop until it arrives.
        timeout = time.monotonic() + 4
        while not queue and time.monotonic() < timeout:
            page.wait_for_timeout(20)
        assert queue and queue[0][1].status == 200
        route, result = queue[0]
        route.fulfill(response=result)
        page.unroute(pattern, intercept)

    return release


def record_flows(page, base):
    box = page.locator("#recInlineMdTextarea")
    tree = page.locator(".record-tree-item")
    canvas = page.locator("#recordReaderCanvas")

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    def stored(n):
        return page.request.get(f"{base}/api/records/{n}").json()["record"]

    def choose(title):
        tree.filter(has_text=title).click()
        expect(canvas.locator("h2")).to_have_text(title)
        button("就地双栏编辑").click()

    page.locator("#tabBtnRecords").click()
    choose("记录甲")
    release = hold_first(page, "**/api/records/*", "PUT")
    box.fill("甲的版本")
    box.press("Control+s")
    expect(page.locator("#recEditStatus")).to_contain_text("保存中")
    tree.filter(has_text="记录乙").click()
    expect(canvas.locator("h2")).to_have_text("记录甲")
    release()
    expect(canvas.locator("h2")).to_have_text("记录乙")
    button("就地双栏编辑").click()
    box.fill("乙的版本")
    button("保存并退出").click()
    expect(box).to_have_count(0)
    assert (stored(1)["content_md"], stored(2)["content_md"]) == ("甲的版本", "乙的版本")

    choose("记录乙")
    box.fill("乙的未保存修改")
    page.locator("#recTreeFilterInput").fill("记录甲")
    expect(tree).to_have_count(1)
    expect(box).to_have_value("乙的未保存修改")
    tree.click()
    button("继续编辑").click()
    expect(box).to_have_value("乙的未保存修改")
    page.locator("#recTreeFilterInput").fill("")
    expect(tree).to_have_count(2)
    page.locator(".record-att-tab").last.click()
    button("放弃修改").click()
    expect(box).to_have_count(0)
    assert stored(2)["content_md"] == "乙的版本"

    choose("记录甲")
    release = hold_first(page, "**/api/records/*", "PUT")
    box.fill("甲一")
    box.press("Control+s")
    expect(page.locator("#recEditStatus")).to_contain_text("保存中")
    box.fill("甲二")
    release()
    expect(page.locator("#recEditStatus")).to_contain_text("未保存")
    assert stored(1)["content_md"] == "甲一"
    tree.filter(has_text="记录乙").click()
    button("保存并继续").click()
    expect(canvas.locator("h2")).to_have_text("记录乙")
    assert stored(1)["content_md"] == "甲二"

    choose("记录甲")
    box.fill("本地未保存版本")
    remote = page.request.put(f"{base}/api/records/1", data={"content_md": "其他窗口的新版本"})
    assert remote.status == 200
    with page.expect_response("**/api/records/1") as result:
        button("保存并退出").click()
    assert result.value.status == 409
    expect(box).to_have_value("本地未保存版本")
    assert stored(1)["content_md"] == "其他窗口的新版本"
    button("退出编辑").click()
    button("放弃修改").click()
    expect(box).to_have_count(0)
    assert page.request.put(f"{base}/api/records/999", data={"content_md": "不存在"}).status == 404
    assert page.request.post(f"{base}/api/records/999/files", data={"files": []}).status == 404
    page.locator("#recTreeFilterInput").fill("无匹配记录")
    expect(canvas).to_contain_text("没有匹配的记录")
    expect(canvas.locator("button")).to_have_count(0)
    page.locator("#recTreeFilterInput").fill("")
    expect(tree).to_have_count(2)
    print("PASS: bound record saves, unsaved navigation, conflict and missing IDs")


def seed_library(server):
    for idx in range(1, 13):
        server.create_task_record({
            "title": f"测试待办{idx:02d}", "auto_ai": False, "status": "pending",
            "files": [{"filename": f"测试{role}{idx:02d}.txt", "raw_bytes": b"fixture", "doc_role": role}
                      for role in ("draft", "incoming")],
        })
    server.create_archive_record({
        "title": "归档试样",
        "files": [{"filename": f"归档文件{idx:02d}.txt", "raw_bytes": b"fixture"} for idx in range(9)],
    })


def library_flows(page):
    page.locator("#tabBtnLibrary").click()
    rows = page.locator("#libraryTableBody input[data-doc-id]")
    checked = page.locator("#libraryTableBody input:checked")
    header = page.locator("#libSelectAllChk")
    count = page.locator("#batchSelectedCount")
    expect(rows).to_have_count(30)
    page.locator("#libNextPage").click()
    expect(rows).to_have_count(5)
    header.check()
    expect(checked).to_have_count(5)
    expect(count).to_have_text("5")
    rows.first.uncheck()
    assert header.evaluate("el => el.indeterminate")
    header.check()
    page.locator("#libPrevPage").click()
    expect(rows).to_have_count(30)
    expect(header).not_to_be_checked()
    expect(page.locator("#libSelectionScope")).to_contain_text("其他页 5")
    header.check()
    expect(count).to_have_text("35")
    page.locator("#libPageSizeSelect").select_option("60")
    expect(rows).to_have_count(35)
    expect(checked).to_have_count(35)
    header.uncheck()
    expect(checked).to_have_count(0)
    rows.first.check()
    page.locator("#libQuickFilterInput").fill("归档文件")
    expect(rows).to_have_count(9)
    expect(count).to_have_text("0")
    expect(checked).to_have_count(0)
    page.locator("#libQuickFilterInput").fill("")
    expect(rows).to_have_count(35)
    page.get_by_role("button", name="上传文件", exact=True).click()
    page.locator("#libUploadTags").fill("演示标签")
    page.locator("#libUploadRole").select_option("template")
    page.locator("#libUploadFilesInput").set_input_files({
        "name": "新上传.txt", "mimeType": "text/plain", "buffer": b"sample",
    })
    page.locator("#libUploadModalBackdrop .btn-primary").click()
    expect(rows).to_have_count(36)
    page.get_by_role("button", name="上传文件", exact=True).click()
    expect(page.locator("#libUploadTags")).to_have_value("")
    expect(page.locator("#libUploadRole")).to_have_value("draft")
    page.keyboard.press("Escape")
    expect(page.locator("#libUploadModalBackdrop")).not_to_be_visible()
    print("PASS: server-paged selection, scopes, upload and tag reset")


def search_and_keyboard(page):
    box = page.locator("#searchResultsBox")
    query = page.locator("#globalSearchInput")
    drawer = page.locator("#previewDrawer")
    pattern = "**/api/search?*"
    page.locator("#openSearch").click()
    page.locator("#scopeTitleBtn").click()
    release = hold_first(page, pattern, "GET")
    with page.expect_request(pattern):
        query.fill("新上传")
    query.fill("")
    release()
    expect(box).not_to_be_visible()
    expect(query).to_have_value("")

    searches = []
    page.on("request", lambda req: searches.append(req.url) if "/api/search?" in req.url else None)
    query.fill("新上传")
    query.press("Enter")
    expect(box.locator(".search-res-item")).to_have_count(1)
    # Synthetic composition key: an IME's selection must not navigate search results.
    query.dispatch_event("keydown", {"key": "ArrowDown", "isComposing": True})
    expect(box.locator(".is-kbd-active")).to_have_count(0)
    query.press("ArrowDown")
    expect(box.locator(".is-kbd-active")).to_have_count(1)
    query.press("Enter")
    expect(drawer).to_be_visible()
    page.wait_for_timeout(350)  # Longer than the search debounce.
    expect(box).not_to_be_visible()
    assert len(searches) == 1, searches
    page.keyboard.press("Escape")
    expect(drawer).not_to_be_visible()
    expect(box).not_to_be_visible()

    def unavailable(route):
        route.abort()

    page.route(pattern, unavailable)
    query.fill("归档文件")
    expect(box.locator('[role="alert"]')).to_contain_text("搜索失败")
    page.unroute(pattern, unavailable)
    box.get_by_role("button", name="重试").click()
    expect(box.locator(".search-res-item").first).to_be_visible()
    page.keyboard.press("Escape")
    expect(box).not_to_be_visible()

    page.locator("#tabBtnRecords").click()
    page.locator("#btnNewRecord").click()
    expect(page.locator("#editRecordTitle")).to_be_focused()
    page.keyboard.press("Control+k")
    expect(page.locator("#editRecordTitle")).to_be_focused()
    page.locator("#recordModalBackdrop .btn-primary").focus()
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.closest('#recordModalBackdrop') !== null")
    page.keyboard.press("Escape")
    expect(page.locator("#btnNewRecord")).to_be_focused()
    page.locator("#tabBtnWorkbench").click()
    page.locator('#tabWorkbench button[onclick="openMobileDigestModal()"]').click()
    expect(page.locator("#digestModalBackdrop")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#digestModalBackdrop")).not_to_be_visible()

    page.locator("#tabBtnLibrary").click()
    page.locator('button[onclick="openOnlineEditorNewStandalone()"]').click()
    page.locator("#drawerEditorTextarea").fill("仅供回归验证")
    name = page.locator("#drawerEditorFilename")
    name.fill("快捷保存.md")
    with page.expect_response("**/api/docs/save-text") as save:
        name.press("Control+s")
    assert save.value.ok
    expect(page.locator("#editorDirtyBadge")).not_to_be_visible()
    page.keyboard.press("Escape")
    expect(drawer).not_to_be_visible()
    print("PASS: search cancellation, Enter, IME, failure/retry, keyboard focus and filename save")


def remove_attachment_flows(page, workspace):
    drawer = page.locator("#previewDrawer")
    canvas = page.locator("#recordReaderCanvas")
    tree = page.locator(".record-tree-item")
    confirm = page.locator("#customDialogConfirmBtn")
    page.locator("#tabBtnRecords").click()
    tree.filter(has_text="记录甲").click()
    expect(canvas.locator("h2")).to_have_text("记录甲")
    canvas.locator(".record-att-tab").last.click()
    canvas.locator(".record-reader-body .btn-danger-ghost").click()
    expect(page.locator("#customDialogCheckbox")).not_to_be_checked()
    confirm.click()
    expect(tree.filter(has_text="记录甲")).to_contain_text("0附件")
    expect(canvas.locator(".record-att-tab")).to_have_count(0)
    expect(canvas.locator(".record-reader-body a")).to_have_count(0)
    expect(canvas).to_contain_text("其他窗口的新版本")

    # A delayed removal must not switch back to the old owner or destroy a draft.
    tree.filter(has_text="记录乙").click()
    expect(canvas.locator("h2")).to_have_text("记录乙")
    canvas.locator(".record-att-tab").last.click()
    canvas.locator(".record-reader-body .btn-danger-ghost").click()
    pattern = "**/api/docs/*?delete_disk=0"
    release = hold_first(page, pattern, "DELETE")
    with page.expect_request(pattern):
        confirm.click()
    tree.filter(has_text="记录甲").click()
    expect(canvas.locator("h2")).to_have_text("记录甲")
    canvas.get_by_role("button", name="就地双栏编辑").click()
    editor = page.locator("#recInlineMdTextarea")
    editor.fill("切换后新写的草稿")
    release()
    expect(tree.filter(has_text="记录乙")).to_contain_text("0附件")
    expect(editor).to_have_value("切换后新写的草稿")
    canvas.get_by_role("button", name="退出编辑").click()
    page.get_by_role("button", name="放弃修改").click()

    page.locator("#tabBtnArchives").click()
    page.locator(".arch-tile").click()
    detail = page.locator("#archDetailBody")
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(1600))
    detail.locator('input[type="file"]').set_input_files({
        "name": "追加的录音.wav", "mimeType": "audio/wav", "buffer": audio.getvalue(),
    })
    expect(page.locator("#drawerSubMeta")).to_contain_text("10 份文件")
    detail.locator(".archive-audio-row button").click()
    expect(page.locator("#customDialogMessage")).to_contain_text("追加的录音.wav")
    expect(page.locator("#customDialogCheckbox")).not_to_be_checked()
    confirm.click()
    expect(detail.locator(".archive-audio-row")).to_have_count(0)
    expect(page.locator("#drawerSubMeta")).to_contain_text("9 份文件")
    expect(page.locator(".arch-tile")).to_contain_text("共 9 份")
    expect(detail.locator(".arch-doc-row")).to_have_count(9)
    assert len(list(workspace.rglob("附件.txt"))) == 2
    assert next(workspace.rglob("追加的录音.wav")).read_bytes() == audio.getvalue()
    page.keyboard.press("Escape")
    expect(drawer).not_to_be_visible()
    print("PASS: record/recording removal, fresh counts, preserved drafts and local originals")


def archive_keyboard_flows(page):
    page.mouse.move(0, 0)
    group = page.locator(".arch-group-head")
    tile = page.locator(".arch-tile")
    opener = tile.get_by_role("button", name="查看存档：归档试样")
    dl = tile.get_by_role("link", name="打包下载：归档试样")
    pin = tile.locator(".arch-tile-quick button")
    drawer = page.locator("#previewDrawer")
    group.press("Space")
    expect(tile).not_to_be_visible()
    expect(group).to_have_attribute("aria-expanded", "false")
    expect(group).to_be_focused()
    group.press("Enter")
    expect(tile).to_be_visible()
    page.keyboard.press("Tab")
    expect(opener).to_be_focused()
    page.keyboard.press("Tab")
    expect(dl).to_be_focused()
    with page.expect_download() as bundle:
        page.keyboard.press("Enter")
    assert bundle.value.failure() is None
    expect(drawer).not_to_be_visible()
    page.keyboard.press("Tab")
    expect(pin).to_be_focused()
    page.keyboard.press("Enter")
    expect(pin).to_have_attribute("aria-label", "取消置顶：归档试样")
    expect(pin).to_be_focused()
    expect(drawer).not_to_be_visible()
    page.keyboard.press("Space")
    expect(pin).to_have_attribute("aria-label", "置顶：归档试样")
    expect(drawer).not_to_be_visible()
    opener.press("Enter")
    expect(drawer).to_be_visible()
    with page.expect_file_chooser() as picker:
        drawer.get_by_role("button", name="+ 追加文件").press("Enter")
    picker.value.set_files({
        "name": "演示图片.png", "mimeType": "image/png",
        "buffer": base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                                   "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="),
    })
    thumb = drawer.get_by_role("button", name="放大查看：演示图片.png")
    thumb.press("Space")
    expect(page.locator("#imageLightboxBackdrop")).to_be_visible()
    page.keyboard.press("Escape")
    expect(thumb).to_be_focused()
    page.keyboard.press("Escape")
    expect(drawer).not_to_be_visible()
    expect(opener).to_be_focused()
    print("PASS: keyboard archive group, download, pin, append, lightbox, nested focus return")


def archive_chooser_batch(page):
    title = "一次选择多份资料"
    names = ["资料一.txt", "资料二.txt"]
    if not page.locator("#archTitleInput").is_visible():
        page.locator("#btnToggleArchIntake").click()
    page.locator("#archTitleInput").fill(title)
    with page.expect_file_chooser() as picker:
        page.locator("#archiveIntakeBox label").filter(has=page.locator("#archFilesInput")).click()
    picker.value.set_files([
        {"name": n, "mimeType": "text/plain", "buffer": n.encode()} for n in names
    ])
    expect(page.locator("#archPendingFilesBar .file-pill")).to_have_count(2)
    with page.expect_response(lambda r: r.url.endswith("/api/archives") and r.request.method == "POST") as result:
        page.get_by_role("button", name="存资料", exact=True).click()
    assert result.value.ok, result.value.text()
    saved = result.value.json()["archive"]
    assert saved["title"] == title and sorted(f["filename"] for f in saved["files"]) == sorted(names), saved
    page.locator("#archiveTarget").select_option(str(saved["id"]))
    page.locator("#archNotesInput").fill("追加的纪要")
    with page.expect_response(lambda r: r.url.endswith("/archives/%d/files" % saved["id"])) as extra:
        page.locator("#archiveSubmit").click()
    assert extra.value.ok and "追加的纪要" in extra.value.json()["archive"]["notes_md"]
    print("PASS: multi-file archive, reset and append to selected bundle")


def layout_flows(page):
    for width, height in [(1920, 1080), (1366, 768), (1024, 768), (1093, 614), (390, 844)]:
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(250)  # Finish the sidebar width transition.
        if page.locator("#menu").is_visible(): page.locator("#menu").click()
        page.locator("#tabBtnLibrary").click()
        expect(page.locator("#libraryTableBody .file-name-link").first).to_be_visible()
        page.evaluate("window.scrollTo(0,0)")
        metrics = page.evaluate("""() => {
          const rows = [...document.querySelectorAll('#libraryTableBody tr')];
          return {
            width: document.documentElement.scrollWidth,
            visible: rows.filter(row => row.getBoundingClientRect().bottom <= innerHeight).length,
            actions: [...rows[0].querySelectorAll('.lib-actions a, summary')].every(el =>
              el.getBoundingClientRect().right <= innerWidth && el.offsetWidth > 0)
          };
        }""")
        assert metrics["width"] <= width and metrics["actions"], (width, metrics)
        if height >= 768 and width >= 1024:
            assert metrics["visible"] >= 8, (width, metrics)
        if width == 1024:
            page.locator("#libCatToggle").click()
            expect(page.locator("#libCategoryList")).to_be_visible()
            page.locator("#libCatToggle").click()
            expect(page.locator("#libCategoryList")).not_to_be_visible()
        menu = page.locator("#libraryTableBody summary").first
        menu.click()
        expect(page.locator(".lib-more[open] .lib-more-panel")).to_be_visible()
        page.keyboard.press("Escape")
        expect(menu).to_be_focused()
        if page.locator("#menu").is_visible(): page.locator("#menu").click()
        page.locator("#tabBtnWorkbench").click()
        first = page.locator(".min-list-item").first
        expect(first).to_be_visible()
        page.evaluate("window.scrollTo(0,0)")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if width == 1366:
            assert first.bounding_box()["y"] < 220
        print("PASS: viewport", width, height, metrics)


def main():
    with sandbox() as (server, base), sync_playwright() as pw:
        for title in ("记录甲", "记录乙"):
            server.upsert_important_record({
                "title": title, "content_md": title + "原文",
                "files": [{"filename": "附件.txt", "raw_bytes": b"test"}],
            })
        seed_library(server)
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1366, "height": 768},
                                locale="zh-CN", timezone_id="Asia/Shanghai")
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/")
                   and "/api/ai/" not in r.request.url else r.abort())
        page.goto(base + "/?view=files")
        page.wait_for_function("typeof STATE !== 'undefined' && STATE.can_edit === true")
        record_flows(page, base)
        library_flows(page)
        search_and_keyboard(page)
        remove_attachment_flows(page, server.get_workspace_root())
        archive_keyboard_flows(page)
        archive_chooser_batch(page)
        layout_flows(page)
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
