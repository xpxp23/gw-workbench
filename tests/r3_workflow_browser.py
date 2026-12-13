"""Integrated 12-action workbench scenario with actual HTTP and synthetic data.

Run with Playwright (GW_TEST_CHROMIUM can select a local Chromium binary).
This uses the isolated smoke harness and never starts the project's actual DB.
"""
import os
from pathlib import Path

from ux_browser_smoke import expect, sandbox, sync_playwright


def main():
    with sandbox() as (server, base), sync_playwright() as pw:
        assert not server.load_config().get("ai_api_base")
        common = "春季绿化工作纪要"
        source_name = common + "参考旧稿.txt"
        active = server.create_task_record({
            "title": "待办 甲：汇总签到表", "status": "pending",
            "auto_ai": False, "skip_auto_schedule": True,
        })
        source = server.create_task_record({
            "title": common, "status": "archived", "auto_ai": False,
            "skip_auto_schedule": True, "files": [{
                "filename": source_name, "raw_bytes": "旧稿演示".encode(),
                "doc_role": "draft",
            }],
        })
        source_id = source["id"]
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1366, "height": 768},
                                locale="zh-CN", timezone_id="Asia/Shanghai")
        page.set_default_timeout(6500)
        page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/")
                   else route.abort())
        page.on("dialog", lambda dialog: dialog.dismiss())
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(base + "/?layout=classic")
        page.wait_for_function("typeof STATE !== 'undefined' && STATE.can_edit === true")
        acts = []
        snaps = os.getenv("GW_R3_WORKFLOW_SHOTS")
        if snaps:
            Path(snaps).mkdir(parents=True, exist_ok=True)

        def snap(name):
            if snaps:
                page.screenshot(path=str(Path(snaps, name + ".png")), animations="disabled")

        def step(label, do):
            do()
            acts.append(label)

        def button(name, scope=page):
            return scope.get_by_role("button", name=name, exact=True)

        step("极速建档", page.locator("#btnToggleOmnibox").click)
        step("粘贴通知", lambda: page.locator("#omniText").fill("关于开展" + common + "报送的通知"))
        def add_files():
            with page.expect_file_chooser() as chooser:
                button("传文件", page.locator("#omniboxPanel")).click()
            chooser.value.set_files([{"name": name, "mimeType": "text/plain", "buffer": b"synthetic"}
                                     for name in ("来文通知.txt", "报名清单.txt")])
            expect(page.locator("#omniPendingFiles")).to_contain_text("报名清单.txt")

        step("选两份原件", add_files)
        with page.expect_response(lambda r: r.request.method == "POST" and r.url == base + "/api/tasks") as created:
            step("一键入库", button("一键入库").click)
        assert created.value.ok, created.value.text()
        task = created.value.json()["task"]
        tid = task["id"]
        assert sorted(x["filename"] for x in task["incoming_files"]) == ["报名清单.txt", "来文通知.txt"]
        snap("01-created")

        step("从建档回执直接找旧稿", page.locator("#omniOpenRefs").click)
        body = page.locator("#taskDetailBody")
        expect(body).to_be_visible()
        ref = body.locator(".td-ref-preview").filter(has_text=source_name)
        step("预览旧稿", ref.click)
        expect(page.locator("#drawerTitle")).to_have_text(source_name)
        snap("02-reference")
        step("引用到当前事项", page.locator("#btnQuotePreview").click)
        expect(body).to_be_visible()
        expect(body).to_contain_text(source_name)
        step("关闭详情", page.get_by_role("button", name="关闭抽屉", exact=True).click)
        expect(body).not_to_be_visible()

        active_id = active["id"]
        step("勾选新事项", page.locator(f"#task_card_{tid} .task-sel-cb").check)
        step("勾选另一条待办", page.locator(f"#task_card_{active_id} .task-sel-cb").check)
        step("办结归档", button("办结归档", page.locator("#taskBatchBar")).click)
        confirmation = page.locator("#customDialogBackdrop")
        expect(confirmation).to_contain_text(task["title"])
        expect(confirmation).to_contain_text(active["title"])
        snap("03-confirm")
        with page.expect_response(lambda r: r.request.method == "POST" and r.url == base + "/api/tasks/batch") as archived:
            step("确认实际名单", confirmation.locator("#customDialogConfirmBtn").click)

        assert archived.value.ok, archived.value.text()
        with server.db_conn() as db:
            states = {row["id"]: row["status"] for row in db.execute("SELECT id,status FROM tasks")}
            assert states == {source_id: "archived", active_id: "archived", tid: "archived"}, states
            link = db.execute("SELECT task_id FROM documents WHERE filename=? AND task_id IN (?,?)",
                              (source_name, tid, source_id)).fetchall()
            assert {row["task_id"] for row in link} == {source_id, tid}, link
        assert len(acts) <= 12 and not errors, (acts, errors)
        snap("04-complete")
        print("PASS: %d actions with preview and explicit confirmation: %s" % (len(acts), " → ".join(acts)))
        browser.close()


if __name__ == "__main__":
    main()
