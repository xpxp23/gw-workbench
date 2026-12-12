"""交付回归：只把代码复制进临时目录，不导入、打开或启动原安装目录的数据。"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = Path(sandbox.name)
        self.app = self.home / "中文 工作台 'one' & 30%"
        self.app.mkdir()
        for source in [*ROOT.glob("*.py"), ROOT / "VERSION", ROOT / "start.sh", ROOT / "start.bat"]:
            shutil.copy(source, self.app)
        (self.app / "static").mkdir()
        shutil.copy(ROOT / "static" / "index.html", self.app / "static")
        self.env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home),
                    "XDG_CONFIG_HOME": str(self.home / ".config"), "GW_LOCAL_ONLY": "1",
                    "PYTHONUTF8": "1", "PYTHONNOUSERSITE": "1",
                    "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")}
        for key in ("GW_PORT", "PORT", "PYTHONPATH", "PYTHONHOME"):
            self.env.pop(key, None)

    def invoke(self, *args, expected=0):
        result = subprocess.run(args, cwd=self.app, env=self.env, capture_output=True,
                                text=True, encoding="utf-8", timeout=45)
        self.assertEqual(result.returncode, expected, (result.stdout, result.stderr))
        return result.stdout

    def probe(self, code):
        return self.invoke(sys.executable, "-c", textwrap.dedent(code))

    def test_entrypoints_and_configured_port(self):
        self.assertIn("mcp", self.invoke(sys.executable, "wb.py", "--help"))
        self.probe("""
            import sys, gw_parser, gw_runtime, server
            from pathlib import Path
            assert Path(gw_parser.__file__).name == "gw_parser.py"
            assert server.VERSION == Path("VERSION").read_text().strip()
            assert gw_runtime.resolve_port(Path("data")) == 8090
            Path("data").mkdir(exist_ok=True)
            Path("data/config.json").write_text('{"port": 9166}')
            assert gw_runtime.resolve_port(Path("data")) == 9166
            for value in ("0", "bad", "65536"):
                try: gw_runtime.resolve_port(Path("data"), value)
                except ValueError: pass
                else: raise AssertionError("invalid port accepted")
            server.init_db()
            server.sync_filesystem(force=True)
        """)

    def test_missing_columns_upgrade_twice_without_losing_rows(self):
        self.probe("""
            import server as gw
            gw.init_db()
            with gw.db_conn() as c:
                for table, column in [("tasks", "recurring_id INTEGER DEFAULT NULL,"),
                                      ("documents", "archive_id INTEGER DEFAULT NULL,")]:
                    ddl = c.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
                    assert column in ddl
                    ddl = ddl.replace(column, "")
                    if table == "documents":
                        ddl = ddl.replace("FOREIGN KEY(archive_id) REFERENCES archives(id) ON DELETE SET NULL,", "")
                    c.execute("DROP TABLE " + table)
                    c.execute(ddl)
                c.execute("INSERT INTO tasks(title,created_at,updated_at) VALUES ('合成事项','a','b')")
                c.execute("INSERT INTO documents(task_id,filename,rel_path,created_at,updated_at) "
                          "VALUES (1, '文件.txt', '合成/文件.txt', 'a','b')")
                c.commit()
            gw.init_db()
            gw.init_db()
            with gw.db_conn() as c:
                assert tuple(c.execute("SELECT title, recurring_id FROM tasks").fetchone()) == ("合成事项", None)
                assert tuple(c.execute("SELECT task_id, archive_id FROM documents").fetchone()) == (1, None)
                assert c.execute("SELECT 1 FROM sqlite_master WHERE name='idx_tasks_recurring'").fetchone()
                assert not c.execute("PRAGMA foreign_key_check").fetchall()
                assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        """)

    def test_failed_schema_upgrade_rolls_back(self):
        self.probe("""
            import sqlite3, server as gw
            # 人工构造缺少核心列的旧表，验证建索引失败不会留下半套字段。
            with gw.db_conn() as c:
                c.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY,title TEXT)")
                c.execute("INSERT INTO tasks(title) VALUES ('原任务')")
                c.commit()
            try: gw.init_db()
            except sqlite3.OperationalError: pass
            else: raise AssertionError("incomplete schema accepted")
            with gw.db_conn() as c:
                assert [r[1] for r in c.execute("PRAGMA table_info(tasks)")] == ["id", "title"]
                assert c.execute("SELECT title FROM tasks").fetchone()[0] == "原任务"
        """)

    def test_utf8_name_limits_and_duplicate_resolution(self):
        self.probe("""
            import server as gw, wb
            from pathlib import Path
            d = Path("temp")
            d.mkdir()
            source = d / "source"
            source.write_bytes(b"different")
            for title in ("稿"*85, "稿"*74+"📝"*7+".txt", "📝"*85+".docx", "CON.txt"):
                a = gw.resolve_unique_dest_path(d, title)
                a.write_bytes(b"first")
                b = gw.resolve_unique_dest_path(d, title)
                assert len(a.name.encode()) <= 255 and len(b.name.encode()) <= 255
                assert b.stem.endswith("_2") and b.suffix == Path(title).suffix
                assert b == wb._resolve_unique_dest_path_stream(d, title, source)
                assert a == gw.resolve_unique_dest_path(d, title, b"first")
                b.write_bytes(b"second")
                assert a.read_bytes() == b"first"
        """)

    def test_exclusive_maintenance_and_shared_cli(self):
        self.probe("""
            from gw_runtime import DATA_DIR, cli_lock, instance_lock, InstanceBusy
            with cli_lock(DATA_DIR):
                with instance_lock(DATA_DIR, service=True):
                    pass
                try:
                    with instance_lock(DATA_DIR): pass
                except InstanceBusy: pass
                else: raise AssertionError("backup must wait for CLI")
            with instance_lock(DATA_DIR):
                for lock in [cli_lock(DATA_DIR), instance_lock(DATA_DIR, service=True)]:
                    try:
                        with lock: pass
                    except InstanceBusy: pass
                    else: raise AssertionError("maintenance must exclude writers")
        """)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Linux launcher")
    def test_background_occupied_port_reuse_status_and_stop(self):
        shell = ("bash", "start.sh")
        data = self.app / "data"
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            self.env["GW_PORT"] = str(busy.getsockname()[1])
            self.invoke(*shell, "--bg", expected=1)
            self.assertFalse((data / "workbench.db").exists())
            self.assertFalse((data / "config.json").exists())
        try:
            self.assertIn("已就绪", self.invoke(*shell, "--bg"))
            info = json.loads((data / "server.state.json").read_text(encoding="utf-8"))
            self.assertIn("已就绪", self.invoke(*shell, "--status"))
            self.assertIn(str(info["pid"]), self.invoke(*shell, "--bg"))
            self.assertIn("ok", self.invoke(sys.executable, "wb.py", "list"))
            self.assertEqual(info, json.loads((data / "server.state.json").read_text(encoding="utf-8")))
        finally:
            self.invoke(*shell, "--stop")
        self.assertFalse((data / "server.pid").exists())
        self.assertFalse((data / "server.state.json").exists())
        self.invoke(*shell, "--status", expected=1)
        # 只有过期 PID，不得误杀无关的本测试进程或声称它是工作台。
        (data / "server.pid").write_text(str(os.getpid()))
        self.invoke(*shell, "--stop")
        self.invoke(*shell, "--status", expected=1)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Linux launcher")
    def test_foreground_sigterm_waits_for_exit(self):
        with socket.socket() as tmp:
            tmp.bind(("127.0.0.1", 0))
            self.env["GW_PORT"] = str(tmp.getsockname()[1])
        p = subprocess.Popen(["bash", "start.sh"], cwd=self.app, env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            state = self.app / "data" / "server.state.json"
            for _ in range(160):
                if state.is_file() and json.loads(state.read_text()).get("phase") == "ready":
                    break
                if p.poll() is not None:
                    self.fail(p.communicate()[0].decode())
                time.sleep(.05)
            self.assertTrue(state.is_file())
            self.assertEqual(json.loads(state.read_text())["phase"], "ready")
            p.terminate()
            out = p.communicate(timeout=10)[0].decode()
            self.assertEqual(p.returncode, 0, out)
            self.assertFalse(state.exists())
        finally:
            if p.poll() is None:
                p.terminate()
                p.communicate(timeout=10)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Linux desktop")
    def test_xdg_launcher(self):
        config = self.home / ".config"
        config.mkdir()
        (config / "user-dirs.dirs").write_text('XDG_DESKTOP_DIR="$HOME/我的桌面"\n', encoding="utf-8")
        self.invoke("bash", "start.sh", "--desktop")
        target, = (self.home / "我的桌面").glob("*.desktop")
        entry = target.read_text(encoding="utf-8")
        self.assertIn(" --open", entry)
        self.assertNotIn("bash -c", entry)
        self.assertTrue(os.access(target, os.X_OK))
        if shutil.which("desktop-file-validate"):
            self.invoke("desktop-file-validate", str(target))


if __name__ == "__main__":
    unittest.main()
