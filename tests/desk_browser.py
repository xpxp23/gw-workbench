"""Real Chromium, isolated server and synthetic tasks for the default desk."""
import os
from datetime import date, timedelta
from pathlib import Path

from ux_browser_smoke import expect, hold_first, sandbox, sync_playwright


def main():
    with sandbox() as (server, base), sync_playwright() as pw:
        today = date.today()
        for i in range(5):
            server.create_task_record({
                "title": f"材料核对第{i+1}项", "auto_ai": False, "deadline_time": "17:00",
                "deadline": (today + timedelta(days=i-1)).isoformat(), "checklist": ["核对原件"],
                "files": [{"filename": "材料.txt", "raw_bytes": b"synthetic", "doc_role": "draft"}],
            })
        browser = pw.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1366, "height": 768}, locale="zh-CN")
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("dialog", lambda d: d.dismiss())
        page.goto(base)
        el = page.locator
        rows = el('#list [data-a=select]')
        note = el("#note")
        expect(rows).to_have_count(5)
        expect(el("#subject")).to_have_text("材料核对第1项")
        note.fill("一致的输入")
        rows.nth(1).click()
        expect(note).to_have_value("")
        rows.nth(0).click()
        expect(note).to_have_value("一致的输入")
        note.dispatch_event("keydown", {"key": "Enter", "ctrlKey": True, "isComposing": True})
        expect(el("#post")).to_be_enabled()
        release = hold_first(page, "**/api/tasks/1", "PUT")
        note.press("Control+Enter")
        expect(el("#post")).to_be_disabled()
        note.fill("")
        note.fill("一致的输入")
        release()
        expect(el("#logs")).to_contain_text("一致的输入")
        expect(note).to_have_value("一致的输入")
        expect(el("#newCheck")).to_be_hidden()
        el("#post").click()
        expect(note).to_have_value("")
        expect(el("#logs li")).to_have_count(2)
        check = el("[data-check]").first

        def fail(route):
            route.fulfill(status=503, json={"error": "模拟失败"})

        page.route("**/api/tasks/1", fail, times=1)
        check.click()
        expect(el("#toastBox")).to_contain_text("勾选未确认")
        expect(check).not_to_be_checked()
        check.click()
        expect(check).to_be_checked()
        note.fill("跨入口草稿")
        expect(el("[data-a=more]")).to_have_count(0)
        el("[data-a=refs]").click()
        expect(el("#queueRefQuery_1")).to_be_visible()
        expect(el("#previewDrawer")).to_be_hidden()
        el("[data-a=refs]").click()
        expect(note).to_have_value("跨入口草稿")
        el("[data-a=finish]").click()
        expect(el("#toastBox")).to_contain_text("草稿")
        note.fill("")
        el("[data-a=track]").click()
        el("[data-track=names]").fill("市局\n镇街\n市局")
        el("[data-a=units]").click()
        expect(el("#track summary")).to_contain_text("2 / 2")
        el("[data-a=received]").first.click()
        expect(el("#track summary")).to_contain_text("1 / 2")
        el("[data-track=doc]").select_option(index=1)
        el("[data-track=receipt]").fill("签收单 123")
        el("[data-a=receipt]").click()
        expect(el("#track")).to_contain_text("签收单 123")
        expect(el("#track")).to_contain_text("与登记版本一致")
        el("[data-a=finish]").click()
        expect(el("#customDialogMessage")).to_contain_text("未收")
        el("#customDialogConfirmBtn").click()
        expect(rows).to_have_count(4)
        el("#taskBatchUndoBtn").click()
        expect(rows).to_have_count(5)
        el('[data-v=summary]').click()
        el("#previewPeriod").click()
        expect(el("#summarySources")).to_contain_text("签收单 123")
        with page.expect_download() as d:
            page.get_by_text("导出明细 CSV", exact=True).click()
        assert "签收单 123" in Path(d.value.path()).read_text(encoding="utf-8-sig")
        el("#tabBtnWorkbench").click()
        el("#openSearch").click()
        page.keyboard.type("abc")
        page.keyboard.press("Escape")
        el("[data-a=new]").click()
        el("#omniText").fill("关于组织报送综合统计表的通知")
        el("#omniFileInput").set_input_files([
            {"name": "1.txt", "mimeType": "text/plain", "buffer": "请核对名单".encode()},
            {"name": "2.txt", "mimeType": "text/plain", "buffer": "请于2027年3月20日17:30前报送。".encode()},
        ])
        el("#omniReviewBtn").click()
        expect(el("#deadlineReview")).to_contain_text("2.txt")
        expect(el("#editTaskClock")).to_have_value("17:30")
        el("#editShortTitle").fill("统计表")
        el("#taskSaveBtn").click()
        expect(rows).to_have_count(6)
        expect(el('#list [aria-current=true]')).to_contain_text("统计表")
        for width in [320, 390, 768, 801, 900, 1024, 1093, 1366, 1920]:
            page.set_viewport_size({"width": width, "height": 768})
            if width <= 800:
                if el("#back").is_visible():
                    el("#back").click()
                rows.first.click()
                expect(el("#back")).to_be_visible()
            for target in ["#desk", "#read", "#entry", "#tabs"]:
                assert el(target).evaluate("n=>n.scrollWidth<=n.clientWidth+2"), (width, target)
        el("#zoom").click()
        expect(el("#desk")).to_have_class("large")
        for view in ('card','table','files','queue'):
            el(f'#views [data-v={view}]').click()
            expect(el('#desk')).to_be_visible()
            expect(el(f'#views [data-v={view}]')).to_have_attribute('aria-pressed','true')
        expect(el('#note')).to_be_visible()
        assert not errors, errors
        browser.close()
        print("OK: default desk, notes, tracking, undo, period CSV, intake, responsive navigation")


if __name__ == "__main__":
    main()
