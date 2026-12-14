"""Isolated 3.6 navigation, preference, agenda and quick archive regression."""
import os
from datetime import date
from ux_browser_smoke import expect, sandbox, sync_playwright


def main():
    with sandbox() as (server, base), sync_playwright() as pw:
        for i in range(14):
            server.create_task_record({"title": "社区活动通知 %02d" % i, "deadline": date.today().isoformat(),
                                       "auto_ai": False})
        server.upsert_important_record({"title": "活动场所清单", "content_md": "资料室"})
        b = pw.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        p = b.new_page(viewport={"width": 1366, "height": 768}, locale="zh-CN")
        errors = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.set_default_timeout(4000)
        q = p.locator
        p.goto(base)
        expect(q("#note")).to_be_visible()
        p.evaluate("localStorage.setItem('gw_layout','classic')")
        p.reload()
        expect(q("#note")).to_be_visible()
        p.evaluate("window.savedRail=document.querySelector('#rail')")
        q("#list [data-a=select]").nth(8).click()
        text = q("#subject").inner_text()
        q("#note").fill("保留在本页")
        y = q("#list").evaluate("e=>e.scrollTop")
        q("#tabBtnSchedule").click()
        expect(q("#schAgendaContainer .sch-card")).to_have_count(14)
        q("#agendaSide [aria-current=date]").click()
        expect(q("#schSummaryLine")).to_contain_text("共 14 条")
        q("#schAgendaContainer .sch-card-ops summary").first.click()
        expect(q("#schAgendaContainer details[open] .task-more-panel")).to_be_visible()
        p.keyboard.press("Escape")
        p.evaluate("window.scrollTo(0,250)")
        scroll = p.evaluate("window.scrollY")
        for tab in ["Archives", "Library", "Recurring", "Summary", "Schedule", "Workbench"]:
            q("#tabBtn"+tab).click()
            expect(q("#tabBtn"+tab)).to_have_attribute("aria-current", "page")
            assert p.evaluate("window.savedRail===document.querySelector('#rail')")
            if tab == "Schedule":
                assert p.evaluate("window.scrollY") == scroll
                assert p.evaluate("STATE.schRange") == "date"
        expect(q("#note")).to_have_value("保留在本页")
        expect(q("#subject")).to_have_text(text)
        assert q("#list").evaluate("e=>e.scrollTop") == y
        q("#taskFilter").click()
        q("#filterName").fill("通知 02")
        q("#filterForm .primary").click()
        expect(q("#list [data-a=select]")).to_have_count(1)
        expect(q("#queueQuery")).to_have_value("通知 02")
        q("#queueQuery").press("Escape")
        expect(q("#list [data-a=select]")).to_have_count(14)
        print("PASS shared shell, preserved selection, draft, list, agenda date and scroll")

        q("[data-a=custom]").click()
        q('[data-key=archives] [type=text]').fill("资料室")
        q('[data-key=archives] [data-shift="-1"]').click()
        q('[data-key=quick] [type=checkbox]').check()
        q('[data-key=library] [type=checkbox]').uncheck()
        q('[data-key=quick]').drag_to(q('[data-key=active]'))
        q('[data-pref-tab=display]').click()
        for pref, value in {"start":"schedule", "primary":"quick", "view":"card", "tone":"blue",
                            "range":"week", "width":"232", "split":"47"}.items():
            q(f"[data-pref={pref}]").select_option(value)
        q("[data-pref=large]").check()
        q("[data-tool=day][type=checkbox]").uncheck()
        with p.expect_download() as export:
            q("#prefExport").click()
        prefs_file=export.value.path()
        assert "社区活动" not in prefs_file.read_text(encoding="utf-8")
        q("#prefReset").click()
        q("#prefFile").set_input_files(str(prefs_file))
        expect(q("#prefStatus")).to_contain_text("已导入")
        q("#prefSave").click()
        p.reload()
        expect(q("#tabSchedule")).to_be_visible()
        expect(q("#schRangeWeek")).to_have_class("active")
        expect(q("#tabBtnArchives")).to_contain_text("资料室")
        expect(q("#nav>button").first).to_have_attribute("id", "tabBtnQuick")
        expect(q("#tabBtnLibrary")).to_be_hidden()
        expect(q("#desk .day")).to_be_hidden()
        expect(q("#btnToggleOmnibox")).to_contain_text("随手存")
        expect(q("#zoom")).to_have_attribute("aria-pressed", "true")
        assert q("#rail").bounding_box()["width"] == 232
        q("#settingsBtn").click()
        q("#deskPop [data-v=library]").click()
        expect(q("#tabLibrary")).to_be_visible()
        q("#tabBtnWorkbench").click()
        expect(q(".tasks-grid")).to_be_visible()
        q("#collapseNav").click()
        assert q("#rail").bounding_box()["width"] < 80
        q("#collapseNav").click()
        print("PASS reorder, rename, hide, recovery, default view, startup, primary button, reading")

        q("#btnToggleOmnibox").click()
        q("#quickText").fill("活动登记单\n备注正文")
        p.keyboard.press("Escape")
        q("#btnToggleOmnibox").click()
        expect(q("#quickText")).to_have_value("活动登记单\n备注正文")
        q("#quickText").press("Control+Enter")
        expect(q("#quickBackdrop")).to_be_hidden()
        q("#tabBtnQuick").click()
        expect(q(".shelf-item")).to_have_count(1)
        expect(q(".shelf-item")).to_contain_text("活动登记单")
        q("#shelfNew").click()
        q("#quickInput").set_input_files([{"name":"领取确认.txt","mimeType":"text/plain","buffer":b"example"}])
        q("#quickExtras summary").click()
        q("#quickTags").fill("签收 备用")
        q("#quickForm").evaluate("""el=>{
          const dt=new DataTransfer();
          dt.items.add(new File(['data'],'备用.txt',{type:'text/plain'}));
          el.dispatchEvent(new DragEvent('drop',{bubbles:true,dataTransfer:dt}));
          const clip=new DataTransfer();
          const raw=atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=');
          clip.items.add(new File([Uint8Array.from(raw,x=>x.charCodeAt(0))],'image.png',{type:'image/png'}));
          el.dispatchEvent(new ClipboardEvent('paste',{bubbles:true,clipboardData:clip}));
        }""")
        expect(q("#quickFiles>div")).to_have_count(3)
        def lose_response(route):
            assert route.fetch().ok
            route.abort()

        p.route("**/api/archives", lose_response, times=1)
        q("#quickSubmit").click()
        expect(q("#quickError")).to_contain_text("重试")
        expect(q("#quickFiles>div")).to_have_count(3)
        q("#quickSubmit").click()
        expect(q(".shelf-item")).to_have_count(2)
        q("#openSearch").click()
        q("#globalSearchInput").fill("领取确认")
        q("#globalSearchInput").press("Enter")
        q("#searchMatchedContent .shelf-result").filter(has_text="领取确认").first.click()
        expect(q("#shelfReader h2")).to_contain_text("领取确认")
        expect(q(".shelf-quick")).to_be_visible()
        q("#shelfReader [data-s=edit]").click()
        q("#shelfRegular").check()
        q("#shelfCat").fill("活动")
        q("#shelfTask").select_option("1")
        q("#shelfLink").select_option("1")
        q("#shelfReader [data-s=save]").click()
        expect(q("#shelfSaveState")).to_have_text("已保存")
        q("#shelfReader [data-s=cancel]").click()
        expect(q("#shelfReader .shelf-links")).to_contain_text("活动场所清单")
        expect(q("#shelfReader .shelf-links")).to_contain_text("社区活动通知")
        with server.db_conn() as db:
            assert db.execute("SELECT count(*) FROM archives WHERE is_quick=1").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM documents WHERE archive_id IS NOT NULL").fetchone()[0] == 3
        q("#shelfReader [data-s=related]").click()
        expect(q("#shelfReader .shelf-links")).to_contain_text("领取确认")
        p.evaluate("leaveSearchVisit()")
        q("[data-a=custom]").click()
        q("#prefReset").click()
        q("#prefSave").click()
        p.reload()
        expect(q("#note")).to_be_visible()
        expect(q("#tabBtnLibrary")).to_be_visible()
        expect(q("#tabBtnQuick")).to_be_hidden()
        print("PASS text, files, drop, paste, search, promotion, references and reset")
        for width in (320, 390, 768, 801, 1024, 1152, 1366, 1920):
            p.set_viewport_size({"width":width,"height":768})
            for tab in ("Schedule","Archives","Library","Recurring","Summary","Workbench"):
                if q("#menu").is_visible():
                    q("#menu").click()
                q("#tabBtn"+tab).click()
                expect(q("#main" if tab=="Workbench" else "#tab"+tab)).to_be_visible()
                p.wait_for_timeout(70)
                dimensions = p.evaluate("""[document.documentElement, document.querySelector('#desk header'),
                    document.querySelector('#taskBar')].map(el=>el.scrollWidth-el.clientWidth)""")
                assert max(dimensions)<=2, (width,tab,dimensions)
        assert not errors, errors
        print("PASS 8 widths across 7 sections")
        b.close()


if __name__ == "__main__":
    main()
