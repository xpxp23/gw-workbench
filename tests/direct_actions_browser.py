"""清单直接办理、附件拖放、复制、跨栏目定位。以临时目录中的真实服务运行。"""
import os
from datetime import date

from ux_browser_smoke import expect, sandbox, sync_playwright


def main():
    with sandbox() as (server, base), sync_playwright() as pw:
        title = "关于组织开展冬春自然灾害风险形势会商与低温雨雪冰冻防范工作的通知"
        task = server.create_task_record({
            "title": title, "auto_ai": False, "checklist": ["第一步", "第二步"], "summary": "工作要求",
            "priority": "重要", "doc_number": "来函〔2026〕21号", "issuing_org": "办公室",
            "deadline": date.today().isoformat(), "deadline_time": "17:00",
            "progress_logs": [{"time": "12-12 11:00", "text": "进展 %d" % i} for i in range(5)],
        })
        server.create_task_record({"title": "另一件工作", "auto_ai": False})
        for i in range(3):
            server.upsert_important_record({"title": "资料清单 %d" % i, "category": "文档%d" % i,
                                            "content_md": "正文%d" % i})
        b = pw.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        p = b.new_page(viewport={"width": 1366, "height": 768}, locale="zh-CN")
        p.set_default_timeout(4000)
        errors, downloads = [], []
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.on("download", lambda d: downloads.append(d.suggested_filename))
        p.add_init_script("""Object.defineProperty(navigator,'clipboard',{value:{
          writeText:async text=>{window.copied=text}
        }})""")
        assert p.request.post(base+"/api/recurring", data={"title_template": title*2, "freq_type": "weekly",
                                                          "freq_value": 5, "category": "工作"}).ok
        p.goto(base)
        q = p.locator
        action = lambda key: q("[data-a="+key+"]:visible").first
        first = q('#list [data-v="%s"]' % task["id"])
        first.click()
        expect(q("#subject")).to_have_text(title)
        q("#list .queue-line").filter(has_text="另一件工作").locator(".copy-only").click()
        assert p.evaluate("window.copied") == "另一件工作"
        q("#subject .copy-label").click()
        assert p.evaluate("window.copied") == title
        action("editTitle").click()
        q("#inlineText").fill("名称核对")
        q("#inlineText").press("Escape")
        expect(q("#subject")).to_have_text(title)
        action("status").click()
        q('#deskPop [data-v="pending"]').click()
        expect(action("status")).to_contain_text("待办")
        action("priority").click()
        expect(action("priority")).to_have_text("紧急")
        q(".task-meta [data-label=文号]").click()
        assert p.evaluate("window.copied") == "来函〔2026〕21号"
        expect(q("#read [data-a=more]")).to_have_count(0)
        field = q("#inlineText")
        q(".summary span").dblclick()
        field.fill("已修订要求")
        field.press("Enter")
        expect(q(".summary")).to_contain_text("已修订要求")
        action("deadline").click()
        action("tomorrow").click()
        q("#inlineTime").fill("10:30")
        action("saveEdit").click()
        expect(action("deadline")).to_contain_text("明天 10:30")
        q(".check .item-text").first.dblclick()
        field.fill("修改细项")
        q("#list [data-a=select]").filter(has_text="另一件工作").click()
        first.click()
        expect(field).to_have_value("修改细项")
        field.press("Enter")
        expect(q(".check .item-text").first).to_have_text("修改细项")
        expect(q("[data-check]").first).not_to_be_checked()
        action("addCheck").click()
        q("#newCheck").fill("第三步\n第四步")
        q("#newCheck").press("Enter")
        expect(q(".check")).to_have_count(4)
        q(".check [data-a=removeRow]").first.click()
        expect(q(".check")).to_have_count(3)
        url = base + "/api/tasks/%s" % task["id"]
        assert p.request.put(url, data={"append_check_text": "来自其他窗口"}).ok
        action("copyChecks").click()
        expect(q("#toastBox")).to_contain_text("已复制办理清单")
        q(".toast-undo-btn").click()
        expect(q(".check")).to_have_count(5)
        expect(q(".check").last).to_contain_text("来自其他窗口")
        q("[data-check]").first.click()
        action("clearDone").click()
        expect(q(".check")).to_have_count(4)
        action("clearChecks").click()
        q("#customDialogConfirmBtn").click()
        expect(q(".check")).to_have_count(0)
        q(".toast-undo-btn").click()
        expect(q(".check")).to_have_count(4)
        q("#allLogs summary").click()
        q("#allLogs .item-text").last.dblclick()
        field.fill("已核实往期进度")
        field.press("Enter")
        expect(q("#allLogs .item-text").last).to_have_text("已核实往期进度")
        action("clearLogs").click()
        q("#customDialogConfirmBtn").click()
        expect(q(".progress-row")).to_have_count(0)
        q(".toast-undo-btn").click()
        expect(q(".progress-row")).to_have_count(5)
        q("#logs [data-a=removeRow]").first.click()
        expect(q(".progress-row")).to_have_count(4)
        q(".toast-undo-btn").click()
        expect(q(".progress-row")).to_have_count(5)

        incoming, draft = q(".file-well[data-role=incoming]"), q(".file-well[data-role=draft]")
        assert incoming.bounding_box()["x"] < draft.bounding_box()["x"]
        for col, name in [(incoming, "[来文]_通知.txt"), (draft, "[材料]_反馈.txt")]:
            transfer = p.evaluate_handle("""name=>{
                const d=new DataTransfer();d.items.add(new File([name],name,{type:'text/plain'}));return d
            }""", name)
            col.dispatch_event("dragover", {"dataTransfer": transfer})
            col.dispatch_event("drop", {"dataTransfer": transfer})
            expect(col.locator(".file-name")).to_have_text(name.split("_")[1])
        expect(q("#omniboxPanel")).to_be_hidden()
        draft.locator(".attachment").drag_to(incoming.locator(".well-head"))
        expect(incoming.locator(".file")).to_have_count(2)
        incoming.locator(".attachment").filter(has_text="反馈").click(button="right")
        action("swap").click()
        expect(draft.locator(".file")).to_have_count(1)
        draft.locator("[data-a=fileMenu]").click()
        action("renameFile").click()
        expect(q("#customDialogInput")).to_have_value("反馈")
        q("#customDialogInput").fill("定稿12.13")
        q("#customDialogConfirmBtn").click()
        expect(draft.locator(".file-name")).to_have_text("定稿12.13.txt")
        action("createFolder").click()
        q("#customDialogInput").fill("汇总")
        q("#customDialogConfirmBtn").click()
        expect(q(".folder-label")).to_contain_text("汇总")
        draft.locator(".attachment").drag_to(q(".folder-label"))
        expect(q("[data-folder] .file-name")).to_have_text("定稿12.13.txt")
        draft.locator(".file").press("F2")
        expect(q("#customDialogInput")).to_have_value("定稿12.13")
        p.keyboard.press("Escape")
        action("pin").click()
        expect(q("#lanPinnedList .pinned-chip")).to_have_count(1)
        q("#list [data-a=select]").filter(has_text="另一件工作").click()
        q("#tabBtnArchives").click()
        expect(q("#shelfReader h2")).to_be_visible()
        q(".shelf-item").first.press("ArrowDown")
        expect(q(".shelf-item").nth(1)).to_have_attribute("aria-current", "true")
        q("#shelfFilters").click()
        q("#shelfCategory").select_option(label="文档0")
        expect(q(".shelf-item")).to_have_count(1)
        expect(q("#shelfReader h2")).to_have_text("资料清单 0")
        q("#shelfReader h2 button").click()
        assert p.evaluate("window.copied") == "资料清单 0"
        q("#shelfOptions [data-s=reset]").click()
        expect(q(".shelf-item")).to_have_count(3)
        q("#nav [data-v=recurring]").click()
        for width in [1806, 1366, 1024, 801, 390, 320]:
            p.set_viewport_size({"width":width, "height":768})
            expect(q(".rule-status").first).to_be_visible()
            assert q(".rule-status").first.evaluate("e=>getComputedStyle(e).whiteSpace==='nowrap' && e.offsetHeight<42")
            assert p.evaluate("document.documentElement.scrollWidth <= innerWidth")
        p.set_viewport_size({"width":1366, "height":768})
        q("#lanPinnedList .pinned-chip").click()
        expect(q("#subject")).to_have_text(title)
        expect(q("#previewDrawer")).to_be_hidden()
        assert not downloads, downloads
        action("taskMenu").click()
        with p.expect_download():
            action("download").click()
        p.reload()
        expect(q("#subject")).to_have_text(title)
        expect(q(".check")).to_have_count(4)
        expect(q("[data-folder] .file-name")).to_have_text("定稿12.13.txt")
        original = server.get_workspace_root() / p.request.get(url).json()["task"]["drafted_files"][0]["rel_path"]
        draft.locator("[data-a=fileMenu]").click()
        action("removeFile").click()
        expect(q("#customDialogCheckbox")).not_to_be_checked()
        q("#customDialogConfirmBtn").click()
        expect(draft.locator(".attachment")).to_have_count(0)
        assert original.is_file()
        q("#list [data-a=select]").filter(has_text="另一件工作").click()
        action("taskMenu").click()
        action("deleteTask").click()
        expect(q("#customDialogCheckbox")).not_to_be_checked()
        expect(q("#customDialogMessage")).to_contain_text("另一件工作")
        q("#customDialogConfirmBtn").click()
        expect(q("#list [data-a=select]")).to_have_count(1)
        expect(q("#subject")).to_have_text(title)
        p.evaluate("()=>{STATE.can_edit=false;renderTasks()}")
        expect(q("#read [data-a=removeRow],#read [data-a=edit],#read [data-a=incoming]")).to_have_count(0)
        expect(q(".check input").first).to_be_disabled()
        assert not errors, errors
        print("OK: in-place actions, copy, undo, split upload, drag, rename, records, recurring, pin and ZIP")
        b.close()


if __name__ == "__main__":
    main()
