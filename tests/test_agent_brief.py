"""Offline, deterministic checks for the scope, size and cache semantics of a brief."""
import sqlite3
import unittest

import memory_store as store


class BriefTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        store.init_memory_tables(self.conn)

    def add(self, key, **updates):
        value = dict(mem_key=key, kind="rule", title="样例 " + key,
                     rule_text="合成内容", priority=1, scope="global")
        value.update(updates)
        return store.upsert_memory(self.conn, value, None)

    def brief(self, scene="", **kw):
        return store.build_memory_brief(self.conn, scene=scene, ensure_tables=False, **kw)

    def test_p1_never_widens_scope_and_pending_does_not_leak(self):
        for key in ("rule.naming_prefix", "rule.no_notes", "rule.role_conservative",
                    "rule.title_plain", "rule.solicit_feedback", "rule.doc_backup"):
            self.add(key)
        self.add("draft.only", scope="draft")
        self.add("unconfirmed", review_status="pending_review")
        self.add("off", enabled=False)
        self.assertEqual(self.brief("task")["count"], 4)
        self.assertEqual(self.brief("report")["count"], 0)
        self.assertEqual(self.brief("search")["count"], 0)
        self.assertNotIn("doc_backup", self.brief("task")["text"])
        self.assertIn("doc_backup", self.brief("edit")["text"])
        self.assertIn("solicit_feedback", self.brief("task", query="反馈件")["text"])
        self.assertNotIn("draft.only", self.brief("feedback")["text"])
        audit = self.brief("all")
        self.assertEqual(audit["count"], 7)
        self.assertNotIn("unconfirmed", audit["text"])
        self.assertNotIn("off", audit["text"])

    def test_custom_scope_and_triggers_override_suggestions(self):
        self.add("rule.doc_backup", scope="report")
        self.add("office", scope="archive", triggers=["签到", "录音"])
        self.add("only", scope="always", priority=3)
        self.add("manual", priority=3)
        self.assertNotIn("doc_backup", self.brief("edit")["text"])
        self.assertIn("doc_backup", self.brief("report")["text"])
        self.assertNotIn("office", self.brief("archive")["text"])
        self.assertIn("office", self.brief("archive", query="会议录音")["text"])
        self.assertNotIn("office", self.brief("report", query="会议录音")["text"])
        self.assertIn("only", self.brief("search")["text"])
        self.assertNotIn("manual", self.brief("search")["text"])
        self.assertIn("manual", store.search_memories(self.conn, "manual")["text"])

    def test_cache_is_specific_to_request_and_rule_revision(self):
        self.add("rule.test")
        entry = self.brief("task", query="甲")
        key, rev = entry["cache_key"], entry["revision"]
        self.assertTrue(self.brief("task", query="甲", since_key=key)["unchanged"])
        self.assertFalse(self.brief("task", query="乙", since_key=key)["unchanged"])
        self.assertFalse(self.brief("task", query="甲", max_chars=420, since_key=key)["unchanged"])
        self.assertFalse(self.brief("report", since_rev=rev)["unchanged"])
        self.assertTrue(self.brief(since_rev=rev)["unchanged"])
        self.add("rule.other")
        self.assertFalse(self.brief("task", query="甲", since_key=key)["unchanged"])

    def test_budget_skips_whole_rule_never_truncates_it(self):
        self.add("large", rule_text="长段落" * 300)
        self.add("short")
        brief = self.brief("draft", max_chars=128, record_hits=False)
        self.assertEqual(brief["count"], 1)
        self.assertEqual(brief["omitted"], 1)
        self.assertNotIn("长段落", brief["text"])
        self.assertIn("short", brief["text"])
        self.assertLessEqual(len(brief["text"]), 128)
        self.assertLessEqual(len(self.brief(max_chars=20)["text"]), 20)
        self.assertEqual(self.conn.execute("SELECT sum(hit_count) FROM agent_memories").fetchone()[0], 0)
        self.brief(max_chars=128)
        self.assertEqual(self.conn.execute("SELECT sum(hit_count) FROM agent_memories").fetchone()[0], 1)

    def test_near_budget_always_warns_plain_text_consumers(self):
        self.add("sample", rule_text="甲" * 55)
        self.add("other", rule_text="乙" * 60)
        result = self.brief("task", max_chars=120)
        self.assertEqual(result["omitted"], 1)
        self.assertIn("另有1条", result["text"])
        self.assertIn("甲" * 55, result["text"])
        self.assertLessEqual(len(result["text"]), 120)

    def test_prompts_do_not_change_database(self):
        self.add("event", scope="task", triggers=["签到表"])
        writes = self.conn.total_changes
        prompt, hits = store.get_active_memory_prompt(self.conn, scope="task", query="请准备签到表", ensure_tables=False)
        self.assertEqual(hits[0]["mem_key"], "event")
        self.assertIn("合成内容", prompt)
        self.assertEqual(self.conn.total_changes, writes)
        self.assertEqual(store.get_active_memory_prompt(self.conn, scope="draft", ensure_tables=False), ("", []))
