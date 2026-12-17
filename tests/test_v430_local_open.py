import os
import unittest
from unittest import mock

import server
import test_v43_audit_and_staging as staging_fixture


class LocalOpenByIdTests(unittest.TestCase):
    def setUp(self):
        self.fixture = staging_fixture.TestV43AuditAndStaging()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.request = self.fixture._req

    def test_current_file_not_the_supplied_path_is_selected(self):
        doc_id, path = self.fixture._insert_doc("01_综合/原件.pdf", b"fixture")
        other = path.with_name("another.pdf")
        other.write_bytes(b"fixture")
        with mock.patch.object(server.os, "startfile", create=True) as organizer:
            if os.name != "nt":
                with mock.patch.object(server.shutil, "which", return_value="/test/reader"), mock.patch.object(server.subprocess, "Popen") as opened:
                    status, data = self.request("POST", "/api/local/open", {"doc_id": doc_id, "rel_path": str(other.relative_to(self.fixture.ws_root))})
                self.assertEqual(opened.call_args.args[0][-1], str(path))
            else:
                status, data = self.request("POST", "/api/local/open", {"doc_id": doc_id, "rel_path": str(other.relative_to(self.fixture.ws_root))})
                organizer.assert_called_once_with(str(path))
        self.assertEqual(status, 200)
        self.assertTrue(data["launched"])

    def test_legacy_office_file_keeps_original_path_and_recovery_area_is_reserved(self):
        _, original = self.fixture._insert_doc("01_综合/旧公文.wps", b"historical-format fixture")
        blocked_id, _ = self.fixture._insert_doc(".gw-delete-recovery/隔离件.pdf", b"%PDF-1.4 fixture")
        with mock.patch.object(server.os, "startfile", create=True) as opener, \
             mock.patch.object(server.shutil, "which", return_value="/test/reader"), \
             mock.patch.object(server.subprocess, "Popen") as proc:
            status, data = self.request("POST", "/api/local/open", {
                "type": "file", "rel_path": original.relative_to(self.fixture.ws_root).as_posix(),
            })
            self.assertEqual(status, 200, data)
            self.assertTrue(data["launched"])
            if os.name == "nt":
                opener.assert_called_once_with(str(original))
                proc.assert_not_called()
            else:
                self.assertEqual(proc.call_args.args[0][-1], str(original))
                opener.assert_not_called()
            opener.reset_mock()
            proc.reset_mock()
            status, _ = self.request("POST", "/api/local/open", {"type": "file", "doc_id": blocked_id})
            self.assertEqual(status, 404)
            opener.assert_not_called()
            proc.assert_not_called()

    def test_empty_directory_and_stale_ids_do_not_launch_viewer(self):
        sub = self.fixture.ws_root / "01_综合"
        sub.mkdir(exist_ok=True)
        with mock.patch.object(server.os, "startfile", create=True) as opener, mock.patch.object(server.subprocess, "Popen") as proc:
            for payload, expected in [
                ({"type": "file"}, 400),
                ({"type": "file", "rel_path": sub.name}, 404),
                ({"type": "file", "doc_id": 999}, 404),
                ({"type": "file", "doc_id": True}, 400),
            ]:
                with self.subTest(payload=payload):
                    status, _ = self.request("POST", "/api/local/open", payload)
                    self.assertEqual(status, expected)
            opener.assert_not_called()
            proc.assert_not_called()
