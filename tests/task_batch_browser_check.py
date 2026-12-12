"""Real browser checks for scoped batch actions. All data in a temporary workspace."""
import os
from ux_browser_smoke import expect, sandbox, sync_playwright


def main():
    with sandbox() as (server, base), sync_playwright() as pw:
        cats = server.list_physical_categories("task")
        # Exactly one item on the second page, and two distinct statuses on the first.
        for index in range(server._TASK_PAGE_SIZE + 1):
            server.create_task_record({"title": "批量演示 %02d" % index, "auto_ai": False,
                                       "category": cats[index % 2],
                                       "status": "in_progress" if index % 2 else "pending"})
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1366, "height": 768}, locale="zh-CN")
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/") else r.abort())
        errors, writes = [], []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("request", lambda req: writes.append(req.post_data_json) if req.url.endswith("/api/tasks/batch") else None)
        page.goto(base)
        page.set_default_timeout(5000)
        loc = page.locator
        boxes = loc("#tasksContainer .task-sel-cb")
        expect(boxes).to_have_count(server._TASK_PAGE_SIZE)
        scope = loc("#taskBatchScope")
        confirm = loc("#customDialogConfirmBtn")
        archive = loc("#taskBatchBar").get_by_role("button", name="办结归档", exact=True)
        targets = loc("#taskBatchTargets")

        def select():
            box = boxes.first
            title = box.get_attribute("aria-label").split("：", 1)[1]
            box.check()
            return title

        first = select()
        loc(".task-pager").first.get_by_text("下一页").click()
        expect(boxes).to_have_count(1)
        expect(scope).to_have_text("可见 0 / 隐藏 1")
        archive.click()
        expect(confirm).to_be_disabled()
        page.keyboard.press("Escape")
        expect(loc("#customDialogBackdrop")).not_to_be_visible()
        second = select()
        expect(scope).to_have_text("可见 1 / 隐藏 1")
        archive.click()
        expect(targets).to_contain_text(second)
        expect(targets).not_to_contain_text(first)
        loc("#taskBatchIncludeHidden").check()
        expect(targets).to_contain_text(first)
        expect(targets.locator("li")).to_have_count(2)
        loc("#customDialogCancelBtn").click()
        assert not writes
        archive.click()
        expect(targets.locator("li")).to_have_count(1)
        with page.expect_response("**/api/tasks/batch") as result:
            confirm.click()
        assert result.value.status == 200 and writes[-1]["task_ids"] == [1], writes
        expect(loc("#taskBatchUndoBtn")).to_be_visible()
        page.reload()
        undo = loc("#taskBatchUndoBtn")
        expect(undo).to_be_visible()
        undo.click()
        expect(undo).not_to_be_visible()
        with server.db_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM tasks WHERE status='archived'").fetchone()[0] == 0
        expect(boxes).to_have_count(server._TASK_PAGE_SIZE)
        first = select()
        loc("#wbCatFilter").select_option(cats[1])
        expect(scope).to_have_text("可见 0 / 隐藏 1")
        second = select()
        expect(scope).to_have_text("可见 1 / 隐藏 1")
        loc("#wbCatFilter").select_option("")
        expect(scope).to_have_text("可见 2 / 隐藏 0")
        loc("#minQuickFilterInput").fill(second)
        expect(scope).to_have_text("可见 1 / 隐藏 1")
        loc("#minQuickFilterInput").fill("")
        expect(scope).to_have_text("可见 2 / 隐藏 0")
        loc('#wbStatusPills [data-status="in_progress"]').click()
        expect(scope).to_have_text("可见 1 / 隐藏 1")
        page.set_viewport_size({"width": 390, "height": 844})
        archive.click()
        loc("#taskBatchIncludeHidden").check()
        expect(targets).to_contain_text(first)
        expect(targets).to_contain_text(second)
        with page.expect_response("**/api/tasks/batch") as result:
            confirm.click()
        assert result.value.status == 200 and len(writes[-1]["task_ids"]) == 2, writes
        expect(undo).to_be_visible()
        undo.click()
        expect(undo).not_to_be_visible()
        with server.db_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM tasks WHERE status='archived'").fetchone()[0] == 0
        assert not errors, errors
        browser.close()
        print("PASS: minimal-list selection, hidden scope, cancel, confirmation, archive and exact undo")


if __name__ == "__main__":
    main()
