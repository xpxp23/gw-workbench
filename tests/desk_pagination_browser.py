"""Search return and records pagination against an isolated index."""
import os

from ux_browser_smoke import expect, sandbox, sync_playwright


def main():
    with sandbox() as (server, base), sync_playwright() as pw:
        with server.db_conn() as conn:
            stamp = "2026-12-01 08:10:00"
            for i in range(1, 206):
                conn.execute(
                    "INSERT INTO tasks(id,title,category,status,created_at,updated_at,folder_rel_path,deadline) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (i, f"计划{i}号", server.DEFAULT_TASK_CATEGORY, "pending", stamp, stamp, f"事项{i}", "2027-01-01"))
                conn.execute(
                    "INSERT INTO important_records(title,content_md,created_at,updated_at,folder_rel_path) "
                    "VALUES (?,?,?,?,?)", (f"底数{i}号", f"重要数据{i}", stamp, stamp, f"记录{i}"))
            conn.commit()
        browser = pw.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1366, "height": 768}, locale="zh-CN")
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("dialog", lambda dialog: dialog.dismiss())
        page.goto(base)
        el = page.locator
        rows = el("#list [data-a=select]")
        expect(rows).to_have_count(40)
        rows.nth(4).click()
        first = el("#subject").inner_text()
        el("#note").fill("草稿")
        el("#desk .task-pager button").last.click()
        expect(el("#subject")).not_to_have_text(first)
        el("#desk .task-pager button").first.click()
        rows.nth(4).click()
        expect(el("#note")).to_have_value("草稿")
        el("#openSearch").click()
        el("#globalSearchInput").fill("计划73号")
        el("#globalSearchInput").press("Enter")
        el("#searchMatchedContent .search-res-item").filter(has_text="计划73号").first.click()
        expect(el("#subject")).to_have_text("计划73号")
        el("#returnSearchBtn").click()
        expect(el("#searchResultsBox")).to_be_visible()
        page.keyboard.press("Escape")
        expect(el("#subject")).to_have_text(first)
        expect(el("#note")).to_have_value("草稿")
        el("#tabBtnArchives").click()
        records = el("#shelfList .shelf-item")
        expect(records).to_have_count(80)
        el("#shelfQuery").fill("重要数据13")
        expect(records).to_have_count(11)
        expect(el("#shelfCount")).to_contain_text("11 条")
        el("#shelfQuery").fill("重要数据")
        expect(records).to_have_count(80)
        expect(el("#shelfCount")).to_contain_text("205 条")
        el("#shelfList").evaluate("el=>el.scrollTop=el.scrollHeight")
        expect(records).to_have_count(160)
        el("#shelfList").evaluate("el=>el.scrollTop=el.scrollHeight")
        expect(records).to_have_count(205)
        assert not errors, errors
        browser.close()
        print("OK: 205 records and tasks, cross-page draft, search return, server pagination")


if __name__ == "__main__":
    main()
