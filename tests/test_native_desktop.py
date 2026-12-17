import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gw_desktop
import gw_native
import gw_runtime
import gw_tray


class NativeDesktopTests(unittest.TestCase):
    def test_same_size_stale_or_reordered_selection_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory) / "正文.pdf", Path(directory) / "附件 2.pdf"
            first.write_bytes(b"original")
            second.write_bytes(b"attachment")
            snapshot = {"ok": True, "revision": 7, "items": [
                {"key": "doc:2", "abs_path": str(second)}, {"key": "doc:1", "abs_path": str(first)},
            ]}
            with mock.patch.object(gw_desktop, "_http_json", return_value=(200, snapshot)):
                resolve = lambda rev, keys: gw_desktop._resolve_session_paths_strict(8090, "tab", "work", rev, keys)
                self.assertEqual(resolve(7, ["doc:2", "doc:1"]), ([str(second), str(first)], None))
                self.assertEqual(resolve(7, ["doc:1", "doc:2"])[0], [])
                self.assertEqual(resolve(6, ["doc:2", "doc:1"])[0], [])
                self.assertEqual(resolve(7, [])[0], [])
                self.assertEqual(resolve(7, ["doc:9", "doc:1"])[0], [])
                second.unlink()
                self.assertEqual(resolve(7, ["doc:2", "doc:1"])[0], [])

    def test_file_manager_accepts_only_local_file_uris(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            actual = root / "材料 # 1.pdf"
            actual.write_bytes(b"synthetic only")
            self.assertEqual(gw_native.uri_file_paths([
                root.as_uri(), "https://example.invalid/doc.pdf", actual.as_uri(), actual.as_uri(),
            ]), [str(actual)])
            self.assertEqual(gw_native.exact_local_paths([str(actual), str(root)]), [])

    def test_real_native_motion_and_live_press_are_required(self):
        gesture = gw_native.DragGesture(threshold=8)
        self.assertIsNone(gesture.claim())
        gesture.press((20, 20))
        serial = gesture.claim()
        self.assertIsNotNone(serial)
        self.assertIsNone(gesture.claim())
        gesture.resolved(serial, ["synthetic.pdf"])
        gesture.motion((25, 20), "motion-a")
        self.assertIsNone(gesture.take())
        gesture.motion((31, 20), "motion-b")
        self.assertEqual(gesture.take(), (["synthetic.pdf"], "motion-b"))
        self.assertIsNone(gesture.take())
        gesture.press((0, 0))
        old = gesture.claim()
        gesture.cancel()
        gesture.press((0, 0))
        newer = gesture.claim()
        gesture.motion((10, 1), "new")
        gesture.resolved(old, ["old.pdf"])
        self.assertIsNone(gesture.take())
        gesture.resolved(newer, ["new.pdf"])
        self.assertEqual(gesture.take(), (["new.pdf"], "new"))

    def test_native_conflict_replays_same_mutation_only(self):
        operations = [{"op": "remove", "key": "doc:2"}]
        request = mock.Mock(side_effect=[
            (409, {"conflict": True, "revision": 8, "clear_revision": 1}),
            (200, {"ok": True, "revision": 9}),
        ])
        self.assertEqual(gw_native.mutate_session(8090, "tab", "work", operations, 7, request)[0], 200)
        first, second = [call.kwargs["payload"] for call in request.call_args_list]
        self.assertEqual([first["expected_revision"], second["expected_revision"]], [7, 8])
        self.assertEqual(first["mutation_id"], second["mutation_id"])
        self.assertEqual(first["operations"], second["operations"])
        self.assertEqual(second["operations"], operations)
        self.assertNotIn("items", second)

    def test_native_clear_is_a_barrier_to_late_drop(self):
        operations = [{"op": "add", "item": {"kind": "doc", "doc_id": 2}}]
        request = mock.Mock(return_value=(409, {"conflict": True, "revision": 8, "clear_revision": 8}))
        status, result = gw_native.mutate_session(8090, "tab", "work", operations, 7, request)
        self.assertEqual(status, 409)
        self.assertIn("清空", result["error"])
        self.assertEqual(request.call_count, 1)

    def test_failed_tray_clear_does_not_erase_visible_list_or_show_success(self):
        events = []
        model = gw_tray._TrayModel(8090, "tab", "work", lambda callback: callback(), lambda: None, events.append, lambda: None)
        model.revision, model.items = 2, [{"key": "doc:1"}]
        with mock.patch.object(model, "_run", side_effect=lambda worker, finish: finish(409, {"error": "未同步"})), \
             mock.patch.object(model, "poll"):
            model.clear()
        self.assertEqual(model.items, [{"key": "doc:1"}])
        self.assertEqual(events, ["正在同步暂存处…", "未同步"])

    def test_ready_receipt_must_match_the_live_child(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ready.json"
            proc = mock.Mock(pid=809)
            proc.poll.return_value = None
            path.write_text(json.dumps({"ready": True, "pid": 808}), encoding="utf-8")
            self.assertFalse(gw_runtime._wait_desktop_ready(proc, path, timeout=0))
            path.unlink()
            self.assertFalse(gw_runtime._wait_desktop_ready(proc, path, timeout=0))
            path.write_text(json.dumps({"ready": True, "pid": 809}), encoding="utf-8")
            self.assertTrue(gw_runtime._wait_desktop_ready(proc, path, timeout=0))
            proc.poll.side_effect = (None, 3)
            self.assertFalse(gw_runtime._wait_desktop_ready(proc, path, timeout=0))

    def test_trusted_origin_not_a_navigation_to_another_service(self):
        self.assertTrue(gw_native.is_trusted_origin("http://127.0.0.1:8090/", 8090))
        self.assertTrue(gw_native.is_trusted_origin("http://localhost:8090/", 8090))
        self.assertFalse(gw_native.is_trusted_origin("http://127.0.0.1:8091/", 8090))
        self.assertFalse(gw_native.is_trusted_origin("https://example.invalid/", 8090))

    @unittest.skipUnless(shutil.which("node"), "Node 用于模拟桌面网页桥协议")
    def test_both_bridge_transport_shapes_preserve_revision_and_order(self):
        runner = """
const vm=require('vm');
const packets=[];
const window={dispatchEvent(){}, addEventListener(){}};
const context={window,location:{origin:'http://127.0.0.1:8090'},document:{readyState:'complete',addEventListener(){}},
 Event:class{},capture:p=>packets.push(p)};
vm.runInNewContext(process.argv[1],context);
const bridge=window.GW_DESKTOP_BRIDGE;
bridge.bindStagingSession('tab','work',11);
bridge.startDragSession('tab','work',11,['doc:9','doc:2']);
console.log(JSON.stringify(packets));
"""
        for toolkit in ("kylin-webkit2", "kylin-qtwebengine"):
            result = subprocess.run(
                ["node", "-e", runner, gw_desktop._bridge_js(8090, "capture(payload)", toolkit)],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            ready, binding, drag = json.loads(result.stdout)
            self.assertEqual(ready["action"], "bridge_ready")
            self.assertEqual(binding["revision"], 11)
            self.assertEqual(drag, {"action": "drag_session", "session_token": "tab", "workspace_id": "work",
                                    "revision": 11, "keys": ["doc:9", "doc:2"]})

    def test_single_flight_and_actual_child_identity(self):
        import io
        import threading

        launcher = gw_runtime.TrayLauncher(timeout=1.0, settle=0)
        key = ("tab", "workspace")
        receipt_args = []
        process_obtained = threading.Event()
        exited = threading.Event()
        child = mock.Mock(pid=901, stderr=io.BytesIO())
        child.poll.side_effect = lambda: 0 if exited.is_set() else None
        child.wait.side_effect = lambda timeout=None: exited.wait(timeout) or 0

        def spawn(command, **_kwargs):
            receipt_args.append(command[-1])
            process_obtained.set()
            return child

        results = []
        with mock.patch.object(gw_runtime.subprocess, "Popen", side_effect=spawn) as popen:
            first = threading.Thread(target=lambda: results.append(launcher.launch(key, ["synthetic"])))
            second = threading.Thread(target=lambda: results.append(launcher.launch(key, ["synthetic"])))
            first.start()
            self.assertTrue(process_obtained.wait(1))
            second.start()
            identifier = receipt_args[0]
            self.assertEqual(launcher.acknowledge(key, identifier, 900, "gtk3"), 409)
            self.assertEqual(launcher.acknowledge(key, "another_attempt", child.pid, "gtk3"), 409)
            self.assertEqual(launcher.acknowledge(key, identifier, child.pid, "gtk3"), 200)
            first.join(2)
            second.join(2)
            self.assertFalse(first.is_alive() or second.is_alive())
            self.assertEqual([res[0] for res in results], [200, 200])
            self.assertTrue(launcher.launch(key, ["synthetic"])[1]["already_running"])
            self.assertEqual(popen.call_count, 1)
            exited.set()

    def test_ack_then_early_exit_is_not_ready_retry_has_new_launch_id(self):
        import io
        import threading

        launcher = gw_runtime.TrayLauncher(timeout=1.0, settle=0.18)
        key = ("tab", "workspace")
        acquired = [threading.Event(), threading.Event()]
        ends = [threading.Event(), threading.Event()]
        ids = []
        codes = [19, 0]

        def spawn(command, **_kwargs):
            index = len(ids)
            ids.append(command[-1])
            child = mock.Mock(pid=901 + index, stderr=io.BytesIO(b"synthetic startup diagnostic"))
            child.poll.side_effect = lambda: codes[index] if ends[index].is_set() else None
            child.wait.side_effect = lambda timeout=None: ends[index].wait(timeout) or 0
            acquired[index].set()
            return child

        results = []
        with mock.patch.object(gw_runtime.subprocess, "Popen", side_effect=spawn):
            first = threading.Thread(target=lambda: results.append(launcher.launch(key, ["synthetic"])))
            first.start()
            self.assertTrue(acquired[0].wait(1))
            self.assertEqual(launcher.acknowledge(key, ids[0], 901, "gtk3"), 200)
            ends[0].set()
            first.join(2)
            self.assertEqual(results[0][0], 500)
            self.assertFalse(results[0][1]["ready"])
            self.assertIn("synthetic startup diagnostic", results[0][1]["error"])

            second = threading.Thread(target=lambda: results.append(launcher.launch(key, ["synthetic"])))
            second.start()
            self.assertTrue(acquired[1].wait(1))
            self.assertNotEqual(ids[0], ids[1])
            self.assertEqual(launcher.acknowledge(key, ids[0], 901, "gtk3"), 409)
            self.assertEqual(launcher.acknowledge(key, ids[1], 902, "pyqt5"), 200)
            second.join(2)
            self.assertEqual(results[1], (200, {"ok": True, "ready": True, "toolkit": "pyqt5"}))
            ends[1].set()

    def test_real_auxiliary_process_failure_and_stderr_drain_are_reported(self):
        import sys

        launcher = gw_runtime.TrayLauncher(timeout=2)
        status, result = launcher.launch(("early", "synthetic"), [
            sys.executable, "-B", "-c",
            "import sys; sys.stderr.write('x'*32768+'DIAGNOSTIC-END'); sys.stderr.flush(); sys.exit(17)",
        ])
        self.assertEqual(status, 500, result)
        self.assertFalse(result["ready"])
        self.assertIn("17", result["error"])
        self.assertIn("DIAGNOSTIC-END", result["error"])
        self.assertLess(len(result["error"]), 700)

    def test_real_idle_auxiliary_process_is_stopped_on_no_receipt(self):
        import sys

        launcher = gw_runtime.TrayLauncher(timeout=0.12)
        original = subprocess.Popen
        started = []

        def spawn(*args, **kw):
            p = original(*args, **kw)
            started.append(p)
            return p

        with mock.patch.object(gw_runtime.subprocess, "Popen", side_effect=spawn):
            status, result = launcher.launch(("idle", "synthetic"), [sys.executable, "-B", "-c", "import time; time.sleep(20)"])
        self.assertEqual(status, 504, result)
        self.assertFalse(result["ready"])
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].poll())

    def test_native_window_relinquishes_binding_when_lease_is_gone(self):
        lost = mock.Mock()
        stop = mock.Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = False
        request = mock.Mock(side_effect=[(200, {"ok": True}), (409, {"ok": False})])
        with mock.patch("builtins.print"):
            gw_tray._run_launch_lease(8090, "synthetic", "workspace", "launch", "gtk3", stop, lost, request)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.kwargs["payload"]["launch_id"], "launch")
        lost.assert_called_once_with()

    def test_unobservable_gtk_left_button_never_allows_drag(self):
        win = mock.Mock()
        event = mock.Mock()
        win.get_device_position.side_effect = RuntimeError("no pointer position")
        self.assertIsNone(gw_desktop._observe_gtk_left_button(win, event, 1))
        self.assertIsNone(gw_desktop._observe_gtk_left_button(None, event, 1))
        win.get_device_position.side_effect = None
        win.get_device_position.return_value = (None, 0, 0, 0)
        self.assertFalse(gw_desktop._observe_gtk_left_button(win, event, 1))
        win.get_device_position.return_value = (None, 0, 0, 1)
        self.assertTrue(gw_desktop._observe_gtk_left_button(win, event, 1))

    def test_desktop_launch_log_retains_one_prior_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "desktop_shell.log"
            old = root / "desktop_shell.log.1"
            old.write_bytes(b"already old")
            first.write_bytes(b"a" * 100)
            with gw_runtime._open_desktop_log(root, max_bytes=50) as handle:
                handle.write(b"new")
            self.assertEqual(first.read_bytes(), b"new")
            self.assertEqual(old.read_bytes(), b"a" * 100)

    def test_local_http_launch_and_ready_connect_to_the_same_native_process(self):
        import io
        import threading
        import server
        from test_v43_audit_and_staging import TestV43AuditAndStaging

        fixture = TestV43AuditAndStaging()
        fixture.setUp()
        observed = threading.Event()
        exited = threading.Event()
        child = mock.Mock(pid=976, stderr=io.BytesIO())
        child.poll.side_effect = lambda: 0 if exited.is_set() else None
        child.wait.side_effect = lambda timeout=None: exited.wait(timeout) or 0
        launch_ids, results = [], []

        def spawn(command, **_kw):
            launch_ids.append(command[command.index("--launch-id") + 1])
            observed.set()
            return child

        try:
            _, bootstrap = fixture._req("GET", "/api/bootstrap?compact=1")
            key = {"session_token": "st_native_route_fixture", "workspace_id": bootstrap["workspace_id"]}
            launcher = gw_runtime.TrayLauncher(timeout=1.5, settle=0)
            with mock.patch.object(server, "_TRAY_LAUNCHER", launcher), \
                 mock.patch.object(server, "_staging_capabilities", return_value={"native_tray": True}), \
                 mock.patch.object(gw_runtime.subprocess, "Popen", side_effect=spawn):
                run = lambda: results.append(fixture._req("POST", "/api/local/tray/launch", key))
                first = threading.Thread(target=run)
                second = threading.Thread(target=run)
                first.start()
                self.assertTrue(observed.wait(1))
                second.start()
                payload = dict(key, launch_id=launch_ids[0], pid=child.pid, toolkit="gtk3")
                self.assertEqual(fixture._req("POST", "/api/local/tray/ready", payload), (200, {"ok": True}))
                first.join(2)
                second.join(2)
                self.assertEqual([status for status, result in results], [200, 200])
                self.assertTrue(all(result["ready"] for _, result in results))
                again, result = fixture._req("POST", "/api/local/tray/launch", key)
                self.assertEqual(again, 200)
                self.assertTrue(result["already_running"])
                self.assertEqual(len(launch_ids), 1)
        finally:
            exited.set()
            fixture.tearDown()


if __name__ == "__main__":
    unittest.main()

