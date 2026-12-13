"""Run with GW_TEST_CHROMIUM=/path/to/chromium python tests/task_intake_browser.py.

Only loopback HTTP and temporary configuration, files and SQLite are used.
"""
import os
import time
from playwright.sync_api import expect, sync_playwright
from ux_browser_smoke import sandbox


def fixture(label):
    return {"name": label + ".txt", "mimeType": "text/plain", "buffer": label.encode()}


def main():
    with sandbox() as (server, base), sync_playwright() as pw:
        assert not server.load_config().get("ai_api_base")
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1366, "height": 768}, locale="zh-CN",
                                timezone_id="Asia/Shanghai")
        page.set_default_timeout(4500)
        errors, sent = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: sent.append(r.post_data_json) if
                r.url == base + "/api/tasks" and r.method == "POST" else None)
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/") else r.abort())
        page.goto(base + "/?view=files")
        page.wait_for_function("typeof STATE !== 'undefined' && STATE.can_edit")
        loc = page.locator
        omni = loc("#omniText")
        quick = loc("#omniQuickBtn")
        modal = loc("#taskModalBackdrop")
        save = loc("#taskSaveBtn")
        packet = loc("#taskCreatedNotice")

        # Hold the response, not the operation. The second click must not reach the server.
        delayed = []

        def delay(route):
            delayed.append((route, route.fetch()))

        def held_response():
            # Seeing a disabled button/request is not proof the server replied.
            deadline = time.monotonic() + 5
            while not delayed and time.monotonic() < deadline:
                page.wait_for_timeout(20)
            assert len(delayed) == 1, "Expected exactly one completed loopback response"
            return delayed.pop()

        page.route("**/api/tasks", delay)
        loc('#wbStatusPills [data-status="pending"]').click()
        loc("#btnToggleOmnibox").click()
        omni.fill("关于举办图书交流活动的通知")
        loc("#omniFileInput").set_input_files([fixture("附件一"), fixture("附件二")])
        expect(loc("#omniPendingFiles .file-pill")).to_have_count(2)
        quick.dblclick(delay=80)
        expect(quick).to_be_disabled()
        omni.fill("第二份通知")
        loc("#omniFileInput").set_input_files([fixture("下一份附件")])
        expect(loc("#omniPendingFiles .file-pill")).to_have_count(3)
        route, response = held_response()
        assert len(sent) == 1
        assert [f["filename"] for f in sent[0]["files"]] == ["附件一.txt", "附件二.txt"]
        assert response.status == 200
        route.fulfill(response=response)
        page.unroute("**/api/tasks", delay)
        expect(packet).to_contain_text("当前筛选未显示")
        expect(omni).to_have_value("第二份通知")
        expect(loc("#omniPendingFiles .file-pill")).to_have_count(1)
        expect(loc("#omniPendingFiles")).to_contain_text("下一份附件.txt")
        expect(loc(".min-list-item")).to_have_count(0)
        loc("#omniOpenCreated").click()
        expect(loc("#taskDetailBody")).to_contain_text("附件一.txt")
        expect(loc("#taskDetailBody")).to_contain_text("附件二.txt")
        page.keyboard.press("Escape")
        expect(loc('#wbStatusPills [data-status="pending"]')).to_have_class("filter-pill active")
        print("PASS double click, live multi-file input, next notice and filtered creation receipt")

        # An ambiguous network outcome is retried with the very same ID.
        def lose(route):
            response = route.fetch()
            assert response.status == 200
            route.abort()

        page.route("**/api/tasks", lose)
        quick.click()
        expect(loc("#omniError")).to_contain_text("重试")
        expect(omni).to_have_value("第二份通知")
        expect(loc("#omniPendingFiles .file-pill")).to_have_count(1)
        page.unroute("**/api/tasks", lose)
        quick.click()
        expect(packet).to_be_visible()
        expect(omni).to_have_value("")
        expect(loc("#omniPendingFiles .file-pill")).to_have_count(0)
        assert sent[0]["operation_id"] != sent[1]["operation_id"] == sent[2]["operation_id"]
        with server.db_conn() as db:
            assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
            assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 3
        print("PASS ambiguous response retry (only two tasks and three files persisted)")

        # Reusing a scrolled edit dialog must reset scrolling and expose the correct primary action.
        for width, height in [(1366, 768), (1093, 614), (390, 844)]:
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(250)
            if omni.is_visible(): page.keyboard.press("Escape")
            loc("#omniOpenCreated").click()
            loc("#taskDetailBody").get_by_text("编辑表单", exact=True).click()
            expect(save).to_have_text("保存修改")
            loc("#taskFormBody").evaluate("el => el.scrollTop = el.scrollHeight")
            page.keyboard.press("Escape")
            page.keyboard.press("Escape")
            if not omni.is_visible(): loc("#btnToggleOmnibox").click()
            omni.fill("关于组织参观活动的通知。" * 5)
            assert omni.bounding_box()["width"] >= 260
            loc("#omniReviewBtn").click()
            expect(save).to_have_text("确认建档")
            expect(loc("#editTaskTitleInput")).to_be_focused()
            assert loc("#taskFormBody").evaluate("el => el.scrollTop") == 0
            assert 0 < loc("#editTaskTitleInput").bounding_box()["y"] < height
            assert save.bounding_box()["y"] + save.bounding_box()["height"] < height
            assert modal.evaluate("""box => [...box.querySelectorAll('input[id^=editTask]:not([type=hidden]),'
                + 'select[id^=editTask],textarea[id^=editTask]')].every(e => e.labels.length)""")
            if width != 390:
                page.keyboard.press("Escape")
            print("PASS intake layout, field labels, focus, footer", width, height)

        loc("#editTaskTitleInput").fill(" ")
        save.click()
        expect(loc("#taskTitleError")).to_contain_text("请填写事项名称")
        expect(loc("#editTaskTitleInput")).to_be_focused()
        loc("#editTaskTitleInput").fill("手工确认的名称")
        loc("#taskModalFileInput").set_input_files([fixture("微调甲"), fixture("微调乙")])
        expect(loc("#taskPendingFiles .file-pill")).to_have_count(2)
        page.route("**/api/tasks", lose)
        save.click()
        expect(loc("#taskSaveError")).to_contain_text("重试")
        expect(loc("#editTaskTitleInput")).to_have_value("手工确认的名称")
        page.unroute("**/api/tasks", lose)
        save.click()
        expect(modal).to_be_hidden()
        expect(packet).to_contain_text("手工确认的名称")
        assert sent[-2]["operation_id"] == sent[-1]["operation_id"] != sent[-3]["operation_id"]
        with server.db_conn() as db:
            assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 3
            assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 5
        print("PASS form validation, attachments and idempotent retry")

        # A delayed parse must not mix yesterday's files with a new notice.
        page.route("**/api/ai/parse", delay)
        if not omni.is_visible(): loc("#btnToggleOmnibox").click()
        omni.fill("待核对通知")
        loc("#omniFileInput").set_input_files([fixture("旧通知来文")])
        loc("#omniReviewBtn").click()
        expect(quick).to_be_disabled()
        omni.fill("另一份待办")
        loc("#omniFileInput").set_input_files([fixture("另一份来文")])
        expect(loc("#omniPendingFiles .file-pill")).to_have_count(2)
        route, response = held_response()
        route.fulfill(response=response)
        page.unroute("**/api/ai/parse", delay)
        expect(loc("#intakeResume")).to_be_visible()
        loc("#intakeResume").click()
        expect(loc("#taskPendingFiles .file-pill")).to_have_count(1)
        expect(loc("#taskPendingFiles")).to_contain_text("旧通知来文.txt")
        save.click()
        expect(modal).to_be_hidden()
        expect(omni).to_have_value("另一份待办")
        expect(loc("#omniPendingFiles .file-pill")).to_have_count(1)
        expect(loc("#omniPendingFiles")).to_contain_text("另一份来文.txt")
        assert len(sent[-1]["files"]) == 1 and sent[-1]["files"][0]["filename"] == "旧通知来文.txt"
        print("PASS late review responses stay with their original draft")

        # Failure plus a newer input preserves both, including the original operation ID.
        page.route("**/api/tasks", delay)
        quick.click()
        expect(quick).to_be_disabled()
        omni.fill("尚未提交的通知")
        route, response = held_response()
        assert response.status == 200
        route.abort()
        page.unroute("**/api/tasks", delay)
        expect(loc("#intakeResume")).to_have_text("原样重试")
        loc("#intakeResume").click()
        expect(loc("#intakePendingNotice")).to_be_hidden()
        expect(omni).to_have_value("尚未提交的通知")
        assert sent[-2] == sent[-1]
        with server.db_conn() as db:
            assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 5
            assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 7
        assert not errors, errors
        print("PASS retry prior operation without clearing a newer draft")
        browser.close()


if __name__ == "__main__":
    main()
