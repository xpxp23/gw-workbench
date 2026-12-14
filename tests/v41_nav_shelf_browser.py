"""End-to-end 1080p checks for v4.1.0 accordion sidebar categories, category manager, and shelf browsing."""
import base64
import os
from datetime import date

from ux_browser_smoke import sandbox, sync_playwright, expect


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aRX0AAAAASUVORK5CYII="
)


def main():
    with sandbox() as (app, base), sync_playwright() as pw:
        app.create_task_record(dict(
            title="冬季防灾会商通知", category="01_需反馈意见",
            summary="请及时反馈意见。", auto_ai=False,
        ))
        app.create_task_record(dict(
            title="省厅防火专项通知", category="02_省及潍坊来文",
            summary="做好隐患排查。", auto_ai=False,
        ))
        done_task = app.create_task_record(dict(
            title="已办结防汛总结", category="01_需反馈意见",
            summary="已完成归档。", auto_ai=False,
        ))
        with app.db_conn() as conn:
            conn.execute("UPDATE tasks SET status='archived' WHERE id=?", (done_task["id"],))
            conn.commit()

        today = date.today().isoformat()
        app.create_archive_record(dict(
            title="冬季防灾会商会记录", category="会议记录", archive_date=today,
            tags=["会商", "防灾"], notes_md="会议主要内容与议定事项。",
            files=[
                dict(filename="会场照片.png", raw_bytes=PNG_1X1),
                dict(filename="会议签到表.txt", raw_bytes="签到名单".encode()),
                dict(filename="发言录音.wav", raw_bytes=b"RIFF"),
            ],
        ))
        app.create_archive_record(dict(
            title="12345回访与台站维护", category="外勤照片", archive_date=today,
            tags=["回访12345"], notes_md="现场回访和台站检查照片。",
            files=[dict(filename="台站照片.png", raw_bytes=PNG_1X1)],
        ))
        app.create_archive_record(dict(
            title="防汛汇报材料（常用）", category="汇报材料", archive_date=today,
            is_pinned=True, notes_md="全县防汛抗旱工作汇报材料。",
        ))
        app.create_archive_record(dict(
            title="未分类临时备忘", category="未分类", archive_date=today,
            notes_md="暂时不纠结分类，先存进来。",
        ))

        browser = pw.chromium.launch(executable_path=os.getenv("GW_TEST_CHROMIUM") or None)
        p = browser.new_page(viewport={"width": 1920, "height": 1080}, locale="zh-CN")
        p.set_default_timeout(5000)
        errors = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        q = p.locator
        p.goto(base)

        # 1. Active tasks: accordion open for active, closed for others, no standalone tabBtnCategories
        expect(q("#tabBtnCategories")).to_have_count(0)
        expect(q('.nav-cat-group[data-group="active"]')).to_be_visible()
        expect(q('.nav-cat-group[data-group="archives"]')).to_be_hidden()
        expect(q('.nav-cat-group[data-group="library"]')).to_be_hidden()
        expect(q('.nav-cat-group[data-group="archived"]')).to_be_hidden()
        q('.nav-cat-group[data-group="active"] .nav-cat-item[data-v="01_需反馈意见"]').click()
        expect(q("#heading")).to_have_text("需反馈意见")
        expect(q("#list [data-a=select]")).to_have_count(1)
        q("#tabBtnWorkbench").click()
        expect(q("#list [data-a=select]")).to_have_count(2)

        # 2. Switch to 资料库: archives expands, active auto-collapses
        q("#tabBtnArchives").click()
        expect(q('.nav-cat-group[data-group="archives"]')).to_be_visible()
        expect(q('.nav-cat-group[data-group="active"]')).to_be_hidden()
        expect(q("#shelfList .shelf-item")).to_have_count(4)

        # Click category in sidebar -> filters & pre-fills QuickStore
        q('.nav-cat-group[data-group="archives"] .nav-cat-item[data-v="会议记录"]').click()
        expect(q("#tabArchives h1")).to_have_text("会议记录")
        expect(q("#shelfList .shelf-item")).to_have_count(1)
        q("#shelfNew").click()
        expect(q("#quickCat")).to_have_value("会议记录")
        q("#quickCancel").click()

        # Click 未分类 in sidebar
        q('.nav-cat-group[data-group="archives"] .nav-cat-item[data-v="__uncategorized__"]').click()
        expect(q("#tabArchives h1")).to_have_text("未分类")
        expect(q("#shelfList .shelf-item")).to_have_count(1)
        q("#tabBtnArchives").click()
        expect(q("#shelfList .shelf-item")).to_have_count(4)

        # One-click media kind filter bar
        q('#shelfKindBar button[data-v="image"]').click()
        expect(q("#shelfList .shelf-item")).to_have_count(2)
        q('#shelfKindBar button[data-v=""]').click()
        expect(q("#shelfList .shelf-item")).to_have_count(4)

        # Dense & Grid overview views
        q("#shelfDense").click()
        assert q("#shelfList").evaluate("el => el.classList.contains('is-dense')")
        q("#shelfGrid").click()
        assert q("#shelfLayout").evaluate("el => el.classList.contains('is-grid')")
        expect(q("#shelfList .shelf-card")).to_have_count(4)
        q("#shelfList .shelf-card").first.click()
        expect(q("#shelfReader .shelf-back")).to_contain_text("返回总览")
        q("#shelfReader .shelf-back").click()
        assert not q("#shelfLayout").evaluate("el => el.classList.contains('is-reading')")

        # 3. Switch to 全部文件 -> library expands, archives auto-collapses
        q("#tabBtnLibrary").click()
        expect(q('.nav-cat-group[data-group="library"]')).to_be_visible()
        expect(q('.nav-cat-group[data-group="archives"]')).to_be_hidden()

        # 4. Switch to 已办结事项 -> archived expands, library auto-collapses
        q("#tabBtnArchived").click()
        expect(q('.nav-cat-group[data-group="archived"]')).to_be_visible()
        expect(q('.nav-cat-group[data-group="library"]')).to_be_hidden()
        q('.nav-cat-group[data-group="archived"] .nav-cat-item[data-v="01_需反馈意见"]').click()
        expect(q("#list [data-a=select]")).to_have_count(1)

        # 5. Category editor modal accessible from sidebar
        q('.nav-cat-group[data-group="archived"] .nav-cat-manage').click()
        expect(q("#shelfFoldersBackdrop")).to_be_visible()
        expect(q('#catManagerTabs [data-cat-tab="task"]')).to_have_attribute("aria-pressed", "true")
        q('#catManagerTabs [data-cat-tab="archive"]').click()
        expect(q('#catManagerTabs [data-cat-tab="archive"]')).to_have_attribute("aria-pressed", "true")
        assert q("#shelfFolderRows .shelf-line").count() >= 3

        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
