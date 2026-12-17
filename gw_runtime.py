#!/usr/bin/env python3
"""GW 进程管理。仅依赖标准库；状态文件可清理，互斥以操作系统文件锁为准。"""
import argparse
import contextlib
import http.client
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATE_NAME = "server.state.json"
READY_PATH = "/__gw_ready__"


class InstanceBusy(RuntimeError):
    pass


@contextlib.contextmanager
def _lock(path: Path, shared: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    # 不删除锁文件。即使异常退出，系统也会释放锁；删除并重建反而会产生两个锁。
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            mode = msvcrt.LK_NBRLCK if shared else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(handle.fileno(), mode, 1)
            except OSError as exc:
                raise InstanceBusy("工作台或维护任务正占用数据目录") from exc
        else:
            import fcntl
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            try:
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise InstanceBusy("工作台或维护任务正占用数据目录") from exc
        yield


@contextlib.contextmanager
def instance_lock(data_dir: Path, *, service: bool = False):
    """维护默认独占服务和命令行。服务本身可与正常 CLI/MCP 共存。"""
    data_dir = Path(data_dir).resolve()
    with _lock(data_dir / "server.lock"):
        if service:
            yield
        else:
            with _lock(data_dir / "cli.lock"):
                yield


def cli_lock(data_dir: Path):
    return _lock(Path(data_dir).resolve() / "cli.lock", shared=True)


def resolve_port(data_dir: Path, port=None) -> int:
    raw = port if port is not None else os.getenv("GW_PORT") or os.getenv("PORT")
    if raw is None:
        config = data_dir / "config.json"
        if config.is_file():
            cfg = json.loads(config.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                raise ValueError("config.json 应为 JSON 对象，请检查配置")
            raw = cfg.get("port", 8090)
        else:
            raw = 8090
    if not str(raw).isdigit() or not 1 <= int(raw) <= 65535:
        raise ValueError("端口须是 1–65535 的整数")
    return int(raw)


def _write(path: Path, value: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".gw-run-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value + "\n")
        os.replace(tmp, str(path))
    finally:
        Path(tmp).unlink(missing_ok=True)


def _state(data_dir: Path = DATA_DIR):
    try:
        info = json.loads((data_dir / STATE_NAME).read_text(encoding="utf-8"))
        if (isinstance(info, dict) and isinstance(info.get("pid"), int)
                and isinstance(info.get("port"), int) and 0 < info["port"] <= 65535
                and isinstance(info.get("instance"), str) and info["instance"]):
            return info
    except (OSError, ValueError):
        pass
    return None


def _active(data_dir: Path = DATA_DIR):
    info = _state(data_dir)
    if info:
        try:
            with instance_lock(data_dir, service=True):
                return None  # 上次非正常退出留下的陈旧状态
        except InstanceBusy:
            return info
    return None


def _ready(info) -> bool:
    if not info or info.get("phase") != "ready":
        return False
    client = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=0.7)
    try:
        client.request("GET", READY_PATH)
        r = client.getresponse()
        if r.status != 200:
            return False
        reply = json.loads(r.read(4096))
        return (isinstance(reply, dict) and reply.get("service") == "gw-workbench"
                and reply.get("phase") == "ready" and reply.get("pid") == info["pid"]
                and reply.get("instance") == info["instance"])
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        client.close()


class ManagedHTTPServer(ThreadingHTTPServer):
    # 等待已经接单的请求完成；防止空闲浏览器连接导致关停一直等不到。
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = os.name != "nt"

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(30)
        return conn, addr


@contextlib.contextmanager
def bound_service(data_dir: Path, address: str, port: int, handler):
    """锁与端口先于迁移/扫描；实际就绪在初始化后由 serve() 发布。"""
    with instance_lock(data_dir, service=True):
        with ManagedHTTPServer((address, port), handler, bind_and_activate=False) as httpd:
            httpd.server_bind()
            state_file = data_dir / STATE_NAME
            pid_file = data_dir / "server.pid"
            stop_file = data_dir / "server.stop"
            httpd.gw_state = {"service": "gw-workbench", "pid": os.getpid(),
                              "port": httpd.server_port, "instance": uuid.uuid4().hex,
                              "phase": "starting"}
            httpd.gw_stopping = False
            def request_stop(_signum, _frame):
                httpd.gw_stopping = True
            signals = {}
            try:
                if threading.current_thread() is threading.main_thread():
                    for sig in (signal.SIGTERM, signal.SIGINT):
                        signals[sig] = signal.signal(sig, request_stop)
                stop_file.unlink(missing_ok=True)
                _write(pid_file, str(os.getpid()))
                _write(state_file, json.dumps(httpd.gw_state))
                yield httpd
            finally:
                try:
                    httpd.server_close()
                finally:
                    for sig, previous in signals.items():
                        signal.signal(sig, previous)
                    for path in (state_file, pid_file, stop_file):
                        path.unlink(missing_ok=True)


def stop_requested(httpd, data_dir: Path) -> bool:
    if httpd.gw_stopping:
        return True
    try:
        return (data_dir / "server.stop").read_text(encoding="utf-8").strip() == httpd.gw_state["instance"]
    except (OSError, ValueError):
        return False


def serve(httpd, data_dir: Path, on_ready) -> None:
    if stop_requested(httpd, data_dir):
        return
    httpd.server_activate()
    httpd.timeout = 0.25
    httpd.gw_state["phase"] = "ready"
    _write(data_dir / STATE_NAME, json.dumps(httpd.gw_state))
    try:
        on_ready()
        while not stop_requested(httpd, data_dir):
            httpd.handle_request()
    finally:
        httpd.gw_state["phase"] = "stopping"
        _write(data_dir / STATE_NAME, json.dumps(httpd.gw_state))


def _stop() -> int:
    info = _active()
    if not info:
        print("没有运行中的工作台（不会根据陈旧 PID 终止其他进程）。")
        return 0
    # 用本次实例标记请求退出，而非向可能被复用的 PID 发送信号。
    _write(DATA_DIR / "server.stop", info["instance"])
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        current = _active()
        if not current or current["instance"] != info["instance"]:
            print("工作台已停止。")
            return 0
        time.sleep(0.2)
    print("工作台仍在完成操作，未强制终止。请稍后运行 --status 确认。", file=sys.stderr)
    return 2


class _TrayLaunch:
    def __init__(self, timeout):
        self.identifier = uuid.uuid4().hex
        self.deadline = time.monotonic() + timeout
        self.receipt = threading.Event()
        self.complete = threading.Event()
        self.proc = None
        self.toolkit = ""
        self.result = None
        self.stderr_tail = bytearray()
        self.stderr_lock = threading.Lock()

    def drain_stderr(self, stream):
        if stream is None:
            return
        try:
            with stream:
                read = getattr(stream, "read1", stream.read)
                while True:
                    chunk = read(4096)
                    if not chunk:
                        break
                    with self.stderr_lock:
                        self.stderr_tail.extend(chunk)
                        del self.stderr_tail[:-8192]
        except (OSError, ValueError):
            pass

    def diagnostic(self):
        with self.stderr_lock:
            return bytes(self.stderr_tail).decode("utf-8", errors="replace").strip()[-600:]


def _stop_optional_child(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=0.75)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=0.75)
        except (OSError, subprocess.TimeoutExpired):
            threading.Thread(target=proc.wait, daemon=True, name="gw-child-reaper").start()
    except OSError:
        pass


class TrayLauncher:
    """One locally spawned, live native helper per staging session/workspace."""
    def __init__(self, timeout=9.0, settle=0.15):
        self.timeout = timeout
        self.settle = settle
        self._lock = threading.Lock()
        self._slots = {}

    @staticmethod
    def _failure(status, error):
        return status, {"ok": False, "ready": False, "error": error}

    def acknowledge(self, key, launch_id, pid, toolkit):
        if not isinstance(launch_id, str) or type(pid) is not int or pid <= 0 or toolkit not in ("gtk3", "pyqt5"):
            return 400
        with self._lock:
            slot = self._slots.get(key)
            if slot is None or slot.identifier != launch_id or slot.proc is None:
                return 409
            if slot.proc.pid != pid or slot.proc.poll() is not None:
                return 409
            if slot.complete.is_set():
                return 200 if slot.result and slot.result[0] == 200 else 409
            if time.monotonic() > slot.deadline:
                return 409
            slot.toolkit = toolkit
            slot.receipt.set()
            return 200

    def launch(self, key, command, is_active=lambda: True):
        if not is_active():
            return self._failure(410, "原暂存会话已关闭，请重新打开暂存处")
        with self._lock:
            slot = self._slots.get(key)
            if slot and slot.complete.is_set():
                if slot.proc and slot.proc.poll() is None:
                    if slot.result and slot.result[0] == 200:
                        return 200, dict(slot.result[1], already_running=True)
                    return self._failure(503, "上一次原生窗口还在退出，请稍后重试")
                del self._slots[key]
                slot = None
            owner = slot is None
            if owner:
                slot = self._slots[key] = _TrayLaunch(self.timeout)

        if not owner:
            if not slot.complete.wait(timeout=self.timeout + 2.15):
                return self._failure(504, "原生窗口尚未确认就绪；可继续使用网页暂存")
            if slot.result[0] == 200 and (not is_active() or slot.proc.poll() is not None):
                return self._failure(503, "原生窗口已退出或其暂存会话已关闭，请重试")
            return slot.result

        result = self._failure(500, "未能启动本机原生窗口，请使用网页暂存")
        try:
            # Hold only our launcher lock while attaching the Popen handle. A very
            # early child callback cannot check a half-initialized PID.
            with self._lock:
                slot.proc = subprocess.Popen(
                    [*command, "--launch-id", slot.identifier],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, start_new_session=True,
                )
            proc = slot.proc
            drainer = threading.Thread(target=slot.drain_stderr, args=(proc.stderr,), daemon=True, name="tray-stderr-drain")
            drainer.start()
            deadline = slot.deadline
            ready_at = None
            while True:
                rc = proc.poll()
                if rc is not None:
                    drainer.join(timeout=0.2)
                    detail = slot.diagnostic()
                    message = f"原生窗口在确认启动前退出（退出码 {rc}）"
                    result = self._failure(500, message + ("：" + detail if detail else "，可重试或继续使用网页暂存"))
                    break
                if not is_active():
                    result = self._failure(410, "原暂存会话已关闭，已取消打开原生窗口")
                    break
                now = time.monotonic()
                if slot.receipt.is_set():
                    if ready_at is None:
                        ready_at = now
                    if now >= ready_at + self.settle and proc.poll() is None:
                        result = 200, {"ok": True, "ready": True, "toolkit": slot.toolkit}
                        break
                    time.sleep(min(0.05, self.settle))
                elif now >= deadline:
                    result = self._failure(504, "原生窗口未在限时内就绪，已取消本次启动；可重试或继续使用网页暂存")
                    break
                else:
                    slot.receipt.wait(timeout=min(0.10, deadline - now))
        except OSError as exc:
            result = self._failure(500, "启动原生窗口失败：" + str(exc))
        finally:
            if result[0] != 200:
                _stop_optional_child(slot.proc)
            with self._lock:
                slot.result = result
                if result[0] != 200 and (slot.proc is None or slot.proc.poll() is not None) and self._slots.get(key) is slot:
                    del self._slots[key]
                slot.complete.set()
            if slot.proc is not None and (result[0] == 200 or slot.proc.poll() is None):
                threading.Thread(target=self._reap, args=(key, slot), daemon=True, name="tray-reaper").start()
        return result

    def _reap(self, key, slot):
        try:
            slot.proc.wait()
        finally:
            with self._lock:
                if self._slots.get(key) is slot:
                    del self._slots[key]


def _open_desktop_log(data_dir: Path, max_bytes: int = 1024 * 1024):
    """One retained generation. The detached shell keeps its own inherited FD."""
    try:
        with _lock(data_dir / "desktop-shell-log.lock"):
            log = data_dir / "desktop_shell.log"
            try:
                if log.stat().st_size >= max_bytes:
                    log.replace(log.with_name("desktop_shell.log.1"))
            except OSError:
                pass
            return log.open("ab")
    except (OSError, InstanceBusy):
        return None


def _wait_desktop_ready(proc, ready_file: Path, timeout: float = 18.0) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if proc.poll() is not None:
            return False
        try:
            receipt = json.loads(ready_file.read_text(encoding="utf-8"))
            if receipt.get("ready") is True and receipt.get("pid") == proc.pid:
                if timeout > 0:
                    time.sleep(0.12)
                return proc.poll() is None
        except (FileNotFoundError, PermissionError, ValueError, AttributeError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.075)


def _open_desktop(port: int) -> bool:
    shell_py = BASE_DIR / "gw_desktop.py"
    if not shell_py.is_file():
        return False
    timeout = 18.0
    try:
        raw_t = os.environ.get("GW_DESKTOP_TIMEOUT", "").strip()
        if raw_t:
            timeout = max(3.0, min(60.0, float(raw_t)))
    except ValueError:
        pass
    log_handle = _open_desktop_log(DATA_DIR)
    with tempfile.TemporaryDirectory(prefix="gw-desktop-ready-") as directory:
        ready = Path(directory) / "ready.json"
        try:
            proc = subprocess.Popen(
                [sys.executable, str(shell_py), "--port", str(port), "--ready-file", str(ready)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=log_handle if log_handle is not None else subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            return False
        finally:
            if log_handle is not None:
                try:
                    log_handle.close()
                except OSError:
                    pass
        if _wait_desktop_ready(proc, ready, timeout=timeout):
            threading.Thread(target=proc.wait, daemon=True, name="gw-desktop-reaper").start()
            return True
        _stop_optional_child(proc)
        return False


def _open(port: int, prefer_app: bool = False):
    url = f"http://127.0.0.1:{port}"
    if prefer_app and sys.platform != "win32":
        print("正在打开麒麟桌面窗口；若未就绪，会自动切换到浏览器。", flush=True)
        if _open_desktop(port):
            return
        print("桌面窗口未报告就绪，已改用浏览器。诊断记录：data/desktop_shell.log", file=sys.stderr)
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print("请手动打开：" + url, file=sys.stderr)


def _wait(port: int, child=None, open_page=False, owner_pid=None) -> int:
    deadline = time.monotonic() + (180 if open_page else 45)
    last = time.monotonic()
    while time.monotonic() < deadline:
        if child is not None and child.poll() is not None:
            raise RuntimeError("工作台启动失败，请查看 data/server.log（检查端口或运行环境）")
        info = _state()
        if (info and (owner_pid is None or info["pid"] == owner_pid)
                and (child is None or info["pid"] == child.pid) and _ready(info)):
            print(f"工作台已就绪 (PID: {info['pid']})，本机地址：http://127.0.0.1:{info['port']}")
            if open_page:
                _open(info["port"], prefer_app=os.environ.get("GW_PREFER_APP") == "1")
            return 0
        if time.monotonic() - last >= 5:
            print(f"正在初始化工作台（端口 {port}），等待索引和服务就绪…", flush=True)
            last = time.monotonic()
        time.sleep(0.2)
    print("尚未确认服务就绪。请用 --status 检查；若进程仍在运行，请勿重复启动。", file=sys.stderr)
    return 2


def _launch(port: int, open_page: bool, windows: bool) -> int:
    existing = _active()
    if existing:
        if existing["port"] != port:
            raise RuntimeError(f"工作台实例使用端口 {existing['port']}，切换到 {port} 前请先停止它。")
        if existing.get("phase") == "stopping":
            raise RuntimeError("工作台正在停止，请稍后重试。")
        return _wait(port, open_page=open_page, owner_pid=existing["pid"])
    if windows:
        import server
        worker = threading.Thread(target=_wait, args=(port, None, True, os.getpid()), daemon=True)
        worker.start()
        server.run_server(port)
        return 0
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log = DATA_DIR / "server.log"
    if log.exists() and log.stat().st_size >= 10 * 1024 * 1024:
        log.replace(log.with_suffix(".log.1"))
    with log.open("ab") as output:
        child = subprocess.Popen([sys.executable, "-u", str(BASE_DIR / "server.py"), str(port)],
                                 cwd=str(BASE_DIR), stdin=subprocess.DEVNULL, stdout=output,
                                 stderr=subprocess.STDOUT, start_new_session=True)
    return _wait(port, child, open_page)


def _desktop_arg(value: str) -> str:
    # Desktop Entry 的反斜杠先按字符串转义一次，再按 Exec 的双引号规则解析。
    if any(c in value for c in "\r\n"):
        raise ValueError("桌面启动路径不能包含换行")
    escaped = "".join(("\\" + c) if c in ('"', '\\', '$', '`') else c for c in value)
    return '"' + escaped.replace("\\", "\\\\").replace("%", "%%") + '"'


def _desktop(port: int) -> None:
    home = Path.home()
    path = home / ("桌面" if (home / "桌面").is_dir() else "Desktop")
    user_dirs = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "user-dirs.dirs"
    if user_dirs.is_file():
        for line in user_dirs.read_text(encoding="utf-8").splitlines():
            if line.startswith('XDG_DESKTOP_DIR="') and line.endswith('"'):
                candidate = Path(line.split('"', 1)[1][:-1].replace("$HOME", str(home)))
                if candidate.is_absolute() and candidate != home:
                    path = candidate
    path.mkdir(parents=True, exist_ok=True)
    shortcut = path / "公文与材料智能工作台.desktop"
    launcher = _desktop_arg(str(BASE_DIR / "start.sh"))
    shortcut.write_text(
        "[Desktop Entry]\nType=Application\nName=公文与材料智能工作台\n"
        f"Exec=/usr/bin/env GW_PORT={port} bash {launcher} --app\n"
        "Icon=folder-documents\nTerminal=false\nCategories=Office;\n",
        encoding="utf-8")
    shortcut.chmod(0o755)
    print("已生成桌面快捷方式：" + str(shortcut))


def main() -> int:
    parser = argparse.ArgumentParser(description="公文与材料智能工作台（默认前台运行）")
    modes = parser.add_mutually_exclusive_group()
    for opt, desc in [("bg", "后台启动，等待本实例就绪"), ("stop", "等待工作台安全停止"),
                      ("status", "查看本实例状态"), ("desktop", "生成麒麟桌面快捷方式"),
                      ("open", "后台启动并自动打开浏览器"), ("app", "后台启动并用麒麟桌面窗口打开（支持文件行原生拖放）"), ("windows", "Windows 前台启动并打开浏览器")]:
        modes.add_argument("--" + opt, action="store_true", help=desc)
    args = parser.parse_args()
    if args.stop:
        return _stop()
    if args.status:
        info = _active()
        if not info:
            print("未运行")
            return 1
        if _ready(info):
            print(f"已就绪 (PID: {info['pid']})，本机地址：http://127.0.0.1:{info['port']}")
            return 0
        phase = {"starting": "正在初始化", "stopping": "正在停止"}.get(info.get("phase"), "响应异常")
        print(f"{phase} (PID: {info['pid']})")
        return 2
    if sys.version_info < (3, 8) or sqlite3.sqlite_version_info < (3, 24, 0):
        raise RuntimeError("需要 Python 3.8+，并且其 sqlite3 模块使用 SQLite 3.24.0+。")
    port = resolve_port(DATA_DIR)
    if args.desktop:
        _desktop(port)
        return 0
    if args.bg or args.open or args.app or args.windows:
        if args.app:
            os.environ["GW_PREFER_APP"] = "1"
        return _launch(port, args.open or args.app or args.windows, args.windows)
    import server
    server.run_server(port)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError) as exc:
        print("工作台：" + str(exc), file=sys.stderr)
        sys.exit(1)
