"""Real browser checks for scoped batch actions. All data in a temporary workspace."""
import os
from ux_browser_smoke import expect, hold_first, sandbox, sync_playwright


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
        page.goto(base + "/?view=files")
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
        release = hold_first(page, "**/api/bootstrap*", "GET")
        with page.expect_response("**/api/tasks/batch") as result:
            confirm.click()
        assert result.value.status == 200 and len(writes[-1]["task_ids"]) == 2, writes
        expect(undo).to_be_visible()
        expect(undo).to_be_disabled()
        release()
        expect(undo).to_be_enabled()
        undo.click()
        expect(undo).not_to_be_visible()
        with server.db_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM tasks WHERE status='archived'").fetchone()[0] == 0
        # An unavailable page must not leave the stale page's selection "visible".
        page.set_viewport_size({"width": 1366, "height": 768})
        page.reload()
        expect(boxes).to_have_count(server._TASK_PAGE_SIZE)
        first = select()
        page.route("**/api/tasks?view=workbench*", lambda route: route.abort())
        loc(".task-pager").first.get_by_text("下一页").click()
        expect(loc('#tasksContainer [role="alert"]')).to_be_visible()
        expect(scope).to_have_text("可见 0 / 隐藏 1")
        page.unroute("**/api/tasks?view=workbench*")
        page.reload()
        expect(boxes).to_have_count(server._TASK_PAGE_SIZE)
        first = select()
        loc("#wbCatFilter").select_option(cats[1])
        expect(scope).to_have_text("可见 0 / 隐藏 1")
        second = select()
        bar = loc("#taskBatchBar")
        delete = bar.get_by_role("button", name="批量删除")
        count = len(writes)
        delete.click()
        expect(loc("#customDialogCheckbox")).not_to_be_checked()
        loc("#taskBatchIncludeHidden").check()
        loc("#customDialogCheckbox").check()
        loc("#customDialogCancelBtn").click()
        assert len(writes) == count
        bar.get_by_role("button", name="置顶", exact=True).click()
        expect(targets).to_contain_text(second)
        expect(targets).not_to_contain_text(first)
        with page.expect_response("**/api/tasks/batch") as result:
            confirm.click()
        assert result.value.status == 200 and len(writes[-1]["task_ids"]) == 1
        expect(loc("#toastBox")).to_contain_text("置顶：完成 1 项")
        with server.db_conn() as conn:
            assert [r["title"] for r in conn.execute("SELECT title FROM tasks WHERE is_pinned=1")] == [second]
        page.reload()
        expect(boxes).to_have_count(server._TASK_PAGE_SIZE)
        select()

        def legacy_delete(route):
            response = route.fetch()
            result = response.json()
            result["deleted_count"] = result.pop("updated_count")
            route.fulfill(response=response, json=result)

        page.route("**/api/tasks/batch", legacy_delete)
        delete.click()
        expect(loc("#customDialogCheckbox")).not_to_be_checked()
        confirm.click()
        expect(loc("#toastBox")).to_contain_text("删除：完成 1 项")
        assert not writes[-1]["delete_disk"]
        assert not errors, errors
        browser.close()
        print("PASS: minimal-list selection, hidden scope, cancel, confirmation, archive and exact undo")


if __name__ == "__main__":
    main()
