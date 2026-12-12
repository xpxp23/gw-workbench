"""Run with python -m unittest discover -s tests -p 'test_schedule*.py'."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import ai_engine
import schedule_store as store
import server


class FixedNow(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 12, 10, 30, tzinfo=tz)


MULTI = "第一批请于12月15日前报送；第二批请于2026年12月20日前报送。"
FYI = "历史材料回顾：明天将举行下一场演练。本说明仅供阅知。"


@patch.object(ai_engine, "datetime", FixedNow)
class RuleTests(unittest.TestCase):
    def test_fyi_history_and_unrelated_dates_are_not_deadlines(self):
        for text in (FYI, "请阅知，明天无需报送。", "签发日期：2026年12月14日。",
                     "12月14日下午3点召开会议，明日有活动。请报送名单。",
                     "明天开会。后天演练。另请提交意见。", "原定12月13日前报送，现取消。"):
            with self.subTest(text=text):
                self.assertEqual(ai_engine.parse_incoming_content(text)["deadline"], "")
        self.assertEqual(ai_engine.parse_incoming_content(FYI)["doc_kind"], "fyi")

    def test_relative_and_calendar_dates(self):
        cases = {
            "请于明日17:00前提交回执。": "2026-12-13",
            "请于今日下班前反馈意见。": "2026-12-12",
            "明天开会，后天交回材料。": "2026-12-14",
            "请于1月5日前报送。": "2027-01-05",
            "请于2028年2月29日之前报送。": "2028-02-29",
            "截止时间：2027-01-25 17:00。": "2027-01-25",
            "请于2026/12/18前报送；另请于12月18日前提交。": "2026-12-18",
            "材料仅供阅知；请于明日反馈处理结果。": "2026-12-13",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(ai_engine.parse_incoming_content(text)["deadline"], expected)

    def test_multi_stage_and_invalid_deadlines_are_reviewed_not_guessed(self):
        parsed = ai_engine.parse_incoming_content(MULTI)
        self.assertEqual(parsed["deadline"], "")
        self.assertTrue(parsed["deadline_needs_confirmation"])
        self.assertEqual([c["date"] for c in parsed["deadline_candidates"]], ["2026-12-15", "2026-12-20"])
        self.assertIn("第一批", parsed["deadline_candidates"][0]["evidence"])
        self.assertEqual(ai_engine._extract_rule_deadline(MULTI), "2026-12-15")
        for invalid in ("2027年2月29日", "2026-04-31", "2026年12月6日25:10", "12月15日09:70"):
            with self.subTest(invalid=invalid):
                result = ai_engine.parse_incoming_content(f"请于{invalid}前报送。")
                self.assertEqual(result["deadline"], "")
                self.assertEqual(result["deadline_candidates"], [])
                self.assertTrue(result["deadline_needs_confirmation"])
                self.assertTrue(result["deadline_warnings"])

    def test_model_cannot_reintroduce_invented_date(self):
        fake = '{"doc_kind":"action","deadline":"2026-12-25"}'
        with patch.object(ai_engine, "call_openai_compatible_api", return_value=fake):
            parsed = ai_engine.parse_incoming_content(FYI, config={"ai_api_base": "mock"})
            self.assertEqual((parsed["doc_kind"], parsed["deadline"]), ("fyi", ""))
            parsed = ai_engine.parse_incoming_content("请于明天提交。", config={"ai_api_base": "mock"})
            self.assertTrue(parsed["deadline_needs_confirmation"])
            self.assertEqual(parsed["deadline"], "")

    def test_meeting_times_are_distinct_from_deadlines(self):
        extract = store._extract_event_time_from_text
        self.assertEqual(extract("请于2026年12月15日下午3点参加会议", 2026), ("2026-12-15", "15:00", "会议"))
        for text in ("请于2026年12月15日15时前报送参会名单", "2027年2月29日16时会议",
                     "原定2026年12月15日16时召开会议，现取消。", "仅供阅知。2026年12月15日16时召开会议。"):
            self.assertEqual(extract(text, 2026)[0], "")


class TemporaryWorkbench(unittest.TestCase):
    """No access to the developer's workspace or configuration."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.workspace = root / "workspace"
        data = root / "data"
        config = {**server.DEFAULT_CONFIG, "workspace_root": str(self.workspace),
                  "demo_data_enabled": False, "ai_api_base": ""}
        patches = patch.multiple(
            server, BASE_DIR=root, DATA_DIR=data, DB_PATH=data / "db.sqlite",
            CONFIG_PATH=data / "config.json", _CONFIG_CACHE=(0.0, None),
            get_lan_ip=lambda: "127.0.0.1",
        )
        patches.start()
        self.addCleanup(patches.stop)
        server.save_config(config)
        server.init_db()

    def api(self, path, body=None, *, method=None, query=None, can_edit=True):
        h = object.__new__(server.WorkbenchHTTPRequestHandler)
        h.headers = {}
        h._check_auth = lambda: (True, can_edit)
        h._is_localhost = lambda: can_edit
        h._is_multipart_request = lambda: False
        h._read_json_body = lambda: dict(body or {})
        results = []
        h._send_json = lambda result, status=200, **kw: results.append((status, result))
        if method == "put":
            h.handle_api_put(path)
        elif body is None:
            h.handle_api_get(path, {k: [str(v)] for k, v in (query or {}).items()})
        else:
            h.handle_api_post(path)
        self.assertEqual(len(results), 1)
        return results[0]


class ScheduleTests(TemporaryWorkbench):
    @patch.object(ai_engine, "datetime", FixedNow)
    def test_quick_add_stops_before_creating_a_folder_or_task(self):
        body = {"raw_notice_text": MULTI, "review_before_create": True}
        self.assertEqual(self.api("/api/tasks", {"raw_notice_text": MULTI})[0], 400)
        code, data = self.api("/api/tasks", body)
        self.assertEqual(code, 200)
        self.assertTrue(data["requires_confirmation"])
        self.assertEqual(data["parsed"]["extracted_text"], MULTI)
        self.assertEqual(len(data["parsed"]["deadline_candidates"]), 2)
        self.assertEqual(self.api("/api/tasks", {"deadline": "2027-02-29"})[0], 400)
        self.assertFalse(list(self.workspace.rglob("00_事项要求与进展.md")))
        with server.db_conn() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        code, data = self.api("/api/tasks", {**body, "deadline": "2026-12-15"})
        self.assertEqual(code, 200)
        self.assertEqual(data["task"]["deadline"], "2026-12-15")
        tid = data["task"]["id"]
        self.assertEqual(self.api(f"/api/tasks/{tid}", {"deadline": "2027-02-29"}, method="put")[0], 400)
        _, no_date = self.api("/api/tasks", {**body, "deadline": ""})
        self.assertEqual(no_date["task"]["deadline"], "")
        self.assertNotIn("auto_schedule", no_date["task"])
        _, fyi = self.api("/api/tasks", {"raw_notice_text": FYI})
        self.assertNotIn("auto_schedule", fyi["task"])

    def test_invalid_intervals_and_partial_updates_fail_without_mutation(self):
        base = {"title": "例会", "start_date": "2026-12-15", "start_time": "16:45"}
        for values in ({"end_time": "13:20"}, {"end_date": "2026-12-14"}, {"end_date": "2027-02-29"},
                       {"start_time": "24:01"}, {"end_time": "25:00"}, {"start_date": "2026-12-15junk"},
                       {"start_time": "", "end_time": "15:00"}):
            with self.subTest(values=values):
                self.assertEqual(self.api("/api/schedules", {**base, **values})[0], 400)
        code, data = self.api("/api/schedules", {**base, "end_date": "2026-12-16", "end_time": "13:20"})
        self.assertEqual(code, 200)
        sid = data["schedule"]["id"]
        for values in ({"end_date": ""}, {"end_date": "2026-12-14"}, {"start_date": "2026-12-16"}):
            self.assertEqual(self.api(f"/api/schedules/{sid}", values, method="put")[0], 400)
        with server.db_conn() as c:
            rows = store.list_schedules(c)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["span_days"], 2)

    def test_eight_hundred_old_items_do_not_hide_today_or_search_targets(self):
        today = date.today()
        day = today.isoformat()
        with server.db_conn() as c:
            c.executemany("INSERT INTO schedules(title,start_date,status,created_at,updated_at) "
                          "VALUES (?,'2000-01-01','done','','')", [(f"历史{i}",) for i in range(800)])
            one = store.create_schedule(c, {"title": "今天", "start_date": day, "notes": "详情"})
            spanning = store.create_schedule(c, {"title": "跨天", "start_date": (today-timedelta(days=3)).isoformat(),
                                                  "end_date": day})
            hidden = store.create_schedule(c, {"title": "个人", "start_date": day, "is_private": True})
            far = store.create_schedule(c, {"title": "以后", "start_date": (today+timedelta(days=3)).isoformat()})
            deleted = store.create_schedule(c, {"title": "已删除", "start_date": day})
            store.delete_schedule(c, deleted["id"])
            c.commit()
        expected = [spanning["id"], one["id"]]
        for path, query in (("/api/bootstrap", {}), ("/api/schedules", {"overview": 1}),
                            ("/api/schedules", {"start": day, "end": day, "status": "pending"})):
            code, data = self.api(path, query=query, can_edit=False)
            self.assertEqual(code, 200)
            self.assertEqual([x["id"] for x in data["schedules"]], expected)
        self.assertEqual(self.api(f"/api/schedules/{hidden['id']}", can_edit=False)[0], 404)
        self.assertEqual(self.api(f"/api/schedules/{deleted['id']}")[0], 404)
        self.assertEqual(self.api(f"/api/schedules/{far['id']}")[1]["schedule"]["title"], "以后")
        self.assertEqual(self.api(f"/api/schedules/{one['id']}")[1]["schedule"]["notes"], "详情")
        _, data = self.api("/api/schedules", query={"offset": 800, "limit": 2}, can_edit=False)
        self.assertEqual(data["total"], 803)
        self.assertTrue(data["has_more"])
        self.assertEqual([x["id"] for x in data["schedules"]], expected)
        self.assertEqual(self.api("/api/schedules", query={"start": "2027-02-29"})[0], 400)

    def test_legacy_sqlite_parameter_limit_and_exact_digest_count(self):
        day = date.today().isoformat()
        terms = " ".join(f"kw{i}" for i in range(220))
        with server.db_conn() as c:
            if hasattr(c, "setlimit"):
                c.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
            c.executemany("INSERT INTO schedules(title,start_date,created_at,updated_at) VALUES (?,?,'','')",
                          [(f"安排{i}", day) for i in range(101)])
            store.create_schedule(c, {"title": "普通会议", "start_date": day, "location": terms})
            self.assertEqual(len(store.list_schedules(c, query=terms)), 1)
            self.assertEqual(len(store.list_schedules(c, query=terms, title_only=True)), 0)
            self.assertEqual(store._load_task_map(c, list(range(1, 2001))), {})
            digest = store.build_schedule_digest(c, range_mode="today")
            self.assertEqual(digest["count"], 102)
            self.assertTrue(digest["truncated"])


class RecurrenceTests(TemporaryWorkbench):
    def make_rule(self, **kwargs):
        payload = {"title_template": "本期汇总-{period}", "freq_type": "weekly",
                   "freq_value": 1, "deadline_offset_days": 0, **kwargs}
        status, data = self.api("/api/recurring", payload)
        self.assertEqual(status, 200)
        return data["id"]

    def test_zero_offset_carries_from_form_to_preview_and_spawn(self):
        rid = self.make_rule()
        key, _, target = server.compute_current_period_key("weekly", 1)
        _, preview = self.api("/api/bootstrap")
        rule = preview["recurring_rules"][0]
        self.assertEqual((rule["deadline_offset_days"], rule["next_deadline"]), (0, target))
        path = f"/api/recurring/{rid}/spawn"
        _, first = self.api(path, {})
        self.assertEqual(first["task"]["deadline"], target)
        self.assertFalse(first["already_spawned"])
        self.assertEqual(server.check_and_spawn_all_recurring(), 0)
        _, second = self.api(path, {})
        self.assertTrue(second["already_spawned"])
        self.assertEqual(first["task"]["id"], second["task"]["id"])
        self.assertIsNone(server.spawn_task_from_recurring_rule(rid))
        with server.db_conn() as c:
            self.assertEqual(c.execute("SELECT last_spawned_period FROM recurring_rules").fetchone()[0], key)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM recurring_spawns").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM schedules").fetchone()[0], 1)

    def test_manual_and_automatic_share_claim_even_after_rule_edit_or_restart(self):
        rid = self.make_rule()
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda idx: server.spawn_task_from_recurring_rule(
                rid, force_manual=bool(idx % 2)), range(12)))
        self.assertEqual(len([r for r in results if r and not r.get("already_spawned")]), 1)
        self.assertEqual(len({r["id"] for r in results if r}), 1)
        server.init_db()
        self.assertEqual(self.api(f"/api/recurring/{rid}", {"freq_type": "monthly"}, method="put")[0], 200)
        self.assertEqual(server.check_and_spawn_all_recurring(), 1)
        self.assertEqual(self.api(f"/api/recurring/{rid}", {"freq_type": "weekly"}, method="put")[0], 200)
        self.assertEqual(server.check_and_spawn_all_recurring(), 0)
        with server.db_conn() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)

    def test_failure_after_task_write_rolls_back_folder_task_and_claim(self):
        rid = self.make_rule()
        with server.db_conn() as c:
            c.execute("""CREATE TRIGGER schedule_test_fail BEFORE UPDATE OF last_spawned_period
                         ON recurring_rules BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
            c.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test rollback"):
            server.spawn_task_from_recurring_rule(rid)
        self.assertFalse(list(self.workspace.rglob("*本期汇总*")))
        with server.db_conn() as c:
            for table in ("recurring_spawns", "tasks", "schedules"):
                self.assertEqual(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT last_spawned_period FROM recurring_rules").fetchone()[0], "")
            c.execute("DROP TRIGGER schedule_test_fail")
            c.commit()
        self.assertEqual(server.check_and_spawn_all_recurring(), 1)
        self.assertEqual(len(list(self.workspace.rglob("00_事项要求与进展.md"))), 1)

    def test_legacy_suffix_and_deleted_task_do_not_resurrect(self):
        rid = self.make_rule()
        key, _, _ = server.compute_current_period_key("weekly", 1)
        with server.db_conn() as c:
            c.execute("UPDATE recurring_rules SET last_spawned_period = ?", (key + "_12120935",))
            c.commit()
        self.assertEqual(server.check_and_spawn_all_recurring(), 0)
        self.assertTrue(server.spawn_task_from_recurring_rule(rid, force_manual=True)["already_spawned"])
        another = self.make_rule(freq_type="custom_days", freq_value=7)
        task = server.spawn_task_from_recurring_rule(another)
        self.assertEqual(task["deadline"], date.today().isoformat())
        with server.db_conn() as c:
            c.execute("DELETE FROM tasks WHERE id = ?", (task["id"],))
            c.commit()
        self.assertIsNone(server.spawn_task_from_recurring_rule(another))
        self.assertIsNone(server.spawn_task_from_recurring_rule(another, force_manual=True)["id"])

    def test_validation_and_signed_offset(self):
        for invalid in ({"freq_type": "never"}, {"freq_value": 0}, {"freq_type": "weekly", "freq_value": 8},
                        {"deadline_offset_days": 1.5}, {"deadline_offset_days": "not a number"}):
            self.assertEqual(self.api("/api/recurring", {"title_template": "台账", **invalid})[0], 400)
        rid = self.make_rule(deadline_offset_days=2)
        self.assertEqual(self.api(f"/api/recurring/{rid}", {"deadline_offset_days": "-1"}, method="put")[0], 200)
        self.assertEqual(self.api(f"/api/recurring/{rid}", {"freq_value": 0}, method="put")[0], 400)
        task = server.spawn_task_from_recurring_rule(rid)
        self.assertEqual(task["deadline"], (date.today()-timedelta(days=date.today().isoweekday())).isoformat())


if __name__ == "__main__":
    unittest.main()
