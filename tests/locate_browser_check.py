"""定位只改变临时视图，不污染筛选和搜索状态。使用隔离的 Chromium / 本机临时数据库。"""
from datetime import date
import os

from ux_browser_smoke import expect, sandbox, sync_playwright


def check(page, app, base):
    stamp = "2026-11-12 09:00:00"
    cat = app.DEFAULT_TASK_CATEGORY
    with app.db_conn() as c:
        for i in range(1, 66):
            title = ("假日统计事项" + str(i)) if i <= 15 else ("常规项目" + str(i))
            c.execute("INSERT INTO tasks(id,title,category,status,folder_rel_path,created_at,updated_at)"
                      " VALUES(?,?,?,?,?,?,?)", (i, title, cat, "archived" if i <= 15 else "pending",
                                                "分类/" + title, stamp, stamp))
        app.create_schedule(c, {"title": "假日统计议程", "start_date": date.today().isoformat()})
        c.commit()
    app.create_archive_record({"title": "假日统计存档", "files": [
        {"filename": "汇总样例.txt", "raw_bytes": b"fixture"}]})

    page.goto(base + "/?view=files")
    loc = page.locator
    query = loc("#globalSearchInput")
    palette = loc("#searchResultsBox")
    keyword = loc("#minQuickFilterInput")
    category = loc("#wbCatFilter")
    back = loc("#returnSearchBtn")
    mark = palette.locator(".is-kbd-active")
    expect(loc(".min-list-item")).to_have_count(40)
    category.select_option(cat)
    keyword.fill("常规项目")
    page.wait_for_function("STATE.minQuickKw === '常规项目'")
    loc("#wbStatusPills [data-status=pending]").click()
    loc(".task-pager").first.get_by_text("下一页").click()
    page.wait_for_function("_taskPage===2 && _visibleTaskIds.length===10")
    query.fill("假日统计")
    query.press("Enter")
    palette.locator(".search-tab-pill", has_text="待办 (15)").click()
    rows = palette.locator(".search-res-item")
    expect(rows).to_have_count(15)
    row = rows.nth(12)
    expected = row.locator("strong").inner_text()
    row.get_by_text("定位", exact=True).click()
    expect(back).to_be_visible()
    expect(loc("#tasksContainer .min-list-item")).to_have_count(1)
    expect(loc(".pulse-locate")).to_contain_text(expected.replace("[待办事项] ", ""))
    expect(category).to_have_value(cat)
    expect(keyword).to_have_value("常规项目")
    expect(query).to_have_value("假日统计")
    assert page.evaluate("STATE.taskStatusFilter") == "pending"
    back.click()
    expect(palette).to_be_visible()
    expect(query).to_be_focused()
    expect(mark).to_contain_text(expected)
    expect(palette.locator(".search-tab-pill.active")).to_contain_text("待办")
    assert page.evaluate("document.getElementById('searchResultsBox').scrollTop > 0")
    page.wait_for_function("_taskPage===2 && _visibleTaskIds.length===10")

    query.press("Enter")
    expect(back).to_be_visible()
    page.go_back()
    expect(mark).to_contain_text(expected)
    expect(query).to_have_value("假日统计")
    page.wait_for_function("_taskPage===2 && _visibleTaskIds.length===10")
    expect(back).not_to_be_visible()
    for tab, name, selector in (("资料库", "打开资料", "#tabArchives .shelf-item[aria-current=true]"),
                                ("日程", "直达日程", "#schAgendaContainer .sch-card")):
        palette.locator(".search-tab-pill", has_text=tab).click()
        palette.get_by_text(name, exact=True).first.click()
        expect(loc(selector).first).to_be_visible()
        back.click()
        expect(mark).to_have_count(1)
        expect(palette.locator(".search-tab-pill.active")).to_contain_text(tab)
        expect(loc("#tabWorkbench")).to_be_visible()
        expect(keyword).to_have_value("常规项目")
    query.press("Escape")
    expect(palette).not_to_be_visible()
    print("PASS: global locate, explicit return, browser Back, group/row, quick filters, archive and schedule")


def main():
    with sandbox() as (app, base), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1366, "height": 768}, locale="zh-CN")
        page.set_default_timeout(5000)
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/") and
                   "/api/ai/" not in r.request.url else r.abort())
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        check(page, app, base)
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
