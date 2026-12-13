"""Browser regression: ephemeral HTTP/SQLite only; run python tests/reference_browser_check.py."""
import os

from ux_browser_smoke import expect, hold_first, sandbox, sync_playwright


def task_notes(page, base, tid, other):
    panel = page.locator("#taskDetailBody")
    progress = panel.locator('[data-note="progress"]')
    check = panel.locator('[data-note="check"]')
    query = panel.locator('[data-note="query"]')
    preview = panel.locator(".td-ref-preview").first
    recommend = panel.get_by_role("button", name="查看相似旧稿", exact=True)
    button = page.locator("#btnQuotePreview")

    def open_task(task):
        page.locator("#task_card_%s" % task).get_by_text("详情办理", exact=True).click()
        expect(panel).to_be_visible()

    def drafts():
        expect(progress).to_have_value("暂存进展")
        expect(check).to_have_value("暂存细项")

    open_task(tid)
    progress.fill("暂存进展")
    check.fill("暂存细项")
    held = progress.element_handle()
    recommend.click()
    expect(preview).to_have_text("春季绿化工作纪要参考旧稿.txt")
    assert held.evaluate("e => e.isConnected"), "只读推荐不应替换控件"
    drafts()
    query.fill("未收录")
    query.press("Enter")
    expect(panel).to_contain_text("未找到匹配旧稿")
    query.fill("本月统计")
    query.press("Enter")
    expect(preview).to_have_text("春季绿化工作纪要参考旧稿.txt")
    expect(panel.locator(".td-ref-label small")).to_contain_text("来源：")
    release = hold_first(page, "**/references?q=*", "GET")
    with page.expect_request("**/references?q=*"):
        query.fill("不存在")
        query.press("Enter")
    query.fill("本月统计")
    query.press("Enter")
    expect(panel.locator(".td-ref-hint").first).to_contain_text("本月统计")
    release()
    drafts()
    preview.scroll_into_view_if_needed()
    scroll = panel.evaluate("e => e.scrollTop")
    preview.click()
    expect(button).to_be_visible()
    page.locator("#btnBackToTaskDrawer").click()
    expect(panel).to_be_visible()
    drafts()
    expect(query).to_have_value("本月统计")
    assert abs(panel.evaluate("e => e.scrollTop") - scroll) < 2
    preview.click()
    button.click()
    expect(panel).to_be_visible()
    drafts()
    expect(panel.get_by_text("我写的材料 (1)", exact=True)).to_be_visible()
    with page.expect_file_chooser() as chooser:
        panel.get_by_text("+传原件", exact=True).click()
    with page.expect_response("**/api/tasks/%d/files" % tid):
        chooser.value.set_files({"name": "合成附件.txt", "mimeType": "text/plain", "buffer": b"fixture"})
    expect(panel).to_contain_text("合成附件.txt")
    drafts()
    page.keyboard.press("Escape")
    open_task(other)
    expect(progress).to_have_value("")
    expect(check).to_have_value("")
    page.keyboard.press("Escape")
    open_task(tid)
    drafts()
    # Failed saves and edits typed while the prior response is pending must survive.
    route = "**/api/tasks/%d" % tid
    page.route(route, lambda rt: rt.abort() if rt.request.method == "PUT" else rt.fallback())
    progress.press("Enter")
    expect(page.locator("#toastBox")).to_contain_text("操作失败")
    drafts()
    page.unroute(route)
    release = hold_first(page, route, "PUT")
    with page.expect_request(route):
        progress.press("Enter")
    progress.fill("下一条")
    release()
    expect(panel.locator(".prog-list")).to_contain_text("暂存进展")
    expect(progress).to_have_value("下一条")
    check.press("Enter")
    expect(panel.locator(".chk-list")).to_contain_text("暂存细项")
    expect(check).to_have_value("")
    expect(progress).to_have_value("下一条")
    progress.fill("")
    page.keyboard.press("Escape")
    page.evaluate("id => openTaskReferencesFromReceipt(id)", tid)
    expect(preview).to_be_focused()
    expect(progress).to_have_value("")
    expect(check).to_have_value("")
    page.keyboard.press("Escape")
    print("PASS: task-specific notes, recommendations, manual lookup, preview/copy, attachment and retry")


def main():
    with sandbox() as (app, base), sync_playwright() as pw:
        app.create_task_record({
            "title": "春季绿化工作纪要", "auto_ai": False, "status": "archived",
            "files": [{"filename": "春季绿化工作纪要参考旧稿.txt", "doc_role": "draft",
                       "raw_bytes": "春季绿化工作纪要 本月统计".encode()}]})
        target = app.create_task_record({"title": "关于开展春季绿化工作纪要报送的通知", "auto_ai": False})
        other = app.create_task_record({"title": "会务安排", "auto_ai": False})
        browser = pw.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1366, "height": 650}, locale="zh-CN")
        page.set_default_timeout(5000)
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/") and
                   "/api/ai/" not in r.request.url else r.abort())
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(base + "/?layout=classic")
        task_notes(page, base, target["id"], other["id"])
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
