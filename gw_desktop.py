#!/usr/bin/env python3
"""Optional GTK3/WebKit2 or Qt5 workbench shell with true local drag/drop."""
import argparse
import json
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

from gw_native import DragGesture, exact_local_paths, http_json as _http_json
from gw_native import is_trusted_origin as _is_trusted_origin
from gw_native import local_file_paths, mutate_session, read_session, uri_file_paths


def _resolve_doc_paths_strict(port, doc_ids):
    if not isinstance(doc_ids, list) or not doc_ids or any(type(x) is not int or x <= 0 for x in doc_ids):
        return [], "没有可拖出的文件"
    status, data = _http_json(port, "/api/local/resolve-paths", method="POST", payload={"doc_ids": doc_ids})
    if status != 200 or not data.get("ok") or data.get("missing"):
        return [], str(data.get("error") or "有文件已移动或不存在，已取消拖出")
    paths = exact_local_paths(data.get("paths") or [])
    if len(paths) != len(dict.fromkeys(doc_ids)):
        return [], "有文件已移动或不可访问，已取消拖出"
    return paths, None


def _resolve_session_paths_strict(port, session_token, workspace_id, expected_revision, expected_keys):
    if not session_token or not workspace_id or type(expected_revision) is not int or expected_revision < 0:
        return [], "暂存会话尚未就绪，已取消拖出"
    if not isinstance(expected_keys, list) or not expected_keys or not all(isinstance(x, str) and x for x in expected_keys):
        return [], "缺少本次看到的暂存清单，已取消拖出"
    status, data = read_session(port, session_token, workspace_id, _http_json)
    if status != 200 or not data.get("ok") or data.get("closed"):
        return [], str(data.get("error") or "暂存会话已关闭或不可用")
    if data.get("missing"):
        return [], "暂存处有文件已移动或不存在，未拖出任何文件"
    items = data.get("items") or []
    if expected_revision != data.get("revision") or expected_keys != [x.get("key") for x in items]:
        return [], "暂存清单已变化，请核对新清单后再拖出"
    paths = exact_local_paths([x.get("abs_path") for x in items])
    if not paths:
        return [], "暂存处有文件不可访问或指向同一原件，未拖出任何文件"
    return paths, None


def _append_external_files_to_session(port, session_token, workspace_id, chosen_paths, revision=None):
    valid = local_file_paths(chosen_paths)
    if not valid:
        return False, {"error": "请拖入或选择本机普通文件（不接收文件夹和网络链接）"}
    operations = [{"op": "add", "item": {"kind": "external", "abs_path": p}} for p in valid]
    status, result = mutate_session(port, session_token, workspace_id, operations, revision, _http_json)
    return status == 200 and bool(result.get("ok")), result


def _write_ready(ready_file, toolkit):
    if ready_file:
        try:
            with Path(ready_file).open("x", encoding="utf-8") as stream:
                json.dump({"pid": os.getpid(), "toolkit": toolkit, "ready": True}, stream)
        except FileExistsError:
            pass


def _read_payload(raw):
    try:
        message = json.loads(raw or "{}")
        return message if isinstance(message, dict) else {}
    except (ValueError, TypeError):
        return {}


def _notify_js_source(name, value):
    return "(function(){const t=window.StagingTray;if(t&&t[" + json.dumps(name) + "])t[" + json.dumps(name) + "](" + json.dumps(value, ensure_ascii=True) + ");})();"


def _bridge_js(port, transport, toolkit):
    return """
(function() {
  if (location.origin !== %s && location.origin !== %s) return;
  if (window.GW_DESKTOP_BRIDGE) return;
  const send = function(payload) {
    try { %s; return true; } catch (e) { return false; }
  };
  // The row itself is draggable inside the page. A drag initiated by its
  // native grip must not also start WebKit/Chromium's HTML drag.
  let nativePending = false;
  function resetOwnDrag() { nativePending = false; }
  function sendNativeDrag(payload) {
    nativePending = true;
    const sent = send(payload);
    if (!sent) resetOwnDrag();
    return sent;
  }
  document.addEventListener('mousedown', resetOwnDrag, true);
  document.addEventListener('mouseup', resetOwnDrag, true);
  window.addEventListener('blur', resetOwnDrag);
  document.addEventListener('dragstart', function(event) {
    if (nativePending) { event.preventDefault(); event.stopImmediatePropagation(); }
  }, true);
  window.GW_DESKTOP_BRIDGE = {
    platform: %s,
    nativeFileDrag: true,
    bindStagingSession: function(token, workspaceId, revision) {
      return send({action:'bind_session', session_token:String(token||''), workspace_id:String(workspaceId||''),
                   revision:Number.isInteger(revision) ? revision : null});
    },
    startDragDocs: function(ids) { return sendNativeDrag({action:'drag_docs', doc_ids:ids}); },
    startDragSession: function(token, workspaceId, revision, keys) {
      return sendNativeDrag({action:'drag_session',session_token:String(token||''),workspace_id:String(workspaceId||''),
                   revision:revision,keys:keys});
    },
    pickExternalFiles: function(token, workspaceId) {
      return send({action:'pick_external',session_token:String(token||''),workspace_id:String(workspaceId||'')});
    }
  };
  function announce() {
    send({action:'bridge_ready'});
    window.dispatchEvent(new Event('gw-desktop-ready'));
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',announce,{once:true});
  else announce();
})();
""" % (json.dumps("http://127.0.0.1:" + str(port)), json.dumps("http://localhost:" + str(port)), transport, json.dumps(toolkit))


def _allowed_navigation(uri, port):
    return _is_trusted_origin(uri, port) or uri == "about:blank" or (uri.startswith("blob:") and _is_trusted_origin(uri[5:], port))


class _DesktopTransfer:
    def __init__(self, port, ready_file, toolkit, schedule, notify, drag, select_files, gesture=None):
        self.port, self.ready_file, self.toolkit = port, ready_file, toolkit
        self.schedule, self.notify, self.drag, self.select_files = schedule, notify, drag, select_files
        self.binding = None
        self.gesture = gesture if gesture is not None else DragGesture()

    def reset(self):
        self.binding = None
        self.gesture.cancel()

    @staticmethod
    def _binding_from(data):
        token, ws = data.get("session_token"), data.get("workspace_id")
        if not all(isinstance(x, str) and 0 < len(x) <= 64 and all(c.isalnum() or c in "_-" for c in x) for x in (token, ws)):
            return None
        return token, ws

    def handle(self, raw):
        data = _read_payload(raw)
        action = data.get("action")
        if action == "bridge_ready":
            _write_ready(self.ready_file, self.toolkit)
        elif action == "bind_session":
            key = self._binding_from(data)
            rev = data.get("revision")
            if key and (rev is None or (type(rev) is int and rev >= 0)):
                if not self.binding or self.binding[:2] != key:
                    self.gesture.cancel()
                if self.binding and self.binding[:2] == key and self.binding[2] is not None:
                    if rev is None or rev < self.binding[2]:
                        return
                self.binding = (*key, rev)
        elif action == "pick_external":
            if self.binding and self.binding[:2] == self._binding_from(data):
                before = self.binding
                self.add_paths(self.select_files(), before)
        elif action in ("drag_docs", "drag_session"):
            if action == "drag_session" and (not self.binding or self.binding[:2] != self._binding_from(data)):
                self.notify("onNativeDragError", "暂存会话已改变，请重新打开暂存处")
                return
            serial = self.gesture.claim()
            if serial is not None:
                threading.Thread(target=self._resolve_drag, args=(serial, data), daemon=True).start()

    def _resolve_drag(self, serial, data):
        if data["action"] == "drag_docs":
            paths, error = _resolve_doc_paths_strict(self.port, data.get("doc_ids"))
        else:
            paths, error = _resolve_session_paths_strict(
                self.port, data["session_token"], data["workspace_id"], data.get("revision"), data.get("keys"),
            )
        self.schedule(lambda: self._resolved_drag(serial, paths, error))

    def _resolved_drag(self, serial, paths, error):
        if self.gesture.serial != serial:
            return
        if error:
            self.gesture.cancel()
            self.notify("onNativeDragError", error)
        else:
            self.gesture.resolved(serial, paths)
            self.maybe_drag()

    def maybe_drag(self):
        result = self.gesture.take()
        if result:
            self.drag(*result)

    def add_paths(self, paths, binding=None):
        target = self.binding if binding is None else binding
        if not paths or not target:
            if paths:
                self.notify("onNativeDragError", "请先等工作台加载完成，再拖入暂存处")
            return False
        def work():
            ok, result = _append_external_files_to_session(self.port, target[0], target[1], paths, target[2])
            def report():
                if not self.binding or self.binding[:2] != target[:2]:
                    return
                if ok:
                    self.notify("onNativeExternalSynced", result)
                else:
                    self.notify("onNativeDragError", result.get("error") or "没有同步，请核对暂存处后重试")
            self.schedule(report)
        threading.Thread(target=work, daemon=True).start()
        return True

def _gtk_call(obj, method, *args):
    try:
        return getattr(obj, method)(*args)
    except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
        return None


def _gtk_event_source(event):
    """Prefer the physical device; old GDK bindings may expose only its pointer."""
    device = _gtk_call(event, "get_source_device")
    return device if device is not None else _gtk_call(event, "get_device")


class _GtkDragGesture(DragGesture):
    """Pair each worker result with the same, still-current native gesture."""
    def __init__(self, threshold=8, clock=None, max_age=2.5, max_total_age=10.0, on_timeout=None):
        self.clock = clock or time.monotonic
        self.max_age = max_age
        self.max_total_age = max_total_age
        self.on_timeout = on_timeout
        super().__init__(threshold)

    def cancel(self):
        super().cancel()
        self.source = None
        self.press_event = None
        self.started_at = 0.0
        self.deadline = 0.0

    def press(self, point, event=None):
        self.cancel()
        source = _gtk_event_source(event)
        if source is not None:
            self.point = point
            self.source = source
            self.press_event = event
            self.started_at = self.clock()
            self.deadline = self.started_at + self.max_age

    def _current(self):
        if self.point is None:
            return False
        now = self.clock()
        if now >= self.deadline or now >= self.started_at + self.max_total_age:
            # Clear the gesture first. More motion, a late worker, or a
            # callback re-entering the UI cannot report this timeout twice.
            expired = self.claimed
            event = self.event if self.event is not None else self.press_event
            self.cancel()
            if expired and self.on_timeout is not None:
                self.on_timeout(event)
            return False
        return True

    def claim(self):
        if not self._current() or self.claimed:
            return None
        self.claimed = True
        return self.serial

    def motion(self, point, event=None):
        if not self._current():
            return
        if _gtk_event_source(event) != self.source:
            self.cancel()
            return
        now = self.clock()
        self.deadline = min(now + self.max_age, self.started_at + self.max_total_age)
        super().motion(point, event)

    def resolved(self, serial, payload):
        if serial == self.serial and self.claimed and self._current():
            super().resolved(serial, payload)

    def take(self):
        if not self._current():
            return None
        deadline = self.deadline
        result = super().take()
        return (result[0], (result[1], deadline)) if result else None


def _observe_gtk_left_button(window, event, left_mask):
    """Read live GDK state, never a saved button flag or an unrelated seat."""
    if window is None:
        return None
    effective = _gtk_call(event, "get_device")
    source = _gtk_event_source(event)
    seat = _gtk_call(event, "get_seat")
    if seat is None:
        seat = _gtk_call(effective, "get_seat") or _gtk_call(source, "get_seat")
    seat_pointer = _gtk_call(seat, "get_pointer")
    candidates = []
    for device in (seat_pointer, effective, source):
        if device is not None and device not in candidates:
            candidates.append(device)
    for device in candidates:
        for method in ("get_device_position", "get_device_position_double"):
            state = _gtk_call(window, method, device)
            if isinstance(state, tuple) and len(state) == 4:
                try:
                    return bool(state[3] & left_mask)
                except (TypeError, ValueError):
                    pass
        if device == seat_pointer or device == effective:
            # A separate current-state API for master pointers. Older GI
            # versions may not return the modifier mask as a separate output.
            state = _gtk_call(device, "get_state", window)
            if isinstance(state, tuple) and len(state) == 2:
                try:
                    return bool(state[1] & left_mask)
                except (TypeError, ValueError):
                    pass
    return None


def _gtk_drag_still_held(window, event, left_mask, active, deadline, clock=None, on_expired=None):
    now = clock or time.monotonic
    if event is None or not active():
        return False
    if on_expired is None and now() >= deadline:
        return False
    held = _observe_gtk_left_button(window, event, left_mask)
    if not active():
        return False
    if now() >= deadline:
        if held is True and on_expired is not None:
            on_expired()
        return False
    return held


def _gtk_drag_recovery_message(widget, reason):
    # The window may be XWayland even when WAYLAND_DISPLAY exists. Do not
    # label it Wayland unless the actual GDK display identifies itself.
    display = _gtk_call(widget, "get_display")
    if display is not None and "wayland" in type(display).__name__.lower():
        return "当前 Wayland 会话中，" + reason + "。可改用本机悬浮窗或下载 ZIP。"
    return reason + "。可改用本机悬浮窗或下载 ZIP。"


def _run_webkit2_gtk(port, title, ready_file=None):
    import gi
    gi.require_version("Gtk", "3.0")
    for version in ("4.1", "4.0"):
        try:
            gi.require_version("WebKit2", version)
            break
        except ValueError:
            continue
    else:
        raise RuntimeError("未检测到系统 WebKit2 组件")

    from gi.repository import Gdk, GLib, Gtk, WebKit2
    targets = [Gtk.TargetEntry.new("text/uri-list", 0, 0)]

    class DesktopShell(Gtk.Window):
        def __init__(self):
            super().__init__(title=title)
            self.set_default_size(1440, 900)
            self.connect("destroy", self._destroy)
            self.connect("focus-out-event", self._cancel_pending_drag)
            self.connect("notify::is-active", self._window_activation_changed)
            self.connect("unmap", self._cancel_pending_drag)
            self._drag_uris = []
            manager = WebKit2.UserContentManager()
            manager.register_script_message_handler("gwNativeDrag")
            manager.connect("script-message-received::gwNativeDrag", self._on_message)
            manager.add_script(WebKit2.UserScript(
                _bridge_js(port, "window.webkit.messageHandlers.gwNativeDrag.postMessage(JSON.stringify(payload))", "kylin-webkit2"),
                WebKit2.UserContentInjectedFrames.TOP_FRAME, WebKit2.UserScriptInjectionTime.START, None, None,
            ))
            self.view = WebKit2.WebView.new_with_user_content_manager(manager)
            self.view.get_settings().set_enable_developer_extras(False)
            self.transfer = _DesktopTransfer(
                port, ready_file, "gtk3-webkit2", self._schedule, self._notify,
                self._start_drag, self._choose_files, gesture=_GtkDragGesture(on_timeout=self._gesture_timed_out),
            )
            self.view.connect("decide-policy", self._navigation)
            self.view.connect("load-changed", self._load_changed)
            self.view.add_events(
                Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.FOCUS_CHANGE_MASK
            )
            self.view.connect("focus-out-event", self._cancel_pending_drag)
            self.view.connect("grab-broken-event", self._cancel_pending_drag)
            self.view.connect("unmap", self._cancel_pending_drag)
            self.view.connect("button-press-event", self._press)
            self.view.connect("button-release-event", self._release)
            self.view.connect("motion-notify-event", self._motion)
            self.view.connect("drag-data-get", self._drag_data_get)
            self.view.connect("drag-end", self._drag_end)

            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            drop = Gtk.EventBox()
            caption = Gtk.Label(label="拖本机文件到这里 · 仅暂存")
            caption.set_margin_top(7)
            caption.set_margin_bottom(7)
            drop.add(caption)
            drop.drag_dest_set(Gtk.DestDefaults.ALL, targets, Gdk.DragAction.COPY)
            drop.connect("drag-data-received", self._drop_files)
            body.pack_start(drop, False, False, 0)
            body.pack_start(self.view, True, True, 0)
            self.add(body)
            self.view.load_uri("http://127.0.0.1:" + str(port) + "/")

        def _schedule(self, callback):
            def run():
                callback()
                return False
            GLib.idle_add(run)

        def _navigation(self, _view, decision, decision_type):
            if decision_type not in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
                return False
            action = decision.get_navigation_action()
            request = action.get_request() if action is not None else decision.get_request()
            uri = request.get_uri() or ""
            if decision_type == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
                if _is_trusted_origin(uri, port):
                    webbrowser.open(uri)
                decision.ignore()
                return True
            if not _allowed_navigation(uri, port):
                decision.ignore()
                return True
            return False

        def _load_changed(self, _view, phase):
            if phase == WebKit2.LoadEvent.STARTED:
                self.transfer.reset()

        def _notify(self, name, value):
            if _is_trusted_origin(self.view.get_uri(), port):
                self.view.run_javascript(_notify_js_source(name, value), None, None, None)

        def _on_message(self, _manager, result):
            if _is_trusted_origin(self.view.get_uri(), port):
                self.transfer.handle(result.get_js_value().to_string())

        def _choose_files(self):
            dialog = Gtk.FileChooserDialog(title="选择本机文件加入暂存处", parent=self, action=Gtk.FileChooserAction.OPEN)
            dialog.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, Gtk.STOCK_OPEN, Gtk.ResponseType.OK)
            dialog.set_select_multiple(True)
            try:
                return list(dialog.get_filenames() or []) if dialog.run() == Gtk.ResponseType.OK else []
            finally:
                dialog.destroy()

        def _drop_files(self, _widget, _ctx, _x, _y, data, _info, _time):
            if _is_trusted_origin(self.view.get_uri(), port):
                paths = uri_file_paths(data.get_uris() or [])
                if not self.transfer.add_paths(paths) and not paths:
                    self._notify("onNativeDragError", "未加入任何文件，请拖入保存在本机的普通文件")

        def _cancel_pending_drag(self, *_):
            # A committed native drag may cross into another application.
            # Only a pending gesture is invalidated here, not its URI list.
            self.transfer.gesture.cancel()
            return False

        def _window_activation_changed(self, *_):
            if not self.is_active():
                self._cancel_pending_drag()

        def _destroy(self, *_):
            self._cancel_pending_drag()
            Gtk.main_quit()

        def _drag_active(self):
            return bool(_gtk_call(self, "get_mapped") and _gtk_call(self, "is_active"))

        def _notify_drag_timeout(self):
            self._notify("onNativeDragError", "拖拽已超时。请松开鼠标后重新按住拖出，或下载 ZIP。")

        def _gesture_timed_out(self, event):
            # A released button, a deactivated window, and a missing GDK
            # observation are not affirmative evidence of an active attempt.
            if _gtk_drag_still_held(
                _gtk_call(self.view, "get_window"), event, Gdk.ModifierType.BUTTON1_MASK,
                self._drag_active, float("inf"),
            ) is True:
                self._notify_drag_timeout()

        def _press(self, _widget, event):
            if event.button == 1:
                self.transfer.gesture.press((event.x, event.y), event.copy())
            else:
                self._cancel_pending_drag()
            return False

        def _release(self, _widget, event):
            if event.button == 1:
                self._cancel_pending_drag()
            return False

        def _motion(self, _widget, event):
            if event.state & Gdk.ModifierType.BUTTON1_MASK:
                self.transfer.gesture.motion((event.x, event.y), event.copy())
                self.transfer.maybe_drag()
            else:
                self._cancel_pending_drag()
            return False

        def _start_drag(self, paths, proof):
            if self._drag_uris or not _is_trusted_origin(self.view.get_uri(), port):
                return
            event, deadline = proof
            # Paths have been checked by the worker. Do not block the GTK loop
            # on disk I/O between the final live check and the start of the drag.
            uris = [Path(p).as_uri() for p in paths]
            native_targets = Gtk.TargetList.new(targets)
            held = _gtk_drag_still_held(
                _gtk_call(self.view, "get_window"), event, Gdk.ModifierType.BUTTON1_MASK,
                self._drag_active, deadline, on_expired=self._notify_drag_timeout,
            )
            if held is None:
                self._notify("onNativeDragError",
                             _gtk_drag_recovery_message(self.view, "未能确认鼠标仍按住，已取消拖出"))
                return
            if not held:
                return
            self._drag_uris = uris
            started = _gtk_call(
                self.view, "drag_begin_with_coordinates", native_targets, Gdk.DragAction.COPY, 1, event, -1, -1,
            )
            if started is None:
                self._drag_uris = []
                self._notify("onNativeDragError",
                             _gtk_drag_recovery_message(self.view, "系统未接起原生拖拽"))

        def _drag_data_get(self, _widget, _ctx, selection, _info, _time):
            if self._drag_uris:
                selection.set_uris(self._drag_uris)

        def _drag_end(self, *_):
            self._drag_uris = []

    win = DesktopShell()
    win.show_all()
    Gtk.main()
    return 0

def _run_pyqt_webengine(port, title, ready_file=None):
    from PyQt5.QtCore import QEvent, QFile, QIODevice, QMimeData, QObject, QUrl, Qt, pyqtSignal, pyqtSlot
    from PyQt5.QtGui import QDrag
    from PyQt5.QtWebChannel import QWebChannel
    from PyQt5.QtWebEngineWidgets import QWebEnginePage, QWebEngineScript, QWebEngineView
    from PyQt5.QtWidgets import QApplication, QFileDialog, QLabel, QVBoxLayout, QWidget

    class Scheduler(QObject):
        ready = pyqtSignal(object)

    class RestrictedPage(QWebEnginePage):
        def acceptNavigationRequest(self, url, _type, _main):
            return _allowed_navigation(url.toString(), port)

        def createWindow(self, _kind):
            # The local page uses window.open() for some document previews.
            # Give that page no channel; send only its local navigation to the browser.
            class PreviewPage(QWebEnginePage):
                def acceptNavigationRequest(self, url, _type, _main):
                    uri = url.toString()
                    if uri == "about:blank":
                        return True
                    if _is_trusted_origin(uri, port):
                        webbrowser.open(uri)
                    self.deleteLater()
                    return False
            return PreviewPage(self)

    class Bridge(QObject):
        @pyqtSlot(str)
        def invokeJson(self, raw):
            if _is_trusted_origin(view.url().toString(), port):
                transfer.handle(raw)

    class DropStrip(QLabel):
        def __init__(self):
            super().__init__("拖本机文件到这里 · 仅暂存")
            self.setAlignment(Qt.AlignCenter)
            self.setMinimumHeight(31)
            self.setAcceptDrops(True)

        def dragEnterEvent(self, event):
            if transfer.binding and event.mimeData().hasUrls() and event.possibleActions() & Qt.CopyAction:
                event.setDropAction(Qt.CopyAction)
                event.accept()

        def dropEvent(self, event):
            paths = uri_file_paths([url.toString(QUrl.FullyEncoded) for url in event.mimeData().urls()])
            if event.possibleActions() & Qt.CopyAction and transfer.add_paths(paths):
                event.setDropAction(Qt.CopyAction)
                event.accept()
            else:
                event.ignore()

    class GestureFilter(QObject):
        def eventFilter(self, obj, event):
            if not isinstance(obj, QWidget) or (obj is not view and not view.isAncestorOf(obj)):
                return False
            kind = event.type()
            if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                point = event.globalPos()
                transfer.gesture.press((point.x(), point.y()))
            elif kind == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
                transfer.gesture.cancel()
            elif kind == QEvent.MouseMove:
                if event.buttons() & Qt.LeftButton:
                    point = event.globalPos()
                    transfer.gesture.motion((point.x(), point.y()))
                    transfer.maybe_drag()
                else:
                    transfer.gesture.cancel()
            return False

    app = QApplication.instance() or QApplication(sys.argv)
    resource = QFile(":/qtwebchannel/qwebchannel.js")
    if not resource.open(QIODevice.ReadOnly):
        raise RuntimeError("QtWebChannel 缺少本机脚本资源，不能启用原生桥")
    qwebchannel_js = bytes(resource.readAll()).decode("utf-8")
    resource.close()

    shell = QWidget()
    shell.setWindowTitle(title)
    shell.resize(1440, 900)
    layout = QVBoxLayout(shell)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    view = QWebEngineView(shell)
    page = RestrictedPage(view)
    view.setPage(page)

    scheduler = Scheduler(shell)
    scheduler.ready.connect(lambda callback: callback(), Qt.QueuedConnection)

    def notify(name, value):
        if _is_trusted_origin(view.url().toString(), port):
            page.runJavaScript(_notify_js_source(name, value))

    def drag(paths, _event):
        if not _is_trusted_origin(view.url().toString(), port) or not (QApplication.mouseButtons() & Qt.LeftButton):
            return
        valid = exact_local_paths(paths)
        if not valid:
            notify("onNativeDragError", "文件在拖出前已不可访问，请重试")
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(path) for path in valid])
        native_drag = QDrag(view)
        native_drag.setMimeData(mime)
        native_drag.exec_(Qt.CopyAction)

    transfer = _DesktopTransfer(
        port, ready_file, "qt5-webengine", scheduler.ready.emit, notify, drag,
        lambda: QFileDialog.getOpenFileNames(shell, "选择本机文件加入暂存处")[0],
    )
    transfer.gesture.threshold = QApplication.startDragDistance()
    gesture_filter = GestureFilter(shell)
    app.installEventFilter(gesture_filter)
    view.loadStarted.connect(transfer.reset)
    layout.addWidget(DropStrip())
    layout.addWidget(view, 1)

    channel = QWebChannel(page)
    bridge = Bridge(page)
    channel.registerObject("gwQtBridge", bridge)
    page.setWebChannel(channel)
    js = _bridge_js(port, "bridge.invokeJson(JSON.stringify(payload))", "kylin-qtwebengine")
    script = QWebEngineScript()
    script.setName("GW local desktop bridge")
    script.setWorldId(QWebEngineScript.MainWorld)
    script.setInjectionPoint(QWebEngineScript.DocumentCreation)
    script.setRunsOnSubFrames(False)
    script.setSourceCode(qwebchannel_js + """
(function() {
 function connect() {
  if (!window.qt || !qt.webChannelTransport || typeof QWebChannel !== 'function') return false;
  new QWebChannel(qt.webChannelTransport,function(ch) { const bridge = ch.objects.gwQtBridge;
""" + js + """
  });
  return true;
 }
 if (!connect()) document.addEventListener('DOMContentLoaded',connect,{once:true});
})();
""")
    page.scripts().insert(script)
    view.load(QUrl("http://127.0.0.1:" + str(port) + "/"))
    shell.show()
    return app.exec_()


def main():
    parser = argparse.ArgumentParser(description="GW-Workbench 麒麟 V10 原生桌面窗口壳")
    parser.add_argument("--port", type=int, default=int(os.environ.get("GW_PORT", "8090")))
    parser.add_argument("--title", default="公文与材料智能工作台")
    parser.add_argument("--ready-file", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform == "win32":
        print("Windows 使用网页模式。", file=sys.stderr)
        return 2
    try:
        try:
            return _run_webkit2_gtk(args.port, args.title, args.ready_file)
        except Exception:
            return _run_pyqt_webengine(args.port, args.title, args.ready_file)
    except Exception as exc:
        print("桌面组件无法启动，请使用网页模式：" + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

