"""Optional browser regression test.

Run: python tests/schedule_browser_check.py
Requires Playwright and Chromium. Set GW_CHROMIUM to an existing executable
to use a system browser. No workspace, config or data from the checkout is used.
"""
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import sys
from threading import Thread
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / "tests"))

from test_schedule_dates import TemporaryWorkbench
import schedule_store
import server


class BrowserTest(TemporaryWorkbench):
    def test_schedule_and_intake(self):
        from playwright.sync_api import sync_playwright

        today = date.today()
        with server.db_conn() as conn:
            conn.executemany(
                "INSERT INTO schedules(title,start_date,status,created_at,updated_at) "
                "VALUES (?,'2000-01-01','done','','')", [(f"历史{i}",) for i in range(800)],
            )

            def add(title, delta, notes=""):
                return schedule_store.create_schedule(conn, {
                    "title": title, "start_date": (today + timedelta(days=delta)).isoformat(), "notes": notes,
                })["id"]

            sid = add("今日通知", 0)
            far = add("远期记录", 100, "完整的详情")
            for delta in (2, 3, 6, 7, 14, 15, -1):
                add(f"偏移{delta}", delta)
            conn.commit()

        # TemporaryWorkbench redirects DB, config and workspace before starting
        # this loopback-only server. Its static assets are from the tested tree.
        with ThreadingHTTPServer(("127.0.0.1", 0), server.WorkbenchHTTPRequestHandler) as httpd:
            worker = Thread(target=httpd.serve_forever, daemon=True)
            worker.start()
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(
                        executable_path=os.environ.get("GW_CHROMIUM") or None, headless=True,
                    )
                    try:
                        page = browser.new_page(viewport={"width": 1500, "height": 960})
                        self.check_journey(page, httpd.server_port, today, sid, far)
                    finally:
                        browser.close()
            finally:
                httpd.shutdown()
                worker.join()

    def check_journey(self, page, port, today, sid, far):
        from playwright.sync_api import expect

        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("response", lambda res: errors.append(f"{res.status} {res.url}")
                if res.status >= 400 and "/api/" in res.url else None)
        page.goto(f"http://127.0.0.1:{port}" + "/?layout=classic")
        q = page.locator
        expect(q("#navCntScheduleToday")).to_have_text("1")
        q("#browseModeFullBtn").click()
        expect(q("#wbTodayScheduleBar")).to_contain_text("2 项")
        expect(q("#wbTodayScheduleBar")).not_to_contain_text("偏移3")
        q("#tabBtnSchedule").click()
        expect(q(f"#sch_card_{sid}")).to_be_visible()
        expect(q("#schSummaryLine")).to_contain_text("共 6 条")
        for key, count in (("Today", 1), ("Week", 4), ("Overdue", 1), ("Done", 800), ("All", 809)):
            q("#schRange" + key).click()
            expect(q("#schSummaryLine")).to_contain_text(f"共 {count} 条")
            expect(q("#schAgendaContainer .sch-card")).to_have_count(min(count, 200))
        q("#schSummaryLine button", has_text="下一页").click()
        expect(q("#schSummaryLine")).to_contain_text("201–400")
        q("#schViewMonthBtn").click()
        expect(q("#schCalendarContainer .sch-cal-cell")).to_have_count(42)
        expect(q("#schCalendarContainer .sch-cal-cell.is-today")).to_contain_text("今日通知")

        page.evaluate("id => locateScheduleItem(id)", far)
        expect(q(f"#sch_card_{far}")).to_contain_text("完整的详情")
        q(f"#sch_card_{far} .sch-card-ops button", has_text="编辑").click()
        expect(q("#schInputNotes")).to_have_value("完整的详情")
        q("#schInputAllDay").uncheck()
        q("#schInputStartTime").fill("16:45")
        q("#schInputEndTime").fill("13:20")
        q("#schModalSaveBtn").click()
        expect(q("#scheduleModalBackdrop")).to_be_visible()
        page.evaluate("hideBackdrop('scheduleModalBackdrop')")

        q("#tabBtnWorkbench").click()
        q("#btnToggleOmnibox").click()
        year = today.year + 1
        q("#omniText").fill(f"第一批请于{year}年12月15日前报送；第二批请于{year}年12月20日前报送。")
        q("#omniboxPanel button", has_text="一键入库").click()
        expect(q("#deadlineReview button")).to_have_count(2)
        q("#taskModalBackdrop .btn-primary").click()
        expect(q("#taskModalBackdrop")).to_be_visible()
        with server.db_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        q("#deadlineReview button").last.click()
        expect(q("#editTaskDeadline")).to_have_value(f"{year}-12-20")
        q("#taskModalBackdrop .btn-primary").click()
        expect(q("#taskModalBackdrop")).to_be_hidden()
        with server.db_conn() as conn:
            self.assertEqual(conn.execute("SELECT deadline FROM tasks").fetchone()[0], f"{year}-12-20")

        page.evaluate("openRecurringModal()")
        q("#recTitleTpl").fill("例行工作")
        q("#recOffsetDays").fill("0")
        page.evaluate("saveRecurringModal()")
        page.evaluate("spawnRecurringNow(1)")
        page.evaluate("spawnRecurringNow(1)")
        with server.db_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks WHERE recurring_id=1").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT deadline_offset_days FROM recurring_rules WHERE id=1").fetchone()[0], 0)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
