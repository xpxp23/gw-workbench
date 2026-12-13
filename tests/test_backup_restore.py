import json
import os
import sqlite3
import sys
import types
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import gw_backup


class BackupRestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="gw-backup-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = self.root / "应用 测试"
        data = self.app / "data"
        data.mkdir(parents=True)
        self.workspace = self.app / "自定义目录"
        self.workspace.mkdir()
        (self.workspace / "空目录").mkdir()
        self.source = self.workspace / "资料.txt"
        self.source.write_bytes("合成资料\r\n".encode("utf-8"))
        os.utime(self.source, ns=(1670000000123456789,1670000000123456789))
        (self.workspace / ".gw-workspace-id").write_text("sample-id\n", encoding="utf-8")
        (data / "config.json").write_text(json.dumps({"workspace_root":str(self.workspace), "ai_api_key":""}), encoding="utf-8")
        self.db = sqlite3.connect(str(data / "workbench.db"))
        self.addCleanup(self.db.close)
        self.db.executescript("""PRAGMA journal_mode=WAL;
            CREATE TABLE tasks(id INTEGER PRIMARY KEY);
            CREATE TABLE documents(id INTEGER PRIMARY KEY, rel_path TEXT);
            INSERT INTO documents VALUES (1,'资料.txt');
            CREATE TABLE workspace_identity(singleton INTEGER PRIMARY KEY, workspace_id TEXT NOT NULL);
            INSERT INTO workspace_identity VALUES(1,'sample-id');""")
        self.db.commit()
        self.locks = []
        @contextmanager
        def instance_lock(path):
            self.locks.append(path)
            yield
        self.patcher = patch.dict(sys.modules, {"gw_runtime":types.SimpleNamespace(instance_lock=instance_lock)})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_wal_backup_verifies_and_restores_to_new_directory(self):
        backup = self.root / "备份"
        old = self.app / "data" / "text-history" / "test-previous-version"
        old.parent.mkdir()
        old.write_bytes(b"prior revision")
        self.assertIn("资料.txt", gw_backup.create(self.app, backup)["workspace"]["files"])
        self.assertEqual(self.locks, [self.app / "data"])
        restore = self.root / "还原"
        gw_backup.restore(backup, restore)
        self.assertEqual((restore / "workspace_files" / "资料.txt").read_bytes(), self.source.read_bytes())
        self.assertEqual((restore / "data" / "text-history" / old.name).read_bytes(), b"prior revision")
        self.assertTrue((restore / "workspace_files" / "空目录").is_dir())
        recovered = restore / "workspace_files" / "资料.txt"
        self.assertLessEqual(abs(recovered.stat().st_mtime_ns - self.source.stat().st_mtime_ns), 1000)
        self.assertEqual(json.loads((restore / "data" / "config.json").read_text(encoding="utf-8"))["workspace_root"], "workspace_files")
        with closing(sqlite3.connect(str(restore / "data" / "workbench.db"))) as conn:
            self.assertEqual(conn.execute("SELECT id FROM documents").fetchone(), (1,))
        with self.assertRaises(FileExistsError):
            gw_backup.restore(backup, restore)

    def test_tampering_and_inside_workspace_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "以外"):
            gw_backup.create(self.app, self.workspace / "不应创建")
        backup = self.root / "backup"
        gw_backup.create(self.app, backup)
        (backup / "workspace_files" / "资料.txt").write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "清单"):
            gw_backup.restore(backup, self.root / "restore")
        self.assertFalse((self.root / "restore").exists())

    def test_restored_live_db_reconnects_with_the_same_workspace_identity(self):
        import server
        app = self.root / "living-app"
        (app / "data").mkdir(parents=True)
        ws = app / "workspace_files"
        def scoped(app):
            data=app / "data"
            return patch.multiple(server, BASE_DIR=app, DATA_DIR=data, DB_PATH=data / "workbench.db",
                                  CONFIG_PATH=data / "config.json", _CONFIG_CACHE=(0.0,None), _WORKSPACE_BINDING=None)
        with scoped(app):
            server.save_config({**server.DEFAULT_CONFIG,"workspace_root":"workspace_files",
                                "ai_api_base":"","ai_api_key":""})
            server.init_db()
            binding=(ws / ".gw-workspace-id").read_text(encoding="utf-8")
            record=server.create_task_record({"title":"合成备份任务","auto_ai":False})
        backup=self.root / "snapshot"
        restored=self.root / "restored-app"
        gw_backup.create(app, backup)
        gw_backup.restore(backup, restored)
        with scoped(restored):
            server.init_db()
            self.assertEqual(server.get_workspace_root(),(restored / "workspace_files").resolve())
            self.assertEqual((server.get_workspace_root() / ".gw-workspace-id").read_text(encoding="utf-8"), binding)
            with server.db_conn() as conn:
                self.assertEqual(conn.execute("SELECT title FROM tasks WHERE id=?", (record["id"],)).fetchone()[0],
                                 "合成备份任务")

    def test_real_service_lock_blocks_backup_but_releases_on_stop(self):
        self.patcher.stop()
        from gw_runtime import InstanceBusy, instance_lock
        target = self.root / "actual-backup"
        with instance_lock(self.app / "data", service=True):
            with self.assertRaises(InstanceBusy):
                gw_backup.create(self.app, target)
        self.assertFalse(target.exists())
        gw_backup.create(self.app, target)
        self.assertTrue(gw_backup.verify(target)["workspace"]["files"])

    def test_legacy_database_cannot_be_backed_up_with_missing_assets(self):
        self.db.execute("DROP TABLE workspace_identity")
        self.db.commit()
        self.source.unlink()
        target = self.root / "missing-backup"
        with self.assertRaisesRegex(ValueError, "缺少"):
            gw_backup.create(self.app, target)
        self.assertFalse(target.exists())

    def test_bound_workspace_and_process_lock_must_agree(self):
        target = self.root / "backup"
        (self.workspace / ".gw-workspace-id").write_text("unrelated", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不一致"):
            gw_backup.create(self.app, target)
        self.assertFalse(target.exists())
        @contextmanager
        def blocked(_):
            raise RuntimeError("服务仍在运行")
            yield
        with patch.dict(sys.modules, {"gw_runtime":types.SimpleNamespace(instance_lock=blocked)}):
            with self.assertRaisesRegex(RuntimeError,"仍在运行"):
                gw_backup.create(self.app, target)
        self.assertFalse(target.exists())
