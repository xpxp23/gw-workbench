"""End-to-end 1080p keyboard, media, reuse and single-item Agent workflow."""
import os
import re
from datetime import date

from ux_browser_smoke import sandbox, sync_playwright, expect


def main():
    with sandbox() as (app, base), sync_playwright() as pw:
        title = "核对冬季联合会商通知"
        task = app.create_task_record(dict(
            title=title, doc_number="函〔2026〕42号", issuing_org="综合办公室",
            is_pinned=True, summary="一段很长的工作要求，内容应当可以原样展开。" * 25, auto_ai=False,
            files=[dict(filename="甲方意见.txt", raw_bytes=b"example", sub_folder="征求意见反馈",
                        doc_role="draft")]))
        app.create_task_record(dict(title="无关事项", auto_ai=False, summary="只有两字"))
        app.upsert_important_record(dict(title="以前的汇报", content_md="重点内容", is_pinned=True))
        a = app.create_archive_record(dict(
            title="冬季会商", archive_date=date.today().isoformat(), linked_task_id=task["id"],
            notes_md="第二部分", files=[dict(filename="会议签到表.txt", raw_bytes="检索隐藏文字".encode()),
                                        dict(filename="发言录音.wav", raw_bytes=b"RIFF")]))
        browser = pw.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        p = browser.new_page(viewport={"width": 1920, "height": 1080}, locale="zh-CN")
        p.set_default_timeout(5000)
        errors = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.on("request", lambda req: errors.append(req.url) if "/api/ai/" in req.url or
             req.url.startswith("http") and not req.url.startswith(base + "/") else None)
        p.add_init_script("""Object.defineProperty(navigator,'clipboard',{value:{
          writeText:async text=>{window.copied=text}
        }})""")
        q = p.locator
        p.goto(base)
        expect(q("#subject")).to_contain_text(title)
        expect(q("#summaryToggle")).to_be_visible()
        lines = "el=>Math.round(el.clientHeight/parseFloat(getComputedStyle(el).lineHeight))"
        assert q("#taskSummary").evaluate(lines) == 2
        q("#summaryToggle").click()
        assert q("#taskSummary").evaluate(lines) >= 3
        q("#summaryToggle").click()
        folder = q(".folder-toggle")
        folder.click()
        expect(folder).to_have_attribute("aria-expanded", "false")
        expect(q(".folder-files .file-name")).to_be_hidden()
        q("#list .queue-line").filter(has_text="无关事项").click()
        expect(q("#summaryToggle")).to_be_hidden()
        p.reload()
        expect(folder).to_have_attribute("aria-expanded", "false")
        transfer = p.evaluate_handle("""() => {
          const d=new DataTransfer(); d.items.add(new File(['reply'],'乙方意见.txt',{type:'text/plain'}));return d
        }""")
        folder.dispatch_event("dragover", {"dataTransfer": transfer})
        folder.dispatch_event("drop", {"dataTransfer": transfer})
        expect(q(".folder-files .file-name")).to_have_count(2)
        expect(folder).to_have_attribute("aria-expanded", "false")
        folder.click()
        expect(q("[data-folder] .folder-files")).to_contain_text("乙方意见.txt")
        q('[data-a="agent"]:visible').first.click()
        expect(q("#handoffText")).to_have_value(re.compile("context T1 --scene read"))
        q('#handoffModes [data-scene="feedback"]').click()
        q("#handoffCopy").click()
        assert "context T1 --scene feedback" in p.evaluate("window.copied")
        q("#tabBtnArchives").click()
        q('.shelf-item[data-v="a1"]').click()
        expect(q("#shelfReader audio")).to_have_count(1)
        q("#shelfQuery").fill("冬季 隐藏文字")
        expect(q(".shelf-match")).to_contain_text("会议签到表.txt")
        expect(q(".shelf-item")).to_have_count(1)
        q("#shelfQuery").fill("")
        expect(q(".shelf-match")).to_have_count(0)
        for _ in range(2):
            q(".shelf-file").filter(has_text="会议签到表").locator("summary").click()
            q('[data-s="reuse"]:visible').click()
            expect(q("#shelfCopyTasks")).to_have_value("1")
            q("#shelfCopyQuery").fill("办公室 42")
            expect(q("#shelfCopyTasks option")).to_have_count(1)
            q("#shelfCopyQuery").press("Enter")
            expect(q("#shelfCopyBackdrop")).to_be_hidden()
        with app.db_conn() as c:
            docs = c.execute("SELECT doc_role,task_id,archive_id FROM documents WHERE filename LIKE '会议签到表%'").fetchall()
            assert len(docs) == 2 and any(d["task_id"] == task["id"] and d["doc_role"] == "draft" for d in docs)
            assert any(d["archive_id"] == a["id"] for d in docs)
        q("#shelfNew").click()
        q("#quickText").fill("单独留存的文字")
        q("#quickPin").check()
        q("#quickExtras summary").click()
        q("#quickTask").select_option("1")
        q("#quickSubmit").click()
        expect(q("#shelfReader h2")).to_contain_text("单独留存的文字")
        q("#shelfReader .shelf-text").dblclick()
        q("#shelfText").fill("补充正文")
        q("#shelfText").press("Control+s")
        expect(q("#shelfSaveState")).to_contain_text("已保存")
        q('[data-s="cancel"]').click()
        expect(q(".shelf-text:visible")).to_have_text("补充正文")
        q('[data-s="task"]').click()
        expect(q("#subject")).to_contain_text(title)
        expect(q("#read")).to_contain_text("会议签到表.txt")
        expect(q("#read")).to_contain_text("单独留存的文字")
        q('[data-a="write"]:visible').first.click()
        expect(q("#splitLeftContentBox")).to_contain_text(title)
        q("#splitFind").fill("以前的汇报")
        expect(q("#splitLeftContentBox")).to_contain_text("重点内容")
        q("#splitFind").fill("单独留存")
        expect(q("#splitLeftContentBox")).to_contain_text("补充正文")
        q("#splitFind").fill("会议签到表")
        expect(q("#splitLeftContentBox")).to_contain_text("检索隐藏文字")
        assert not errors, errors
        browser.close()
        print("OK: 1920x1080 queue, folded upload, handoff, scoped lookup, file reuse and linked notes")


if __name__ == "__main__":
    main()
