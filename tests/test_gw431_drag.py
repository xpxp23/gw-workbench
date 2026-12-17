"""Synthetic GTK drag checks: no display server or native application is opened."""
import ast
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import gw_desktop

LEFT = 0x100


class NativeEvent:
    def __init__(self, device, x=0, y=0, state=LEFT, pointer=None, seat=None):
        self.device = device
        self.pointer = pointer if pointer is not None else device
        self.seat = seat
        self.x, self.y, self.state, self.button = x, y, state, 1

    def get_source_device(self):
        return self.device

    def get_device(self):
        return self.pointer

    def get_seat(self):
        return self.seat

    def copy(self):
        return self


class GtkGestureTests(unittest.TestCase):
    def setUp(self):
        self.now = [10.0]
        self.device = object()
        self.press = NativeEvent(self.device)
        self.motion = NativeEvent(self.device, 20, 0)
        self.gesture = gw_desktop._GtkDragGesture(clock=lambda: self.now[0])

    def _start(self):
        self.gesture.press((0, 0), self.press)
        serial = self.gesture.claim()
        self.assertIsNotNone(serial)
        self.gesture.motion((20, 0), self.motion)
        return serial

    def test_activity_beyond_threshold_produces_exactly_one_proof(self):
        serial = self._start()
        self.gesture.resolved(serial, ["first", "second"])
        self.assertEqual(self.gesture.take(), (["first", "second"], (self.motion, 12.5)))
        self.assertIsNone(self.gesture.take())

    def test_late_resolution_is_never_reused_after_release_or_new_press(self):
        old = self._start()
        self.gesture.cancel()
        self.gesture.resolved(old, ["old"])
        self.assertIsNone(self.gesture.take())
        new = self._start()
        self.gesture.resolved(old, ["old"])
        self.assertIsNone(self.gesture.take())
        self.gesture.resolved(new, ["new"])
        self.assertEqual(self.gesture.take()[0], ["new"])

    def test_old_motion_plus_new_result_expires(self):
        serial = self._start()
        self.now[0] = 12.51
        self.gesture.resolved(serial, ["expired"])
        self.assertIsNone(self.gesture.take())

    def test_different_physical_device_cannot_continue_press(self):
        self.gesture.press((0, 0), self.press)
        serial = self.gesture.claim()
        self.gesture.motion((20, 0), NativeEvent(object(), 20, 0, pointer=self.device))
        self.gesture.resolved(serial, ["different interaction"])
        self.assertIsNone(self.gesture.take())

    def test_focus_and_live_mask_required_even_if_last_event_said_held(self):
        win = mock.Mock()
        win.get_device_position.return_value = (None, 0, 0, LEFT)
        check = gw_desktop._gtk_drag_still_held
        clock = lambda: 10.0
        self.assertTrue(check(win, self.motion, LEFT, lambda: True, 12, clock))
        self.assertFalse(check(win, self.motion, LEFT, lambda: False, 12, clock))
        win.get_device_position.return_value = (None, 0, 0, 0)
        self.assertFalse(check(win, self.motion, LEFT, lambda: True, 12, clock))
        self.assertIsNone(check(None, self.motion, LEFT, lambda: True, 12, clock))

    def test_no_unrelated_default_seat_fallback(self):
        window = mock.Mock()
        window.get_device_position.side_effect = TypeError("position unavailable")
        window.get_device_position_double.side_effect = RuntimeError("position unavailable")
        self.assertIsNone(gw_desktop._observe_gtk_left_button(window, self.motion, LEFT))
        window.get_display.assert_not_called()

    def test_alternate_same_seat_query_keeps_drag_usable(self):
        pointer = object()
        event = NativeEvent(self.device, 21, 0, seat=NS(get_pointer=lambda: pointer))
        window = mock.Mock()
        window.get_device_position.side_effect = TypeError("legacy binding")
        window.get_device_position_double.return_value = (None, 0.0, 0.0, LEFT)
        self.assertTrue(gw_desktop._observe_gtk_left_button(window, event, LEFT))
        window.get_device_position_double.assert_called_once_with(pointer)
        window.get_device_position_double.reset_mock()
        window.get_device_position.side_effect = None
        window.get_device_position.return_value = (None, 0, 0, 0)
        self.assertFalse(gw_desktop._observe_gtk_left_button(window, event, LEFT))
        window.get_device_position_double.assert_not_called()

    def test_master_pointer_get_state_is_a_live_fallback(self):
        pointer = NS(get_state=lambda _window: ([10, 10], LEFT))
        event = NativeEvent(self.device, pointer=pointer, seat=NS(get_pointer=lambda: pointer))
        window = NS(get_device_position=lambda _dev: None, get_device_position_double=lambda _dev: None)
        self.assertTrue(gw_desktop._observe_gtk_left_button(window, event, LEFT))

    def test_focus_loss_or_timeout_during_live_check_blocks_drag(self):
        window = mock.Mock()
        active, tick = [True], [10.0]

        def lose_focus(_device):
            active[0] = False
            return (None, 0, 0, LEFT)

        window.get_device_position.side_effect = lose_focus
        guard = gw_desktop._gtk_drag_still_held
        self.assertFalse(guard(window, self.motion, LEFT, lambda: active[0], 12, lambda: tick[0]))

        def age_out(_device):
            tick[0] = 12.0
            return (None, 0, 0, LEFT)

        window.get_device_position.side_effect = age_out
        self.assertFalse(guard(window, self.motion, LEFT, lambda: True, 12, lambda: tick[0]))


class GtkAdapterTests(unittest.TestCase):
    def _shell(self):
        """Load the actual signal wiring against Gtk-shaped, non-graphical objects."""
        windows = []
        mask = NS(BUTTON_PRESS_MASK=1, BUTTON_RELEASE_MASK=2, POINTER_MOTION_MASK=4, FOCUS_CHANGE_MASK=8, BUTTON1_MASK=LEFT)

        class Widget:
            def __init__(self, *args, **kwargs):
                self.callbacks = {}

            def connect(self, event, callback):
                self.callbacks[event] = callback

            def __getattr__(self, _name):
                return lambda *args, **kwargs: None

        class Window(Widget):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.active = True
                windows.append(self)

            def is_active(self):
                return self.active

            def get_mapped(self):
                return True

        class View(Widget):
            def __init__(self):
                super().__init__()
                self.events = []
                self.hardware = mock.Mock()
                self.hardware.get_device_position.return_value = (None, 0, 0, LEFT)

            def get_settings(self):
                return Widget()

            def get_uri(self):
                return "http://127.0.0.1:8090/"

            def get_window(self):
                return self.hardware

            def drag_begin_with_coordinates(self, *args):
                self.events.append(args)
                return object()

        gtk = NS(Window=Window, Box=Widget, EventBox=Widget, Label=Widget, Orientation=NS(VERTICAL=0),
                 DestDefaults=NS(ALL=0), TargetEntry=NS(new=lambda *a: a), TargetList=NS(new=lambda a: a),
                 main_quit=lambda: None, main=lambda: None)
        gdk = NS(EventMask=mask, ModifierType=mask, DragAction=NS(COPY="copy"))
        webkit = NS(UserContentManager=Widget, UserScript=lambda *a: a,
                    UserContentInjectedFrames=NS(TOP_FRAME=0), UserScriptInjectionTime=NS(START=0),
                    WebView=NS(new_with_user_content_manager=lambda _manager: View()), LoadEvent=NS(STARTED="started"))
        repo = NS(Gtk=gtk, Gdk=gdk, GLib=NS(idle_add=lambda f: f()), WebKit2=webkit)
        with mock.patch.dict(sys.modules, {"gi": NS(require_version=lambda *a: None, repository=repo), "gi.repository": repo}):
            self.assertEqual(gw_desktop._run_webkit2_gtk(8090, "mock desktop"), 0)
        shell = windows[0]
        shell._notify = mock.Mock()
        return shell

    def _engage(self, shell, device):
        shell.view.callbacks["button-press-event"](shell.view, NativeEvent(device))
        serial = shell.transfer.gesture.claim()
        shell.view.callbacks["motion-notify-event"](shell.view, NativeEvent(device, 24, 0))
        self.assertIsNotNone(serial)
        return serial

    def test_signal_wiring_cancels_pending_worker_result(self):
        cases = [("view", "button-release-event"), ("view", "focus-out-event"), ("view", "grab-broken-event"),
                 ("view", "unmap"), ("view", "load-changed"), ("window", "focus-out-event"),
                 ("window", "notify::is-active")]
        device = object()
        source = str(Path.cwd() / "synthetic-id.pdf")
        for surface, signal in cases:
            with self.subTest(signal=signal):
                shell = self._shell()
                serial = self._engage(shell, device)
                if signal == "notify::is-active":
                    shell.active = False
                callbacks = shell.view.callbacks if surface == "view" else shell.callbacks
                payload = "started" if signal == "load-changed" else NativeEvent(device)
                callbacks[signal](shell, payload)
                shell.transfer._resolved_drag(serial, [source], None)
                self.assertEqual(shell.view.events, [])

    def test_actual_adapter_blocks_unconfirmed_press_and_keeps_valid_copy_uri(self):
        shell = self._shell()
        device = object()
        source = str(Path.cwd() / "synthetic-id.pdf")
        serial = self._engage(shell, device)
        shell.view.hardware.get_device_position.return_value = (None, 0, 0, 0)
        shell.transfer._resolved_drag(serial, [source], None)
        self.assertEqual(shell.view.events, [])

        serial = self._engage(shell, device)
        shell.view.hardware.get_device_position.return_value = (None, 0, 0, LEFT)
        shell.transfer._resolved_drag(serial, [source], None)
        self.assertEqual(len(shell.view.events), 1)
        self.assertEqual(shell.view.events[0][1], "copy")
        shell.view.callbacks["focus-out-event"](shell.view, None)
        self.assertEqual(shell._drag_uris, [Path(source).as_uri()])

    def test_gtk_and_qt_shell_and_tray_actions_are_copy_only(self):
        root = Path(gw_desktop.__file__).parent
        counts = {}
        for name in ("gw_desktop.py", "gw_tray.py"):
            tree = ast.parse((root / name).read_text(encoding="utf-8"), filename=name, feature_version=8)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                method = node.func.attr
                if method not in ("drag_source_set", "drag_dest_set", "exec_", "setDropAction") or not node.args:
                    continue
                # app.exec_() has no arguments; only QDrag.exec_(action) reaches here.
                action = node.args[-1]
                self.assertIsInstance(action, ast.Attribute)
                self.assertIn(action.attr, ("COPY", "CopyAction"), (name, method))
                counts[name, method] = 1 + counts.get((name, method), 0)
        self.assertEqual(counts["gw_desktop.py", "exec_"], 1)
        self.assertEqual(counts["gw_tray.py", "exec_"], 1)
        self.assertGreaterEqual(counts["gw_tray.py", "drag_source_set"], 1)
        self.assertEqual(counts["gw_desktop.py", "drag_dest_set"], 1)


if __name__ == "__main__":
    unittest.main()

