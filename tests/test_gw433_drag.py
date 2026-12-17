"""GTK drag timeout and feedback checks in a frozen clock, no real GUI."""
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import gw_desktop
import test_gw431_drag as base


class GtkTimeoutGestureTests(unittest.TestCase):
    def setUp(self):
        self.clock = [0.0]
        self.reports = []
        self.ev = base.NativeEvent(object())
        self.g = gw_desktop._GtkDragGesture(clock=lambda: self.clock[0], on_timeout=self.reports.append)

    def _press(self):
        self.g.press((0, 0), self.ev)
        serial = self.g.claim()
        self.assertIsNotNone(serial)
        return serial

    def _move(self, t, x):
        self.clock[0] = t
        self.g.motion((x, 0), self.ev)

    def test_slow_same_device_motion_keeps_the_gesture_alive(self):
        serial = self._press()
        self.g.resolved(serial, ["first", "second"])
        self.assertIsNone(self.g.take())
        for t, x in ((0.8, 1), (1.6, 2), (2.4, 4), (3.2, 6), (4.0, 8)):
            self._move(t, x)
        self.assertEqual(self.g.take(), (["first", "second"], (self.ev, 6.5)))
        self.assertEqual(self.reports, [])

    def test_total_ten_second_cap_blocks_late_path_result_once(self):
        serial = self._press()
        for idx in range(1, 11):
            self._move(idx * 0.95, idx)
        self.clock[0] = 10.0
        self.g.resolved(serial, ["late"])
        self._move(10.1, 20)
        self.g.resolved(serial, ["duplicate"])
        self.assertIsNone(self.g.take())
        self.assertEqual(self.reports, [self.ev])

    def test_exact_idle_boundary_reports_once_without_resuming_a_stale_press(self):
        serial = self._press()
        self._move(1.5, 15)
        self._move(4.0, 16)
        self.g.resolved(serial, ["late"])
        self.g.take()
        self.assertEqual(self.reports, [self.ev])
        self.assertIsNone(self.g.take())

    def test_old_reply_cannot_create_a_timeout_notice_for_new_gesture(self):
        old = self._press()
        self.g.cancel()
        self.clock[0] = 1.0
        current = self._press()
        self.clock[0] = 3.6
        self.g.resolved(old, ["obsolete"])
        self.assertEqual(self.reports, [])
        self.g.resolved(current, ["late current"])
        self.assertEqual(self.reports, [self.ev])

    def test_unclaimed_normal_press_never_reports_a_drag_timeout(self):
        self.g.press((0, 0), self.ev)
        self._move(3.0, 20)
        self.assertIsNone(self.g.take())
        self.assertEqual(self.reports, [])


class GtkTimeoutAdapterTests(unittest.TestCase):
    def _shell_and_clock(self):
        clock = [0.0]
        target = base.GtkAdapterTests()
        shell = target._shell()
        shell.transfer.gesture.clock = lambda: clock[0]
        return target, shell, clock

    def test_holding_button_when_worker_is_late_reports_once(self):
        target, shell, clock = self._shell_and_clock()
        device = object()
        serial = target._engage(shell, device)
        source = str(Path.cwd() / "synthetic-id.pdf")
        clock[0] = 2.6
        shell.transfer._resolved_drag(serial, [source], None)
        shell.view.callbacks["motion-notify-event"](shell.view, base.NativeEvent(device, 30, 0))
        shell.transfer._resolved_drag(serial, [source], None)
        self.assertEqual(shell.view.events, [])
        shell._notify.assert_called_once()
        self.assertIn("超时", shell._notify.call_args.args[1])

    def test_release_focus_loss_and_unknown_live_state_are_silent(self):
        for cause in ("release", "focus-out", "live-released", "unverifiable"):
            with self.subTest(cause=cause):
                target, shell, clock = self._shell_and_clock()
                device = object()
                serial = target._engage(shell, device)
                if cause == "release":
                    shell.view.callbacks["button-release-event"](shell.view, base.NativeEvent(device))
                elif cause == "focus-out":
                    shell.active = False
                    shell.view.callbacks["focus-out-event"](shell.view, None)
                elif cause == "live-released":
                    shell.view.hardware.get_device_position.return_value = (None, 0, 0, 0)
                else:
                    shell.view.hardware.get_device_position.side_effect = RuntimeError("unobservable")
                clock[0] = 3.0
                shell.transfer._resolved_drag(serial, [str(Path.cwd() / "synthetic.pdf")], None)
                self.assertEqual(shell.view.events, [])
                shell._notify.assert_not_called()

    def test_expiry_during_final_probe_only_reports_when_still_active_and_held(self):
        pointer = object()
        event = base.NativeEvent(pointer)
        window = mock.Mock()
        report = mock.Mock()
        clock = [2.49]
        active = [True]

        def probe(_device):
            clock[0] = 2.5
            return (None, 0, 0, base.LEFT)

        window.get_device_position.side_effect = probe
        guard = gw_desktop._gtk_drag_still_held
        self.assertFalse(guard(window, event, base.LEFT, lambda: active[0], 2.5, lambda: clock[0], report))
        report.assert_called_once_with()
        report.reset_mock()

        def release(_device):
            clock[0] = 2.5
            return (None, 0, 0, 0)

        window.get_device_position.side_effect = release
        self.assertFalse(guard(window, event, base.LEFT, lambda: active[0], 2.5, lambda: clock[0], report))
        report.assert_not_called()
        active[0] = False
        self.assertFalse(guard(window, event, base.LEFT, lambda: active[0], 2.5, lambda: clock[0], report))
        report.assert_not_called()

    def test_wayland_recovery_message_based_on_actual_backend_not_environment(self):
        unknown = NS(get_display=lambda: None)
        wayland = NS(get_display=lambda: type("GdkWaylandDisplay", (), {})())
        old_x11 = NS(get_display=lambda: type("GdkX11Display", (), {})())
        with mock.patch.dict(gw_desktop.os.environ, {"WAYLAND_DISPLAY": "wayland-0"}):
            message = gw_desktop._gtk_drag_recovery_message
            for view in (unknown, old_x11):
                self.assertNotIn("Wayland", message(view, "拖出已取消"))
            result = message(wayland, "拖出已取消")
            self.assertIn("Wayland", result)
            self.assertIn("ZIP", result)
            self.assertIn("悬浮窗", result)


if __name__ == "__main__":
    unittest.main()

