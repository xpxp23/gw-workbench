"""Diagnostic for the workbench views. Uses only the repository's synthetic UI fixture.
Run from the checkout with Playwright + Chromium. GW_TEST_CHROMIUM can select a browser.
Print observations, not pass/fail expectations. No external model or live workspace.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from ux_browser_smoke import expect, hold_first, sandbox, sync_playwright
from workbench_visual_check import seed


def observe(page, base):
    out = {}
    page.set_default_timeout(5500)
    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/") else r.abort())
    loc = page.locator
    read = page.evaluate
    page.goto(base + "/?view=files")
    rows = loc(".min-list-item")
    expect(rows).to_have_count(18)
    out["first_screen"] = rows.evaluate_all("""els => {
        const visible=els.filter(e=>e.getBoundingClientRect().bottom<=innerHeight)
        const first=els[0].getBoundingClientRect()
        const controls='button,a[href],input,select,summary,[role=button]'
        return {top:first.top, visible:visible.length,
            due:visible.filter(e=>e.matches('.lv-danger')).length,
            controls_above:[...document.querySelectorAll(controls)].filter(el=>{
                const r=el.getBoundingClientRect()
                return r.width && r.height && r.bottom<=first.top && r.left>=first.left-5
            }).length, widths:['.min-list-title','.min-list-sub','.min-quick-ops','.badge']
                .map(k=>[k, Math.round(els[0].querySelector(k).getBoundingClientRect().width)])}
    }""")
    loc('#minExtPills [data-ext="doc"]').click()
    out["docx_filter_with_only_txt_and_md"] = rows.count()
    loc('#minExtPills [data-ext=""]').click()
    quick = loc("#minQuickFilterInput")
    quick.fill("物资登记表")
    expect(rows).to_have_count(1)
    loc("#btnFoldAllMin").click()
    quick.fill("")
    expect(rows).to_have_count(18)
    out["expanded_after_filter_reset"] = loc(".min-list-item:not(.is-folded)").count()
    loc("#btnFoldAllMin").click()
    quick.fill("物资登记表")
    expect(rows).to_have_count(1)
    loc("#views [data-v=card]").click()
    out["cards_after_view_change"] = loc(".tasks-grid .task-card").count()
    loc("#views [data-v=files]").click()
    quick.fill("")
    expect(rows).to_have_count(18)
    loc("#wbSortSelect").select_option("deadline_asc")
    loc("#minLayoutGridBtn").click()
    page.set_viewport_size({"width":1093,"height":614})
    out["narrow_order"] = read("""() => ({
        sorted:filteredTaskList().slice(0,8).map(t=>t.id),
        topDown:[...document.querySelectorAll('.min-grid-cols .min-card')]
          .sort((a,b)=>a.getBoundingClientRect().top-b.getBoundingClientRect().top)
          .slice(0,8).map(e=>+e.id.split('_').pop())})""")
    page.set_viewport_size({"width":1366,"height":768})
    loc("#minLayoutListBtn").click()
    loc("#views [data-v=card]").click()
    progress = loc("#progInput_1")
    progress.fill("尚未提交的进展")
    loc("#chkInput_1").fill("尚未提交的细项")
    first = loc("#task_card_1 .chk-item input").first
    first.click()
    expect(loc("#task_card_1 .chk-item.done")).to_have_count(2)
    out["drafts_after_check"] = [progress.input_value(), loc("#chkInput_1").input_value()]
    release = hold_first(page, "**/api/tasks/1", "PUT")
    progress.fill("先写的进展")
    progress.press("Enter")
    progress.fill("下一条进展")
    release()
    expect(loc("#task_card_1 .prog-text").filter(has_text="先写的进展")).to_have_count(1)
    out["next_draft_after_reply"] = progress.input_value()
    # Simulate a rejected write, leaving the DB unchanged.
    def unavailable(r):
        if r.request.method == "PUT":
            r.fulfill(status=503,json={"error":"模拟保存失败"})
        else:
            r.fallback()
    page.route("**/api/tasks/1", unavailable)
    checkbox = loc("#task_card_1 .chk-item input:not(:checked)").first
    label = checkbox.get_attribute("aria-label")
    with page.expect_response(lambda r: r.status==503):
        checkbox.click()
    page.wait_for_timeout(200)
    out["failed_check"] = {"screen":loc("#task_card_1").get_by_label(label,exact=True).is_checked(),
                            "db_completed":sum(bool(i["done"]) for i in page.request.get(
                                base+"/api/tasks/1").json()["task"]["checklist"]),
                            "screen_completed":loc("#task_card_1 .chk-item input:checked").count()}
    loc("#views [data-v=table]").click()
    inline = loc('input[placeholder*="回车追加进展"]').first
    inline.fill("保存失败时应当保留")
    with page.expect_response(lambda r: r.status==503):
        inline.press("Enter")
    out["ledger_after_failure"] = inline.input_value()
    page.unroute("**/api/tasks/1", unavailable)
    loc("#views [data-v=files]").click()
    # A synthetic prior-month receipt in the client only. No filesystem renames.
    out["cross_month"] = read("""async () => {
        const t=STATE.tasks.find(x=>x.id===1), old=t.folder_rel_path, received=t.received_date
        t.received_date="2001-01-01";t.folder_rel_path="演示/2001-01-01_上月来文"
        const positions={}
        for(const mode of ['deadline_asc','received_asc']){
            setTaskSort(mode)
            positions[mode]={expected:sortTaskList(STATE.tasks).findIndex(x=>x.id===1)+1,
                actual:[...document.querySelectorAll('.min-list-item')].findIndex(e=>e.id==='task_card_1')+1}
        }
        t.folder_rel_path=old;t.received_date=received
        await renderTasks()
        return positions
    }""")
    loc("#btnToggleOmnibox").click()
    loc("#omniText").fill("关于社区志愿服务活动汇总的通知")
    loc("#omniFileInput").set_input_files([
        {"name":name, "mimeType":"text/plain", "buffer":body.encode("utf-8")}
        for name, body in [("来文通知.txt","请各组阅知。"), ("附件.txt","请于明日17:00前提交回执。")]
    ])
    expect(loc("#omniPendingFiles")).to_contain_text("附件.txt")
    loc("#omniReviewBtn").click()
    expect(loc("#editTaskDeadline")).to_be_visible()
    out["review"] = [loc("#editTaskTitleInput").input_value(), loc("#editTaskDeadline").input_value()]
    page.keyboard.press("Escape")
    if loc("#customDialogConfirmBtn").is_visible():
        loc("#customDialogConfirmBtn").click()
    assert read("STATE.omniFiles.length") == 2
    with page.expect_response(base + "/api/tasks") as reply:
        loc("#omniQuickBtn").click()
    created = reply.value.json()["task"]
    out["quick_create"] = [created["title"], created["deadline"]]
    return out


if __name__ == "__main__":
    with sandbox() as (server, origin), sync_playwright() as pw:
        seed(server)
        assert not server.load_config().get("ai_api_base")
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        page = browser.new_page(viewport={"width":1366,"height":768}, locale="zh-CN")
        out = observe(page, origin)
        server.create_task_record({"title":"未报送的演示事项", "status":"pending", "auto_ai":False})
        # Isolated, offline summary with a deliberately unrelated reporting month.
        summary = page.request.post(origin+"/api/ai/summary", data={
            "period_label":"2001年1月阶段性"
        }).json()["summary_markdown"]
        out["unrelated_period"] = summary.splitlines()[3]
        out["progress_of_new_task"] = next((line for line in summary.splitlines()
                                             if "未报送的演示事项" in line), "")
        print(json.dumps(out, ensure_ascii=False, indent=2))
        browser.close()
