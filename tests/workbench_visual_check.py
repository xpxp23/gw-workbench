"""Isolated workbench geometry, contrast and keyboard checks.

Run: python tests/workbench_visual_check.py (Playwright with Chromium).
GW_TEST_CHROMIUM chooses the executable; GW_VISUAL_EVIDENCE optionally saves
screenshots. The local HTTP fixture uses only generated data and attachments.
"""
import os
from datetime import date, timedelta
from pathlib import Path

from ux_browser_smoke import expect, sandbox, sync_playwright


SIZES = [(390, 844), (768, 1024), (1024, 768), (1093, 614), (1366, 768), (1920, 1080)]
EVIDENCE = Path(os.environ["GW_VISUAL_EVIDENCE"]).resolve() if os.getenv("GW_VISUAL_EVIDENCE") else None
LONG_TITLE = "关于征集下年度社区公共文化服务重点项目并报送实施方案和经费测算表的通知（演示）"


def seed(server):
    categories = server.list_physical_categories(scope="task")
    titles = [
        LONG_TITLE, "本月图书流动服务情况汇总", "部门例会：确认会场及参会名单", "关于开展示范社区阅读推广活动的工作提示",
        "更新活动室物资登记表", "核对本季度图书馆开放时长及服务人次", "关于培训课程计划公开征求意见的函",
        "汇总示范片区 12 月工作简报", "准备年度项目展示交流会发言材料", "梳理活动场地预约流程的改进建议",
        "本周工作复盘与下周安排", "确认第一季度志愿者值班表", "提交资料整理与移交清单", "核对线上课程入库清单",
        "编制图书采购计划及需求说明", "核对各分室月度读者意见", "交流会场地安排及设备确认", "周二午间例会会议纪要",
    ]
    for i, title in enumerate(titles):
        server.create_task_record({
            "title": title, "category": categories[i % min(4, len(categories))], "auto_ai": False,
            "priority": ["紧急", "重要", "普通"][i % 3], "status": "pending" if i % 2 else "in_progress",
            "deadline": (date.today() + timedelta(days=i - 1)).isoformat() if i < 14 else "",
            "doc_number": f"示办函〔2026〕{i + 5}号", "issuing_org": "示例公共服务中心综合办公室",
            "summary": "请各组核对项目、服务对象和经费测算口径，提交申报表和实施方案。",
            "checklist": [{"text": "提交材料", "done": True}, "汇总经费说明", "留存回执"],
            "initial_progress": "示例进展：已收到两组反馈。", "raw_notice_text": "示例通知",
            "files": [
                dict(filename=f"附件{i + 1}：社区公共服务重点项目征集通知与报送须知.txt",
                     raw_bytes="示例通知".encode(), doc_role="incoming"),
                dict(filename="重点项目申报方案及预算测算说明（汇总稿）.md",
                     raw_bytes="示例材料".encode(), doc_role="draft"),
            ],
        })


def capture(page, name):
    if EVIDENCE:
        EVIDENCE.mkdir(exist_ok=True, parents=True)
        page.screenshot(path=str(EVIDENCE / f"{name}-{page.viewport_size['width']}.png"), animations="disabled")


# Composite translucent badge backgrounds over their actual parent surfaces.
CONTRAST = r"""selectors => {
  const rgb = value => value.match(/[.\d]+/g).map(Number);
  const over = (ink, base) => {
    const a = ink.length === 4 ? ink[3] : 1;
    return base.map((c, i) => a * ink[i] + (1 - a) * c);
  };
  const luminance = cols => cols.map(v => {
    v /= 255;
    return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4;
  }).reduce((sum, c, i) => sum + c * [.2126, .7152, .0722][i], 0);
  return selectors.map(sel => {
    const el = document.querySelector(sel);
    if (!el || !el.getClientRects().length) throw Error('missing sample ' + sel);
    const layers = [];
    for (let e = el; e; e = e.parentElement) layers.push(rgb(getComputedStyle(e).backgroundColor));
    const bg = layers.reverse().reduce((base, layer) => over(layer, base), [255,255,255]);
    const fg = over(rgb(getComputedStyle(el).color), bg);
    const pair = [luminance(bg), luminance(fg)].sort((a,b) => a-b);
    return [sel, (pair[1] + .05) / (pair[0] + .05)];
  });
}"""


def check_contrast(page, width):
    loc = page.locator
    samples = ["#btnToggleOmnibox", "#settingsBtn", "#views [aria-pressed=true]", ".min-list-head .btn-primary",
               ".min-list-head .badge-normal", ".min-list-head .badge-danger", ".min-list-head .badge-warning",
               "#wbFocusBar [data-focus=overdue]", "#wbFocusBar [data-focus=soon]"]
    minimum = {}
    for theme in ["light", "dark"]:
        page.mouse.move(0, 0)
        page.evaluate("() => Promise.all(document.getAnimations().map(a => a.finished.catch(()=>{})))")
        ratios = dict(page.evaluate(CONTRAST, samples))
        assert min(ratios.values()) >= 4.5, (theme, ratios)
        minimum[theme] = round(min(ratios.values()), 2)
        if theme == "dark":
            capture(page, "dark")
        if loc("#themeBtn").is_visible():
            loc("#themeBtn").click()
        else:
            loc("#settingsBtn").click()
            loc("#deskPop [data-a=theme]").click()
    return minimum


def check_nav(page):
    loc = page.locator
    before = loc("#tasksContainer").bounding_box()
    loc("#menu").press("Enter")
    expect(loc("#menu")).to_have_attribute("aria-expanded", "true")
    expect(loc("#nav > button:visible")).to_have_count(8)
    expect(loc("#tabBtnRecords")).to_have_count(0)
    expect(loc("#tabBtnWorkbench")).to_be_focused()
    assert loc("#tasksContainer").bounding_box()["width"] == before["width"]
    capture(page, "nav")
    page.keyboard.press("Escape")
    expect(loc("#menu")).to_be_focused()
    loc("#menu").press("Space")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    expect(loc("#scheduleHeading")).to_be_visible()
    expect(loc("#menu")).to_have_attribute("aria-expanded", "false")
    expect(loc("#tabBtnSchedule")).to_have_attribute("aria-current", "page")
    page.keyboard.press("Alt+1")
    expect(loc("#tabBtnWorkbench")).to_have_attribute("aria-current","page")


def check_focus(page, width):
    loc = page.locator
    rows = loc(".min-list-item")
    if width <= 740:
        loc("#wbToolsToggle").click()
    loc("#wbSortSelect").select_option("deadline_asc")
    if width <= 740:
        loc("#wbToolsToggle").click()
    for key, expected in [("due", 2), ("overdue", 1), ("today", 1), ("soon", 3)]:
        chip = loc(f"#wbFocusBar [data-focus={key}]")
        expect(chip.locator("b")).to_have_text(str(expected))
        chip.press("Enter")
        expect(chip).to_have_attribute("aria-pressed", "true")
        expect(rows).to_have_count(expected)
        assert page.evaluate("localStorage.getItem('gw_task_sort')") == "deadline_asc"
        chip.press("Space")
        expect(rows).to_have_count(18)
    expect(rows.first.locator(".min-toggle")).to_have_text(LONG_TITLE)
    if width <= 740:
        loc("#wbToolsToggle").click()
        loc("#minQuickFilterInput").fill("社区公共文化")
        expect(rows).to_have_count(1)
        loc("#wbToolsToggle").click()
        expect(loc("#wbFilterSummary")).to_contain_text("社区公共文化")
        expect(loc("#wbFocusBar [data-focus=due] b")).to_have_text("1")
        loc("#wbFilterSummary button").click()
        expect(rows).to_have_count(18)


def check_details(page, width):
    loc = page.locator
    row = loc(".min-list-item").first
    trigger = row.locator(".min-toggle")
    more = row.locator("summary")
    more.press("Enter")
    expect(row.locator(".task-more-panel a")).to_be_visible()
    page.keyboard.press("Escape")
    expect(more).to_be_focused()
    trigger.press("Enter")
    expect(trigger).to_have_attribute("aria-expanded", "true")
    # Reach file preview with ordinary Tab, without scripting a click or bypassing focus order.
    for _ in range(12):
        page.keyboard.press("Tab")
        if loc(".mf-name:focus").count():
            break
    file = row.locator(".mf-name").first
    expect(file).to_be_focused()
    page.keyboard.press("Space")
    expect(loc("#previewDrawer")).to_be_visible()
    page.keyboard.press("Escape")
    expect(file).to_be_focused()
    trigger.press("Space")
    expect(trigger).to_have_attribute("aria-expanded", "false")
    enter = row.locator(".min-quick-ops .btn-primary")
    enter.press("Enter")
    expect(loc("#drawerTitle")).to_be_focused()
    expect(loc("#drawerTitle")).to_have_text(LONG_TITLE)
    for el in ["#drawerTitle", "#drawerSubMeta", "#taskDetailBody"]:
        assert loc(el).evaluate("e => e.scrollWidth <= e.clientWidth+1"), el
    capture(page, "detail")
    font = "#taskDetailBody .td-summary, #taskDetailBody .prog-text, #taskDetailBody .chk-text"
    sizes = "els => els.map(e => parseFloat(getComputedStyle(e).fontSize))"
    before = loc(font).evaluate_all(sizes)
    assert len(before) == 5, before
    loc('[title="放大字号"]').click()
    assert loc(font).evaluate_all(sizes) == [size + 1 for size in before]
    loc('[title="缩小字号"]').click()
    assert loc(font).evaluate_all(sizes) == before
    summary = loc("#taskDetailBody .td-meta-strip summary")
    summary.press("Enter")
    page.keyboard.press("Tab")
    page.keyboard.press("Escape")
    expect(summary).to_be_focused()
    expect(loc("#previewDrawer")).to_be_visible()
    if width <= 740:
        for sel in ["#taskDetailBody .td-meta-strip .btn-primary", "#taskDetailBody .file-acts .btn",
                    "#taskDetailBody .file-name-link", "#taskDetailBody .inline-input", "#menu"]:
            assert loc(sel).first.bounding_box()["height"] >= 44, sel
    page.keyboard.press("Escape")
    expect(enter).to_be_focused()


def run(page, base, width):
    page.set_default_timeout(5000)
    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/")
               and "/api/ai/" not in r.request.url else r.abort())
    page.goto(base + "/?view=files")
    rows = page.locator(".min-list-item")
    expect(rows).to_have_count(18)
    top = rows.first.bounding_box()["y"]
    visible = rows.evaluate_all("""els => els.filter(e => {
      const r=e.getBoundingClientRect();
      return r.top >= 0 && r.bottom <= innerHeight && r.right <= innerWidth && r.left >= 0;
    }).length""")
    assert page.evaluate("document.documentElement.scrollWidth") == width
    if width == 390:
        assert top <= 300 and visible >= 5, (top, visible)
    if width == 1366:
        assert visible >= 11, visible
    capture(page, "list")
    if width <= 900:
        check_nav(page)
    ratios = check_contrast(page, width)
    check_focus(page, width)
    check_details(page, width)
    if width <= 740:
        page.locator("#wbToolsToggle").click()
    page.locator("#views [data-v=card]").click()
    cards = page.locator(".tasks-grid .task-card")
    expect(cards).to_have_count(18)
    assert page.evaluate("document.documentElement.scrollWidth") == width
    for sel in [".copy-task-path", ".task-body-grid .inline-input-row button", ".chk-clear-btn", ".file-acts .btn"]:
        btn = cards.first.locator(sel).first
        expect(btn).to_be_visible()
        bounds = btn.bounding_box()
        assert 0 <= bounds["x"] <= width - bounds["width"] + 1, (sel, bounds)
    capture(page, "full")
    print(f"PASS {width}: list y={top:.0f}, rows={visible}, full width={width}, min contrast={ratios}", flush=True)


if __name__ == "__main__":
    with sandbox() as (server, base), sync_playwright() as pw:
        seed(server)
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        for width, height in SIZES:
            page = browser.new_page(viewport={"width": width, "height": height}, locale="zh-CN")
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            try:
                run(page, base, width)
                assert not errors, errors
            finally:
                page.close()
        browser.close()
