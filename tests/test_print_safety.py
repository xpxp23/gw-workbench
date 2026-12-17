"""离线打印回归：仅使用临时工作区与命令替身，绝不连接打印机。"""
import contextlib
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import server


class PrintSafety(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="gw-print-test-")))
        self.root = base / "workspace"
        self.root.mkdir()
        stack.enter_context(mock.patch.multiple(
            server, DATA_DIR=base, DB_PATH=base / "test.db", CONFIG_PATH=base / "config.json",
            _STAGING_SESSIONS={}, _PRINT_PREVIEW_CACHE={}, _PRINT_ACTIVE=set(), _WORKSPACE_BINDING=None,
        ))
        server.save_config({"workspace_root": str(self.root), "categories": ["示例"]})
        server.init_db()
        self.ws = server._workspace_id(self.root)
        self.calls = []
        self.paths = [base / "正文.pdf", base / "附件.pdf"]
        for i, path in enumerate(self.paths):
            path.write_bytes(b"%PDF-1.4 test" + bytes([i]))
        self.commands = stack.enter_context(mock.patch.object(server.subprocess, "run", side_effect=self.lp))
        stack.enter_context(mock.patch.object(server.shutil, "which", return_value="mock-only"))
        self.addCleanup(self.cleanup_previews)

    def cleanup_previews(self):
        with server._STAGING_LOCK:
            server._prune_staging_sessions(float("inf"))

    def lp(self, cmd, **kwargs):
        self.assertEqual(cmd[0], "lp")
        path = Path(cmd[-1])
        self.assertNotIn(path, self.paths)
        self.assertEqual(cmd[cmd.index("-d") + 1], "mock-queue")
        self.calls.append((path, path.read_bytes(), int(cmd[cmd.index("-n") + 1])))
        return subprocess.CompletedProcess(cmd, 0, stdout="request id is mock-queue-%d (1 file(s))" % len(self.calls),
                                           stderr="")

    def stage(self, token, revision=1):
        server._STAGING_SESSIONS[(token, self.ws)] = {
            "revision": revision, "specs": [{"kind":"external", "abs_path":str(p.resolve())} for p in self.paths],
            "closed": False, "ts": server.time.time(),
        }
        return {"session_token": token, "revision": revision}

    def stub_convert(self):
        def convert(cmd, **kwargs):
            self.assertNotEqual(Path(cmd[-1]), self.paths[1])
            self.assertEqual(Path(cmd[-1]).read_bytes(), b"office-only")
            out = Path(cmd[cmd.index("--outdir") + 1])
            (out / (self.paths[1].stem + ".pdf")).write_bytes(b"%PDF-1.4 reviewed")
            return subprocess.CompletedProcess(cmd, 0)
        self.commands.side_effect = convert

    def prepare(self, **settings):
        request = {"printer": "mock-queue", "copies": 2, "workspace_id": self.ws,
                   "items": [{"kind": "external", "abs_path": str(p.resolve())} for p in self.paths],
                   **settings}
        pf = server._print_preflight(request, self.root)
        self.assertTrue(pf["can_print"])
        request.update(batch_id=pf["batch_id"], review_id=pf["review_id"])
        for spec, item in zip(request["items"], pf["items"]):
            spec["expected_sha256"] = item["sha256"]
            if item.get("preview_grant"):
                spec["preview_grant"] = item["preview_grant"]
        return request

    def blocked(self, body, reason):
        with self.assertRaises(server._PrintBlocked) as cm:
            server._print_submit(body, self.root)
        self.assertEqual(cm.exception.payload["blocked_reason"], reason)
        return cm.exception.payload

    def status(self, body):
        return server._print_api("/api/local/print/status", {"batch_id": body["batch_id"]}, self.root)

    def test_manifest_covers_order_membership_hashes_and_visible_settings(self):
        r = self.prepare()
        for field, value in (("copies", 3), ("printer", "another"), ("media", "A3"),
                             ("duplex", "two-sided-long-edge"), ("set_mode", "per_file"),
                             ("batch_id", "0" * 32), ("allow_partial", True)):
            self.blocked(dict(r, **{field: value}), "stale_review")
        self.blocked(dict(r, items=r["items"][:1]), "stale_review")
        self.blocked(dict(r, items=r["items"][::-1]), "stale_review")
        self.blocked(dict(r, items=r["items"] * 2), "duplicate_items")
        self.blocked(dict(r, excluded_keys=["unknown"]), "exclusion_mismatch")
        r["items"][0].pop("expected_sha256")
        self.blocked(r, "missing_fingerprint")
        self.assertFalse(self.commands.called)

    def test_stale_native_session_and_missing_member_block_everything(self):
        r = self.prepare()
        session = {"revision": 10, "specs": r["items"], "closed": False}
        server._STAGING_SESSIONS[("print-session", self.ws)] = session
        reviewed = self.prepare(session_token="print-session", revision=10)
        session["revision"] += 1
        self.blocked(reviewed, "stale_review")
        self.paths[1].unlink()
        self.blocked(r, "missing_files")
        self.assertFalse(self.commands.called)

    def test_freeze_all_before_first_lp_and_no_original_path_sent(self):
        r = self.prepare()
        before = [p.read_bytes() for p in self.paths]

        def mutate(cmd, **kwargs):
            if not self.calls:
                self.paths[0].write_bytes(b"changed")
                self.paths[1].unlink()
            return self.lp(cmd, **kwargs)

        self.commands.side_effect = mutate
        sent = server._print_submit(r, self.root)
        self.assertEqual(sent["status"], "sent")
        self.assertEqual([b for _, b, _ in self.calls], before * 2)
        self.assertTrue(all(not path.exists() for path, _, _ in self.calls))
        self.assertEqual([j["job_id"] for j in sent["results"][0]["jobs"]], ["mock-queue-1", "mock-queue-3"])
        # 即使原件不在、签名已因重启更换，也只能查到原回执，不能再打。
        with mock.patch.object(server, "_PRINT_SIGNING_KEY", b"new-key"):
            self.assertEqual(self.status(r), sent)
            self.assertEqual(self.blocked(r, "duplicate_submitted")["receipt"], sent)
            self.blocked(dict(r, copies=3), "batch_conflict")
        self.assertEqual(self.commands.call_count, 4)

    def test_change_during_copy_blocks_before_any_lp(self):
        r = self.prepare()
        copy = server.shutil.copyfile

        def change(src, dst):
            if Path(src) == self.paths[1]:
                self.paths[1].write_bytes(b"new version")
            return copy(src, dst)

        with mock.patch.object(server.shutil, "copyfile", side_effect=change):
            self.blocked(r, "version_mismatch")
        self.assertFalse(self.commands.called)

    def test_office_must_be_opened_confirmed_and_untampered(self):
        self.paths[1] = self.paths[1].with_suffix(".docx")
        self.paths[1].write_bytes(b"office-only")
        r = self.prepare(**self.stage("window-a"))
        self.stub_convert()
        prev = server._print_convert(dict(r, item=r["items"][1]), self.root)
        item = r["items"][1]
        item.update(preview_token=prev["preview_token"], preview_sha256=prev["preview_sha256"])
        self.blocked(r, "incomplete_set")
        item.update(preview_confirmed=True)
        self.blocked(r, "preview_unread")
        ent = server._PRINT_PREVIEW_CACHE[prev["preview_token"]]
        ent["viewed"] = True  # HTTP GET 验证见 test_v43_audit_and_staging.test_03
        Path(ent["pdf_path"]).write_bytes(b"%PDF-1.4 changed")
        self.blocked(r, "preview_mismatch")
        self.assertEqual(self.commands.call_count, 1)

    def test_office_reuses_original_across_options_but_not_another_basket_or_version(self):
        self.paths[1] = self.paths[1].with_suffix(".docx")
        self.paths[1].write_bytes(b"office-only")
        scope = self.stage("window-a")
        original = self.prepare(**scope, media="A4", copies=1)
        self.stub_convert()
        old = original["items"][1]
        preview = server._print_convert(dict(original, item=old), self.root)
        ent = server._PRINT_PREVIEW_CACHE[preview["preview_token"]]
        ent["viewed"] = True
        confirmed = {k: preview[k] for k in ("preview_token", "preview_sha256")}
        confirmed["preview_confirmed"] = True

        changed_options = self.prepare(**scope, media="A3", copies=2, duplex="two-sided-long-edge")
        changed_options["items"][1].update(confirmed)
        preflight = server._print_preflight(changed_options, self.root)
        self.assertTrue(preflight["items"][1]["preview_valid"])
        self.assertNotEqual(original["review_id"], changed_options["review_id"])
        self.blocked(dict(original, media="A3", copies=2), "incomplete_set")
        self.blocked(dict(changed_options, printer="other"), "stale_review")
        other = self.prepare(**self.stage("window-b"), media="A3", copies=1)
        other["items"][1].update(confirmed)
        self.assertFalse(server._print_preflight(other, self.root)["items"][1]["preview_valid"])
        self.blocked(other, "preview_mismatch")
        with self.assertRaises(server._PrintBlocked):
            server._print_convert(dict(other, item=old), self.root)

        new_revisions = self.prepare(**self.stage("window-a", revision=2), media="A3", copies=2)
        new_revisions["items"][1].update(confirmed)
        self.commands.side_effect = self.lp
        result = server._print_submit(new_revisions, self.root)
        self.assertTrue(result["ok"])
        self.assertEqual(self.commands.call_count, 5)  # 一次转换；四个作业实际递交相同 PDF 文件
        self.assertEqual([v for _, v, _ in self.calls[1::2]], [b"%PDF-1.4 reviewed"] * 2)
        self.assertTrue(all("media=A3" in entry[0][0] for entry in self.commands.call_args_list[1:]))

        self.paths[1].write_bytes(b"replaced office")
        changed_source = self.prepare(**self.stage("window-a", revision=2), media="A3")
        changed_source["items"][1].update(confirmed)
        self.assertFalse(server._print_preflight(changed_source, self.root)["items"][1]["preview_valid"])
        self.blocked(changed_source, "preview_mismatch")

    def test_expired_preview_reports_which_file_returns_to_review(self):
        self.paths[1] = self.paths[1].with_suffix(".docx")
        self.paths[1].write_bytes(b"office-only")
        r = self.prepare(**self.stage("window-a"))
        self.stub_convert()
        item = r["items"][1]
        preview = server._print_convert(dict(r, item=item), self.root)
        ent = server._PRINT_PREVIEW_CACHE[preview["preview_token"]]
        ent.update(viewed=True, ts=0)
        item.update(preview_token=preview["preview_token"], preview_sha256=preview["preview_sha256"],
                    preview_confirmed=True)
        result = self.blocked(r, "preview_expired")
        self.assertEqual(result["preview_key"], "ext:" + str(self.paths[1].resolve()))
        self.assertFalse(server._print_preflight(r, self.root)["items"][1]["preview_valid"])
        self.assertEqual(self.commands.call_count, 1)

    def overview(self):
        return server._print_api("/api/local/print/status", {}, self.root)

    def test_unknown_and_recent_separate_across_restart_and_stale_windows(self):
        clean, uncertain, stale = [self.prepare(copies=1) for _ in range(3)]
        self.assertTrue(server._print_submit(clean, self.root)["ok"])
        self.assertEqual(self.overview()["recent_batch_id"], clean["batch_id"])
        self.assertFalse(self.overview()["pending_batch_id"])
        self.commands.side_effect = subprocess.TimeoutExpired("lp", 30)
        result = server._print_submit(uncertain, self.root)
        self.assertEqual(result["status"], "unknown")
        with mock.patch.object(server, "_PRINT_SIGNING_KEY", b"new process"):
            self.assertEqual(self.overview()["recent_batch_id"], clean["batch_id"])
            self.assertEqual(self.overview()["pending_batch_id"], uncertain["batch_id"])
            self.assertEqual(self.status(uncertain)["status"], "unknown")
        self.assertEqual(self.blocked(stale, "receipt_pending")["pending_batch_id"], uncertain["batch_id"])

        ack = self.prepare(copies=1, acknowledged_batch_id=uncertain["batch_id"])
        same_old_ack = self.prepare(copies=1, acknowledged_batch_id=uncertain["batch_id"])
        self.commands.side_effect = self.lp
        self.assertTrue(server._print_submit(ack, self.root)["ok"])
        self.assertEqual(self.overview()["recent_batch_id"], ack["batch_id"])
        self.assertFalse(self.overview()["pending_batch_id"])
        self.assertTrue(self.status(uncertain)["replaced"])
        self.assertFalse(self.status(uncertain)["can_retry"])
        self.blocked(same_old_ack, "batch_ack_stale")
        self.assertEqual(self.commands.call_count, 6)

    def test_explicit_ack_of_missing_batch_blocks_late_first_submission(self):
        delayed = self.prepare(copies=1)
        new = self.prepare(copies=1, acknowledged_batch_id=delayed["batch_id"])
        self.assertTrue(server._print_submit(new, self.root)["ok"])
        self.blocked(delayed, "batch_ack_stale")
        self.assertEqual(self.commands.call_count, 2)

    def test_retry_only_known_failed_set_and_keep_all_receipts(self):
        r = self.prepare(copies=3)

        def partial(cmd, **kwargs):
            i = self.commands.call_count
            if i == 3:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="lp: printer not accepting jobs")
            if i == 4:
                raise subprocess.TimeoutExpired(cmd, 30)
            if i == 5:
                return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")
            if i == 6:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="connection reset")
            return self.lp(cmd, **kwargs)

        self.commands.side_effect = partial
        first = server._print_submit(r, self.root)
        self.assertFalse(first["ok"])
        self.assertEqual(first["counts"], {"failed": 1, "unknown": 3, "sent": 2})
        self.assertTrue(first["can_retry"])
        retry = dict(r, retry_attempt=first["attempt"])
        last = server._print_submit(retry, self.root)
        self.assertEqual(self.commands.call_count, 7)
        self.assertEqual(self.calls[-1][0].name, self.paths[0].name)
        self.assertFalse(last["can_retry"])
        self.assertEqual(last["counts"], {"sent": 3, "unknown": 3})
        self.assertEqual([j["attempt"] for j in last["results"][0]["jobs"]], [1, 2, 1])
        self.assertEqual([j["attempt"] for j in last["results"][1]["jobs"]], [1, 1, 1])
        self.assertEqual(self.status(r), last)
        self.blocked(retry, "duplicate_submitted")
        self.blocked(dict(r, retry_attempt=2), "duplicate_submitted")
        self.assertEqual(self.commands.call_count, 7)

    def test_parallel_request_returns_status_without_dispatching_twice(self):
        r = self.prepare(copies=3, set_mode="per_file")
        receipt = []

        def duplicate(cmd, **kwargs):
            if not receipt:
                t = threading.Thread(target=lambda: receipt.append(self.blocked(r, "duplicate_running")))
                t.start()
                t.join(timeout=4)
                self.assertFalse(t.is_alive())
            return self.lp(cmd, **kwargs)

        self.commands.side_effect = duplicate
        result = server._print_submit(r, self.root)
        self.assertEqual(receipt[0]["receipt"]["status"], "running")
        self.assertTrue(result["ok"])
        self.assertEqual([n for _, _, n in self.calls], [3, 3])

    def test_two_independent_batches_one_queue_busy_does_not_consume_second(self):
        first = self.prepare(copies=1)
        second = self.prepare(copies=1)
        observed = []

        def busy(cmd, **kwargs):
            if not observed:
                thread = threading.Thread(target=lambda: observed.append(self.blocked(second, "queue_busy")))
                thread.start()
                thread.join(timeout=4)
                self.assertFalse(thread.is_alive())
            return self.lp(cmd, **kwargs)

        self.commands.side_effect = busy
        self.assertTrue(server._print_submit(first, self.root)["ok"])
        self.assertEqual(len(observed), 1)
        self.assertEqual(self.commands.call_count, 2)
        self.assertTrue(server._print_submit(second, self.root)["ok"])
        self.assertEqual(self.commands.call_count, 4)

    def test_large_set_query_exposes_progress_before_final_response(self):
        r = self.prepare(copies=99)
        progress = []

        def observe(cmd, **kwargs):
            if self.commands.call_count == 101:
                progress.append(self.status(r))
            return self.lp(cmd, **kwargs)

        self.commands.side_effect = observe
        final = server._print_submit(r, self.root)
        self.assertEqual(progress[0]["status"], "running")
        self.assertEqual(progress[0]["counts"], {"sent": 100, "queued": 97, "dispatching": 1})
        self.assertEqual(final["counts"], {"sent": 198})
        self.assertEqual(final["results"][-1]["jobs"][-1]["set_no"], 99)

    def test_interruption_preserves_unknown_and_never_started_slots(self):
        r = self.prepare()
        with mock.patch.object(server, "_print_one", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                server._print_submit(r, self.root)
        interrupted = self.status(r)
        self.assertFalse(interrupted["ok"])
        self.assertFalse(interrupted["can_retry"])
        self.assertEqual(interrupted["counts"], {"unknown": 1, "not_submitted": 3})
        self.blocked(r, "duplicate_submitted")
        self.blocked(dict(r, retry_attempt=1), "duplicate_submitted")
        self.assertFalse(self.commands.called)


if __name__ == "__main__":
    unittest.main()
