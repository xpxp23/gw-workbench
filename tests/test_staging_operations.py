"""Staging protocol and bounded ZIP downloads, on an isolated synthetic workspace."""
import concurrent.futures
import hashlib
import http.client
import io
import json
import os
import time
import unittest
import zipfile
from unittest import mock

import server
import test_v43_audit_and_staging as fixtures


class StagingOperationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.TestV43AuditAndStaging()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.req = self.fixture._req
        self.ws = server._workspace_id(self.fixture.ws_root)
        self.token = "ops_" + os.urandom(8).hex()
        self.path = "/api/local/staging/sync"

    def op(self, revision, ops, mutation_id=None, **kwargs):
        body = {"session_token": self.token, "workspace_id": self.ws,
                "expected_revision": revision, "operations": ops, **kwargs}
        if mutation_id is not None:
            body["mutation_id"] = mutation_id
        return self.req("POST", self.path, body)

    @staticmethod
    def add(doc_id):
        return {"op": "add", "item": {"kind": "doc", "doc_id": doc_id}}

    def doc(self, name, data=b"synthetic"):
        return self.fixture._insert_doc("Synthetic/" + name, data, category="Synthetic")

    def action(self, snap, **kwargs):
        return {"session_token": self.token, "workspace_id": self.ws, "revision": snap["revision"],
                "keys": snap["keys"], "doc_ids": snap["doc_ids"], **kwargs}

    def test_concurrent_add_rebases_and_preserves_both(self):
        a, _ = self.doc("one.txt")
        b, _ = self.doc("two.txt")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            p1 = pool.submit(self.op, 0, [self.add(a)], "web_a")
            p2 = pool.submit(self.op, 0, [self.add(b)], "native_b")
            pair = [p1.result(), p2.result()]
        self.assertEqual(sorted(s for s, _ in pair), [200, 409])
        current = next(v for s, v in pair if s == 409)
        first = current["doc_ids"][0]
        other = a if first == b else b
        st, final = self.op(current["revision"], [self.add(other)])
        self.assertEqual(st, 200)
        self.assertEqual(final["doc_ids"], [first, other])

    def test_operation_replay_clear_and_closed_do_not_resurrect(self):
        a, _ = self.doc("first.txt")
        b, _ = self.doc("second.txt")
        c, _ = self.doc("third.txt")
        _, first = self.op(0, [self.add(a), self.add(b), self.add(c)], "begin")
        operation = {"op": "move", "key": "doc:" + str(a), "delta": 1}
        _, moved = self.op(first["revision"], [operation], "same_action")
        st, replay = self.op(first["revision"], [operation], "same_action")
        self.assertEqual(st, 200)
        self.assertEqual(replay["revision"], moved["revision"])
        self.assertEqual(replay["doc_ids"], [b, a, c])
        _, cleared = self.op(moved["revision"], [{"op": "clear"}], "clear")
        self.assertEqual(cleared["clear_revision"], cleared["revision"])
        st, stale = self.op(moved["revision"], [self.add(a)], "delayed")
        self.assertEqual(st, 409)
        self.assertEqual(stale["keys"], [])
        self.assertEqual(stale["clear_revision"], cleared["revision"])
        _, close = self.req("POST", self.path, {"session_token": self.token, "workspace_id": self.ws, "closed": True})
        self.assertTrue(close["closed"])
        st, late = self.op(close["revision"], [self.add(a)], "late")
        self.assertEqual(st, 410)
        self.assertEqual(late["items"], [])

    def test_active_session_read_renews_expiry_but_closed_does_not(self):
        a, _ = self.doc("reader.txt")
        _, snap = self.op(0, [self.add(a)])
        old = time.time() - 43000
        key = (self.token, self.ws)
        with server._STAGING_LOCK:
            server._STAGING_SESSIONS[key]["ts"] = old
        st, live = self.req("GET", "/api/local/staging?session=" + self.token + "&workspace_id=" + self.ws)
        self.assertEqual(st, 200)
        self.assertEqual(live["revision"], snap["revision"])
        self.assertEqual(live["doc_ids"], [a])
        with server._STAGING_LOCK:
            self.assertGreater(server._STAGING_SESSIONS[key]["ts"], old + 42000)
        self.req("POST", self.path, {"session_token": self.token, "workspace_id": self.ws, "closed": True})
        with server._STAGING_LOCK:
            server._STAGING_SESSIONS[key]["ts"] = old
        st, dead = self.req("GET", "/api/local/staging?session=" + self.token + "&workspace_id=" + self.ws)
        self.assertEqual(st, 200)
        self.assertTrue(dead["closed"])
        with server._STAGING_LOCK:
            self.assertEqual(server._STAGING_SESSIONS[key]["ts"], old)

    def test_same_file_added_from_manager_and_library_is_not_duplicated(self):
        doc, physical = self.doc("duplicate.txt")
        external = {"op": "add", "item": {"kind": "external", "abs_path": str(physical)}}
        _, first = self.op(0, [external])
        self.assertEqual(len(first["keys"]), 1)
        _, next_snap = self.op(first["revision"], [self.add(doc)])
        self.assertEqual(next_snap["keys"], ["doc:" + str(doc)])
        _, third = self.op(next_snap["revision"], [external])
        self.assertEqual(third["keys"], next_snap["keys"])
        self.assertTrue(physical.exists())

    def test_invalid_rows_and_wrong_workspace_refused(self):
        a, _ = self.doc("valid.txt")
        st, error = self.op(0, [self.add(a), self.add(True)])
        self.assertEqual(st, 422)
        self.assertEqual(error["keys"], [])
        st, error = self.op(0, [self.add(a)], workspace_id="0" * 16)
        self.assertEqual(st, 409)
        self.assertTrue(error["workspace_mismatch"])
        st, error = self.op("not-a-revision", [self.add(a)])
        self.assertEqual(st, 400)
        st, result = self.op(0, [self.add(a)])
        self.assertEqual(st, 200)
        self.assertEqual(result["doc_ids"], [a])

    def test_mixed_zip_exclusion_is_explicit_and_identities_must_match(self):
        a, original = self.doc("library.txt", b"archive contents")
        external = self.fixture.tmp / "outside.txt"
        external.write_bytes(b"never included")
        entry = {"op": "add", "item": {"kind": "external", "abs_path": str(external)}}
        st, mixed = self.op(0, [self.add(a), entry])
        self.assertEqual(st, 200)
        self.assertEqual(len(mixed["keys"]), 2)
        st, denied = self.req("POST", "/api/staging/zip/prepare", self.action(mixed))
        self.assertEqual(st, 409)
        self.assertEqual(denied["exclude_external_count"], 1)
        wrong = self.action(mixed, exclude_external=True)
        wrong["keys"] = list(reversed(wrong["keys"]))
        st, denied = self.req("POST", "/api/staging/zip/prepare", wrong)
        self.assertEqual(st, 409)
        st, allowed = self.req("POST", "/api/staging/zip/prepare", self.action(mixed, exclude_external=True))
        self.assertEqual(st, 200)
        st, payload = self.req("GET", allowed["download_url"])
        self.assertEqual(st, 200)
        with zipfile.ZipFile(io.BytesIO(payload)) as result:
            self.assertEqual(result.namelist(), ["library.txt"])
            self.assertEqual(result.read("library.txt"), b"archive contents")
        self.assertEqual(self.req("GET", allowed["download_url"])[0], 409)
        self.assertTrue(external.exists() and original.exists())

    def test_detect_missing_and_allow_removing_invalidated_entry(self):
        doc, original = self.doc("removed.txt")
        _, snap = self.op(0, [self.add(doc)])
        original.unlink()
        st, fresh = self.req("GET", "/api/local/staging?session=" + self.token + "&workspace_id=" + self.ws)
        self.assertEqual(st, 200)
        self.assertEqual(fresh["revision"], snap["revision"])
        self.assertEqual(fresh["keys"], ["doc:" + str(doc)])
        self.assertEqual(fresh["missing"][0]["key"], "doc:" + str(doc))
        self.assertEqual(fresh["missing"][0]["filename"], "removed.txt")
        self.assertEqual(self.req("POST", "/api/staging/zip/prepare", self.action(fresh))[0], 400)
        st, clean = self.op(fresh["revision"], [{"op": "remove", "key": fresh["missing"][0]["key"]}])
        self.assertEqual(st, 200)
        self.assertEqual(clean["keys"], [])

    def test_large_zip_uses_bounded_spool_and_stream_and_no_native_windows_controls(self):
        a, original = self.doc("large.bin", os.urandom(17 * 1024 * 1024))
        st, offer = self.req("POST", "/api/staging/zip/prepare", {"doc_ids": [a], "workspace_id": self.ws})
        self.assertEqual(st, 200)
        conn = http.client.HTTPConnection("127.0.0.1", self.fixture.port, timeout=25)
        self.addCleanup(conn.close)
        conn.request("GET", offer["download_url"])
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertGreater(int(response.getheader("Content-Length")), 16 * 1024 * 1024)
        copy = self.fixture.tmp / "received.zip"
        with copy.open("wb") as out:
            for chunk in iter(lambda: response.read(65536), b""):
                out.write(chunk)
        expected = hashlib.sha256()
        actual = hashlib.sha256()
        with original.open("rb") as inp, zipfile.ZipFile(copy) as archive, archive.open("large.bin") as zp:
            for chunk in iter(lambda: inp.read(65536), b""):
                expected.update(chunk)
            for chunk in iter(lambda: zp.read(65536), b""):
                actual.update(chunk)
        self.assertEqual(expected.hexdigest(), actual.hexdigest())
        with mock.patch.object(server.sys, "platform", "win32"):
            st, caps = self.req("GET", "/api/staging/capabilities")
            self.assertEqual(st, 200)
            self.assertTrue(caps["zip"])
            self.assertFalse(caps["native_tray"] or caps["clipboard_files"] or caps["print_available"])

    def test_web_external_registration_is_refused(self):
        outside = self.fixture.tmp / "would_not_upload.txt"
        outside.write_bytes(b"synthetic")
        body = json.dumps({"session_token": self.token, "workspace_id": self.ws, "expected_revision": 0,
                           "operations": [{"op": "add", "item": {"kind": "external", "abs_path": str(outside)}}]})
        conn = http.client.HTTPConnection("127.0.0.1", self.fixture.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", self.path, body, {"Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{self.fixture.port}", "Sec-Fetch-Site": "same-origin"})
        result = conn.getresponse()
        self.assertEqual(result.status, 422)
        self.assertEqual(json.loads(result.read())["keys"], [])
