#!/usr/bin/env python3
"""Linux-native, copy-only temporary staging window bound to one page and workspace."""
import argparse
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path

from gw_native import exact_local_paths, http_json, mutate_session, read_session, uri_file_paths

try:
    import fcntl
except ImportError:
    fcntl = None


def _acquire_session_lock(port, session, workspace):
    uid = os.getuid()
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / ("gw-workbench-" + str(uid))
    base.mkdir(mode=0o700, exist_ok=True)
    info = base.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) & 0o077:
        raise RuntimeError("无法验证当前用户的原生暂存运行目录")
    ident = hashlib.sha256((str(port) + "\0" + session + "\0" + workspace).encode("utf-8")).hexdigest()[:32]
    fd = os.open(str(base / ("tray-" + ident + ".lock")), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    handle = os.fdopen(fd, "r+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def _run_launch_lease(port, session, workspace, launch_id, toolkit, stop, on_lost, request=http_json):
    """Reject orphan helpers after restart; never claim readiness without the launch receipt."""
    payload = {
        "session_token": session, "workspace_id": workspace, "launch_id": launch_id,
        "pid": os.getpid(), "toolkit": toolkit,
    }
    accepted = False
    misses = 0
    while not stop.is_set():
        status, data = request(port, "/api/local/tray/ready", method="POST", payload=payload)
        if status == 200 and data.get("ok"):
            accepted = True
            misses = 0
        else:
            misses += 1
            if 400 <= status < 500 or misses >= 3:
                print("原生暂存窗口的启动回执不再有效，请从当前页面重试。", file=sys.stderr)
                on_lost()
                return
        # While starting, retry transient local failures quickly. Once ready this
        # also validates the process binding after a server restart.
        if stop.wait(5.0 if accepted else 0.15):
            return


def _copy_files(paths):
    paths = exact_local_paths(paths)
    if not paths:
        return False
    uris = [Path(path).as_uri() for path in paths]
    xclip = (["xclip", "-selection", "clipboard", "-t", "x-special/gnome-copied-files"], "copy\n" + "\n".join(uris))
    wl = (["wl-copy", "--type", "text/uri-list"], "\r\n".join(uris) + "\r\n")
    for command, data in ((wl, xclip) if os.environ.get("WAYLAND_DISPLAY") else (xclip, wl)):
        try:
            result = subprocess.run(command, input=data.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
            if result.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return False


class _TrayModel:
    """Keep confirmed data visible and serialize native operations."""
    def __init__(self, port, token, workspace, schedule, changed, status, close, request=http_json):
        self.port, self.token, self.workspace = port, token, workspace
        self.schedule, self.changed, self.status, self.close = schedule, changed, status, close
        self.request = request
        self.revision = None
        self.items, self.missing = [], []
        self.queue = deque()
        self.writing = self.polling = self.disconnected = self.closed = False

    def _run(self, worker, finish):
        def task():
            try:
                status, result = worker()
            except Exception:
                status, result = 0, {"error": "操作未确认，请稍后重试"}
            self.schedule(lambda: finish(status, result))
        threading.Thread(target=task, daemon=True).start()

    def poll(self):
        if self.closed or self.polling or self.writing:
            return
        self.polling = True
        self._run(lambda: read_session(self.port, self.token, self.workspace, self.request), self._finished_poll)

    def _apply(self, data):
        if data.get("closed") or data.get("workspace_mismatch"):
            self.closed = True
            self.queue.clear()
            self.close()
            return
        revision = data.get("revision")
        if type(revision) is not int or (self.revision is not None and revision < self.revision):
            return
        new_items, new_missing = data.get("items") or [], data.get("missing") or []
        changed = (new_items, new_missing) != (self.items, self.missing)
        self.items, self.missing, self.revision = new_items, new_missing, revision
        if changed:
            self.changed()

    def _finished_poll(self, status, data):
        self.polling = False
        if self.closed:
            return
        if data.get("closed") or data.get("workspace_mismatch"):
            self._apply(data)
            return
        if status == 200 and data.get("ok"):
            was_offline, self.disconnected = self.disconnected, False
            self._apply(data)
            if was_offline:
                self.status("已重新连接暂存处")
        elif not self.disconnected:
            self.disconnected = True
            self.status("暂未连接工作台，拖出暂停")

    def enqueue(self, operations, success):
        if self.closed or not operations:
            return
        self.queue.append((operations, self.revision, success))
        self._write_next()

    def _write_next(self):
        if self.closed or self.writing or not self.queue:
            return
        ops, rev, success = self.queue.popleft()
        self.writing = True
        self.status("正在同步暂存处…")
        self._run(
            lambda: mutate_session(self.port, self.token, self.workspace, ops, rev, self.request),
            lambda status, result: self._finished_write(status, result, success),
        )

    def _finished_write(self, status, data, success):
        self.writing = False
        if self.closed:
            return
        if data.get("closed") or data.get("workspace_mismatch"):
            self._apply(data)
            return
        if status == 200 and data.get("ok"):
            self.disconnected = False
            self._apply(data)
            self.status(success)
        else:
            self.status(data.get("error") or "未确认同步，原暂存清单未在此处修改")
            self.poll()
        self._write_next()

    def add_uris(self, uris):
        paths = uri_file_paths(uris)
        if not paths:
            self.status("未加入文件：请拖入本机普通文件")
            return False
        self.enqueue([{"op": "add", "item": {"kind": "external", "abs_path": p}} for p in paths], "暂存处已同步")
        return True

    def remove(self, key):
        if key:
            self.enqueue([{"op": "remove", "key": key}], "已同步移出暂存处；未动原件")

    def clear(self):
        self.enqueue([{"op": "clear"}], "已确认清空；未动原件")

    def paths(self, key=None):
        if self.closed or self.disconnected or self.revision is None or self.writing or self.queue:
            self.status("暂存清单尚未同步，未拖出任何文件")
            return []
        if not key and self.missing:
            self.status("暂存处有失效文件；未拖出不完整清单")
            return []
        selected = [it.get("abs_path") for it in self.items if key is None or key == it.get("key")]
        paths = exact_local_paths(selected)
        if not paths:
            self.status("没有可拖出的完整文件清单")
        return paths

    def copy(self):
        paths = self.paths()
        if paths:
            self._run(lambda: (200, {"ok": _copy_files(paths)}),
                      lambda _, result: self.status("已写入文件剪贴板" if result.get("ok") else "复制未成功，请使用拖出文件"))

def _run_gtk3(port, session, workspace, launch_id):
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, GLib, Gtk
    targets = [Gtk.TargetEntry.new("text/uri-list", 0, 0)]

    class TrayWindow(Gtk.Window):
        def __init__(self):
            super().__init__(title="工作台暂存处")
            self.set_keep_above(True)
            self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
            self.set_default_size(322, 385)
            self.set_border_width(8)
            self.lease_stop = threading.Event()
            self.connect("destroy", self._close)
            self.collapsed, self._dragging, self._frozen = False, False, []
            layout = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.add(layout)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            self.caption = Gtk.Label(label="暂存处 · 0")
            self.caption.set_xalign(0)
            top.pack_start(self.caption, True, True, 0)
            pin = Gtk.ToggleButton(label="置顶")
            pin.set_active(True)
            pin.connect("toggled", lambda button: self.set_keep_above(button.get_active()))
            top.pack_start(pin, False, False, 0)
            self.fold = Gtk.Button(label="收起")
            self.fold.connect("clicked", self._fold)
            top.pack_start(self.fold, False, False, 0)
            layout.pack_start(top, False, False, 0)
            self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            layout.pack_start(self.body, True, True, 0)
            self.grip = Gtk.EventBox()
            self.grip_label = Gtk.Label(label="按住此处拖出全部文件")
            self.grip_label.set_margin_top(8)
            self.grip_label.set_margin_bottom(8)
            self.grip.get_style_context().add_class("frame")
            self.grip.add(self.grip_label)
            self._add_drag_source(self.grip)
            self.body.pack_start(self.grip, False, False, 0)
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            self.rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            scroll.add(self.rows)
            self.body.pack_start(scroll, True, True, 0)
            controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            self.body.pack_start(controls, False, False, 0)
            self.status = Gtk.Label(label="把本机文件拖入此窗，仅暂存")
            self.status.set_xalign(0)
            self.status.set_line_wrap(True)
            self.body.pack_start(self.status, False, False, 0)
            self.model = _TrayModel(port, session, workspace, self._schedule, self._render, self.status.set_text, self.destroy)
            for label, command in (("复制文件", self.model.copy), ("清空", self.model.clear)):
                button = Gtk.Button(label=label)
                button.connect("clicked", lambda _btn, cb=command: cb())
                controls.pack_start(button, True, True, 0)
            self.drag_dest_set(Gtk.DestDefaults.ALL, targets, Gdk.DragAction.COPY)
            self.connect("drag-data-received", lambda _w, _c, _x, _y, data, _i, _t: self.model.add_uris(data.get_uris() or []))
            GLib.idle_add(self._ready)
            GLib.timeout_add(750, self._poll)

        @staticmethod
        def _schedule(fn):
            def invoke():
                fn()
                return False
            GLib.idle_add(invoke)

        def _close(self, *_):
            self.lease_stop.set()
            Gtk.main_quit()

        def _ready(self):
            threading.Thread(target=_run_launch_lease,
                             args=(port, session, workspace, launch_id, "gtk3", self.lease_stop,
                                   lambda: self._schedule(self.destroy)), daemon=True).start()
            self.model.poll()
            return False

        def _poll(self):
            self.model.poll()
            return not self.model.closed

        def _fold(self, _button):
            self.collapsed = not self.collapsed
            self.body.set_visible(not self.collapsed)
            self.fold.set_label("展开" if self.collapsed else "收起")
            self.resize(206 if self.collapsed else 322, 42 if self.collapsed else 385)

        def _add_drag_source(self, widget, key=None):
            widget.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, targets, Gdk.DragAction.COPY)
            widget.connect("drag-begin", lambda _w, _c: self._drag_begin(key))
            widget.connect("drag-data-get", self._drag_data)
            widget.connect("drag-end", self._drag_end)

        def _drag_begin(self, key):
            self._dragging = True
            self._frozen = self.model.paths(key)

        def _drag_data(self, _widget, _ctx, data, _info, _time):
            paths = exact_local_paths(self._frozen)
            if paths:
                data.set_uris([Path(p).as_uri() for p in paths])
            elif self._frozen:
                self.status.set_text("有文件已移动，未拖出任何文件")

        def _drag_end(self, *_args):
            self._dragging = False
            self._frozen = []
            self._render()

        def _render(self):
            if self._dragging:
                return
            count, missing = len(self.model.items), len(self.model.missing)
            self.caption.set_text("暂存处 · " + str(count) + ("（另有失效项）" if missing else ""))
            self.grip_label.set_text("按住此处拖出全部 " + str(count) + " 项" if count else "待添加文件")
            for child in self.rows.get_children():
                self.rows.remove(child)
            for item in self.model.items:
                row, contents = Gtk.EventBox(), Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                row.add(contents)
                label = Gtk.Label(label=("本机 · " if item.get("kind") == "external" else "") + item.get("filename", ""))
                label.set_ellipsize(3)
                label.set_xalign(0)
                contents.pack_start(label, True, True, 3)
                remove = Gtk.Button(label="移除")
                remove.connect("clicked", lambda _btn, key=item.get("key"): self.model.remove(key))
                contents.pack_start(remove, False, False, 0)
                self._add_drag_source(row, item.get("key"))
                self.rows.pack_start(row, False, False, 0)
            self.rows.show_all()

    window = TrayWindow()
    window.show_all()
    Gtk.main()
    return 0


def _run_pyqt5(port, session, workspace, launch_id):
    from PyQt5.QtCore import QMimeData, QObject, QTimer, QUrl, Qt, pyqtSignal
    from PyQt5.QtGui import QDrag
    from PyQt5.QtWidgets import QApplication, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget

    class Scheduler(QObject):
        ready = pyqtSignal(object)

    def native_drag(widget, paths):
        if not paths:
            return
        value = QMimeData()
        value.setUrls([QUrl.fromLocalFile(path) for path in paths])
        drag = QDrag(widget)
        drag.setMimeData(value)
        drag.exec_(Qt.CopyAction)

    class Grip(QLabel):
        def mousePressEvent(self, event):
            self.from_point = event.pos() if event.button() == Qt.LeftButton else None

        def mouseMoveEvent(self, event):
            point = getattr(self, "from_point", None)
            if point is not None and event.buttons() & Qt.LeftButton and (point - event.pos()).manhattanLength() >= QApplication.startDragDistance():
                self.from_point = None
                native_drag(self, tray.model.paths())

    class Files(QListWidget):
        def startDrag(self, _supported):
            item = self.currentItem()
            if item is not None:
                native_drag(self, tray.model.paths(item.data(Qt.UserRole)))

    class Tray(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("工作台暂存处")
            self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint | Qt.Tool)
            self.resize(322, 385)
            self.setAcceptDrops(True)
            self.lease_stop = threading.Event()
            layout = QVBoxLayout(self)
            heading = QHBoxLayout()
            self.caption = QLabel("暂存处 · 0")
            heading.addWidget(self.caption, 1)
            self.pin = QPushButton("置顶")
            self.pin.setCheckable(True)
            self.pin.setChecked(True)
            self.pin.clicked.connect(self._set_pin)
            heading.addWidget(self.pin)
            self.collapse = QPushButton("收起")
            self.collapse.clicked.connect(self._fold)
            heading.addWidget(self.collapse)
            layout.addLayout(heading)
            self.body = QWidget()
            body = QVBoxLayout(self.body)
            body.setContentsMargins(0, 0, 0, 0)
            self.grip = Grip("按住此处拖出全部文件")
            self.grip.setAlignment(Qt.AlignCenter)
            self.grip.setMinimumHeight(31)
            body.addWidget(self.grip)
            self.files = Files()
            self.files.setDragEnabled(True)
            body.addWidget(self.files)
            buttons = QHBoxLayout()
            body.addLayout(buttons)
            self.status = QLabel("把本机文件拖入此窗，仅暂存")
            self.status.setWordWrap(True)
            body.addWidget(self.status)
            layout.addWidget(self.body, 1)
            self.scheduler = Scheduler(self)
            self.scheduler.ready.connect(lambda fn: fn(), Qt.QueuedConnection)
            self.model = _TrayModel(port, session, workspace, self.scheduler.ready.emit, self._render, self.status.setText, self.close)
            for label, callback in (("复制文件", self.model.copy), ("移除所选", self._remove), ("清空", self.model.clear)):
                button = QPushButton(label)
                button.clicked.connect(lambda _checked=False, fn=callback: fn())
                buttons.addWidget(button)
            self.timer = QTimer(self)
            self.timer.timeout.connect(self.model.poll)
            self.timer.start(750)
            QTimer.singleShot(0, self._ready)

        def closeEvent(self, event):
            self.lease_stop.set()
            super().closeEvent(event)

        def _ready(self):
            threading.Thread(target=_run_launch_lease,
                             args=(port, session, workspace, launch_id, "pyqt5", self.lease_stop,
                                   lambda: self.scheduler.ready.emit(self.close)), daemon=True).start()
            self.model.poll()

        def _set_pin(self, active):
            flags = self.windowFlags()
            self.setWindowFlags(flags | Qt.WindowStaysOnTopHint if active else flags & ~Qt.WindowStaysOnTopHint)
            self.show()

        def _fold(self):
            folded = self.body.isVisible()
            self.body.setVisible(not folded)
            self.collapse.setText("展开" if folded else "收起")
            self.resize(206 if folded else 322, 42 if folded else 385)

        def _remove(self):
            current = self.files.currentItem()
            if current is not None:
                self.model.remove(current.data(Qt.UserRole))

        def dragEnterEvent(self, event):
            if event.mimeData().hasUrls() and event.possibleActions() & Qt.CopyAction:
                event.setDropAction(Qt.CopyAction)
                event.accept()

        def dropEvent(self, event):
            files = [url.toString(QUrl.FullyEncoded) for url in event.mimeData().urls()]
            if event.possibleActions() & Qt.CopyAction and self.model.add_uris(files):
                event.setDropAction(Qt.CopyAction)
                event.accept()
            else:
                event.ignore()

        def _render(self):
            count = len(self.model.items)
            self.caption.setText("暂存处 · " + str(count) + ("（另有失效项）" if self.model.missing else ""))
            self.grip.setText("按住此处拖出全部 " + str(count) + " 项" if count else "待添加文件")
            item = self.files.currentItem()
            key = item.data(Qt.UserRole) if item else None
            self.files.clear()
            for row in self.model.items:
                item = QListWidgetItem(("本机 · " if row.get("kind") == "external" else "") + row.get("filename", ""))
                item.setData(Qt.UserRole, row.get("key"))
                self.files.addItem(item)
                if row.get("key") == key:
                    self.files.setCurrentItem(item)

    app = QApplication.instance() or QApplication(sys.argv)
    tray = Tray()
    tray.show()
    return app.exec_()

def main():
    parser = argparse.ArgumentParser(description="GW-Workbench 原生悬浮暂存窗")
    parser.add_argument("--port", type=int, default=int(os.environ.get("GW_PORT", "8090")))
    parser.add_argument("--session", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--launch-id", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if fcntl is None or sys.platform == "win32":
        print("Windows 使用网页暂存和打包下载。", file=sys.stderr)
        return 2
    if not args.launch_id:
        print("请从网页暂存处打开原生窗口。", file=sys.stderr)
        return 2
    try:
        lock = _acquire_session_lock(args.port, args.session, args.workspace)
        if lock is None:
            print("此会话的原生暂存窗已运行，请切回现有窗口。", file=sys.stderr)
            return 2
        with lock:
            try:
                return _run_gtk3(args.port, args.session, args.workspace, args.launch_id)
            except Exception:
                return _run_pyqt5(args.port, args.session, args.workspace, args.launch_id)
    except Exception as exc:
        print("无法启动本机原生暂存窗，请使用网页模式：" + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

