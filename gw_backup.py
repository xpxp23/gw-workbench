#!/usr/bin/env python3
"""Offline, verified and non-overwriting GW-Workbench backup and restore."""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

FORMAT = 1
MANIFEST = "gw-backup-manifest.json"
DB = "workbench.db"
PRINT_DB = "print_jobs.sqlite3"
CONFIG = "config.json"
MARKER = ".gw-workspace-id"
HISTORY = "text-history"


def _open_readonly(db):
    if db.is_symlink() or not db.is_file():
        raise ValueError("找不到普通 SQLite 数据库文件")
    return sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)


def _snapshot_sqlite(origin, destination):
    # 只在实例锁内执行。SQLite 自己合并已提交 WAL，不直接复制活数据库文件。
    with closing(_open_readonly(origin)) as original, closing(sqlite3.connect(str(destination))) as copy:
        original.backup(copy, pages=128)
        copy.execute("PRAGMA journal_mode=DELETE")
    os.chmod(destination, 0o600)


def _check_print_db(db):
    with closing(_open_readonly(db)) as conn:
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("打印回执库未通过 SQLite 完整性检查")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"batches", "jobs"} <= tables:
            raise ValueError("打印回执库缺少批次或作业记录表")


def _check_db(db, workspace):
    with closing(_open_readonly(db)) as conn:
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite 完整性检查未通过")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"tasks", "documents"} <= tables:
            raise ValueError("备份不是有效的工作台数据库，无法校验资料归属")
        ident = (conn.execute("SELECT workspace_id FROM workspace_identity WHERE singleton=1").fetchone()
                 if "workspace_identity" in tables else None)
        workspace = workspace.resolve()
        # 迁移到新位置时，工作台也会检查没有附件的业务目录。
        # 旧库可能尚未引入归档表或 folder_rel_path 列，不能据此拒绝整库备份。
        for table in ("tasks", "archives", "important_records"):
            if table not in tables:
                continue
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if "folder_rel_path" not in columns:
                continue
            for (rel,) in conn.execute(f"SELECT folder_rel_path FROM {table} WHERE folder_rel_path <> ''"):
                folder = (workspace / rel).resolve()
                if workspace not in folder.parents or not folder.is_dir():
                    raise ValueError("工作区缺少已登记的事项或资料目录，请核对挂载及目录完整性。")
        # 旧库还没有 UUID，目录存在也可能只是空挂载。对所有版本核对所引用文件。
        for (rel,) in conn.execute("SELECT rel_path FROM documents WHERE rel_path <> ''"):
            file = (workspace / rel).resolve()
            if workspace not in file.parents or not file.is_file():
                raise ValueError("工作区缺少数据库引用的资料。请核对挂载或先修复索引，再备份。")
    if ident:
        marker = workspace / MARKER
        if marker.is_symlink() or not marker.is_file() or marker.read_text(encoding="utf-8").strip() != ident[0]:
            raise ValueError("资料目录标记与数据库不一致；请先确认备份了正确的工作区")


def _digest(path, copy_to=None):
    h = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if path.is_symlink():
        raise ValueError("不能备份符号链接：" + path.name)
    with os.fdopen(os.open(path, flags), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("不能备份特殊文件：" + path.name)
        def scan(target):
            data = source.read(1024 * 1024)
            while data:
                h.update(data)
                if target is not None:
                    target.write(data)
                data = source.read(1024 * 1024)
        if copy_to is None:
            scan(None)
        else:
            with os.fdopen(os.open(copy_to, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb") as target:
                scan(target)
        after = os.fstat(source.fileno())
    end = path.lstat()
    sig = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if sig(before) != sig(after) or sig(after) != sig(end):
        raise ValueError("文件在操作期间改变，请关闭编辑器后重试：" + path.name)
    return {"bytes": before.st_size, "sha256": h.hexdigest(), "mtime_ns": before.st_mtime_ns}


def _workspace_index(source, target=None):
    if source.is_symlink() or not source.is_dir():
        raise ValueError("工作区目录不存在或不是普通目录")
    dirs, files = [], {}
    if target is not None:
        target.mkdir(mode=0o700)
    def walk_error(error):
        raise error
    for now, names, leafs in os.walk(source, followlinks=False, onerror=walk_error):
        names.sort()
        leafs.sort()
        current = Path(now)
        suffix = current.relative_to(source)
        for name in names:
            folder = current / name
            attrs = folder.lstat()
            if not stat.S_ISDIR(attrs.st_mode) or getattr(attrs, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                raise ValueError("工作区含链接目录；请先处理后再备份：" + name)
            rel = suffix / name
            dirs.append(rel.as_posix())
            if target is not None:
                (target / rel).mkdir(mode=0o700)
        for name in leafs:
            rel = suffix / name
            file = source / rel
            attrs = file.lstat()
            if not stat.S_ISREG(attrs.st_mode) or getattr(attrs, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                raise ValueError("工作区含链接或特殊文件：" + name)
            files[rel.as_posix()] = _digest(file, target / rel if target is not None else None)
    return {"directories": sorted(dirs), "files": files}


def _same_file(actual, expected):
    return (isinstance(expected, dict) and actual["bytes"] == expected.get("bytes")
            and actual["sha256"] == expected.get("sha256"))


def _same_tree(actual, expected):
    if not isinstance(expected, dict) or not isinstance(expected.get("files"), dict):
        return False
    files = expected["files"]
    # 恢复必须使用清单记录的原始时间，而不是可能被备份介质舍入的副本时间。
    # 因此校验所需字段，但不把副本 mtime 与原值做相等比较。
    if any(not isinstance(item, dict) or type(item.get("mtime_ns")) is not int for item in files.values()):
        raise ValueError("备份缺少有效的资料修改时间，无法还原。")
    return (actual["directories"] == expected.get("directories") and actual["files"].keys() == files.keys()
            and all(_same_file(item, files[name]) for name, item in actual["files"].items()))


def _restore_timestamps(workspace, tree):
    # 不要以备份介质可能舍入过的 mtime 覆盖原件时间。否则启动会把恢复视作外部改稿。
    for name, item in tree["files"].items():
        target = workspace / name
        stamp = item.get("mtime_ns")
        if type(stamp) is not int:
            raise ValueError("备份缺少资料修改时间")
        os.utime(target, ns=(target.stat().st_atime_ns, stamp))
        if abs(target.stat().st_mtime_ns - stamp) > 250_000_000:
            raise ValueError("恢复目标文件系统无法保留资料修改时间，请选用支持高精度时间的磁盘")


def _new_target(path, forbidden=()):
    path = Path(path).expanduser().absolute()
    if path.is_symlink():
        raise ValueError("目标不能是链接")
    path = path.resolve()
    for root in forbidden:
        root = Path(root).resolve()
        if path == root or root in path.parents:
            raise ValueError("目标必须位于运行数据和受管工作区以外")
    if not path.parent.is_dir():
        raise ValueError("请先创建目标的父目录")
    path.mkdir(mode=0o700, exist_ok=False)
    return path


def create(base, target):
    from gw_runtime import instance_lock
    base = Path(base).resolve()
    data = base / "data"
    if data.is_symlink() or not data.is_dir():
        raise ValueError("应用 data 目录不存在或不是普通目录")
    with instance_lock(data):
        config_path = data / CONFIG
        config_meta = _digest(config_path)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("配置不是 JSON 对象")
        ws = Path(config.get("workspace_root") or "workspace_files").expanduser()
        ws = (base / ws).resolve() if not ws.is_absolute() else ws.resolve()
        if data == ws or data in ws.parents or ws in data.parents:
            raise ValueError("运行数据目录和工作区互相重叠，无法安全备份")
        if not ws.is_dir():
            raise ValueError("配置中的工作区不可用；不要备份空挂载或错误目录")
        target = _new_target(target, (data, ws))
        try:
            dst_data = target / "data"
            dst_data.mkdir(mode=0o700)
            copied_config = _digest(config_path, dst_data / CONFIG)
            if copied_config != config_meta:
                raise ValueError("配置在备份时改变")
            _snapshot_sqlite(data / DB, dst_data / DB)
            sqlite_data = {DB: _digest(dst_data / DB)}
            receipt = data / PRINT_DB
            if receipt.exists() or receipt.is_symlink():
                _snapshot_sqlite(receipt, dst_data / PRINT_DB)
                _check_print_db(dst_data / PRINT_DB)
                sqlite_data[PRINT_DB] = _digest(dst_data / PRINT_DB)
            tree = _workspace_index(ws, target / "workspace_files")
            if _workspace_index(ws) != tree or _digest(config_path) != config_meta:
                raise ValueError("应用文件在备份期间改变，请关闭外部编辑器后重试")
            history = None
            if (data / HISTORY).exists() or (data / HISTORY).is_symlink():
                history = _workspace_index(data / HISTORY, dst_data / HISTORY)
                if _workspace_index(data / HISTORY) != history:
                    raise ValueError("修订历史在备份期间改变")
            _check_db(dst_data / DB, target / "workspace_files")
            manifest = {"format": FORMAT, "data": {CONFIG: copied_config, **sqlite_data},
                        "workspace": tree, "text_history": history}
            with os.fdopen(os.open(target / MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, sort_keys=True, indent=2)
                f.write("\n")
            return verify(target)
        except Exception:
            shutil.rmtree(target)
            raise


def verify(backup):
    backup = Path(backup).expanduser().absolute()
    readme = backup / MANIFEST
    if backup.is_symlink() or readme.is_symlink() or not readme.is_file() or readme.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("备份没有完成或清单无效")
    spec = json.loads(readme.read_text(encoding="utf-8"))
    if (not isinstance(spec, dict) or spec.get("format") != FORMAT
            or not isinstance(spec.get("data"), dict)
            or not {DB, CONFIG} <= set(spec["data"]) <= {DB, CONFIG, PRINT_DB}
            or not isinstance(spec.get("workspace"), dict)):
        raise ValueError("不支持的备份格式")
    data = backup / "data"
    history = spec.get("text_history")
    expected_data = set(spec["data"]) | ({HISTORY} if history is not None else set())
    if data.is_symlink() or not data.is_dir() or {p.name for p in data.iterdir()} != expected_data:
        raise ValueError("备份中运行数据目录与清单不一致")
    if history is not None and not _same_tree(_workspace_index(data / HISTORY), history):
        raise ValueError("备份中的修订历史与清单不一致")
    if any(not _same_file(_digest(data / name), entry) for name, entry in spec["data"].items()):
        raise ValueError("配置或数据库（含打印回执）校验不一致")
    if PRINT_DB in spec["data"]:
        _check_print_db(data / PRINT_DB)
    if not _same_tree(_workspace_index(backup / "workspace_files"), spec.get("workspace")):
        raise ValueError("工作区文件或目录与清单不一致")
    _check_db(data / DB, backup / "workspace_files")
    return spec


def restore(backup, destination):
    backup = Path(backup).expanduser().absolute()
    spec = verify(backup)
    destination = _new_target(destination, (backup,))
    try:
        dst_data = destination / "data"
        dst_data.mkdir(mode=0o700)
        source_data = backup / "data"
        for name, entry in spec["data"].items():
            if not _same_file(_digest(source_data / name, dst_data / name), entry):
                raise ValueError("备份源在复制过程中改变")
        if PRINT_DB in spec["data"]:
            _check_print_db(dst_data / PRINT_DB)
        history = spec.get("text_history")
        if history is not None:
            restored_history = dst_data / HISTORY
            if not _same_tree(_workspace_index(source_data / HISTORY, restored_history), history):
                raise ValueError("备份修订历史在复制过程中改变")
            _restore_timestamps(restored_history, history)
        restored_ws = destination / "workspace_files"
        if not _same_tree(_workspace_index(backup / "workspace_files", restored_ws), spec["workspace"]):
            raise ValueError("备份工作区在复制过程中改变")
        _restore_timestamps(restored_ws, spec["workspace"])
        _check_db(dst_data / DB, destination / "workspace_files")
        config = json.loads((dst_data / CONFIG).read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("备份的配置不是 JSON 对象")
        config["workspace_root"] = "workspace_files"
        with (dst_data / CONFIG).open("w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
            f.write("\n")
        return spec
    except Exception:
        shutil.rmtree(destination)
        raise


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="command", required=True)
    save = actions.add_parser("create", help="服务停止后，备份到一个尚不存在的目录")
    save.add_argument("destination", type=Path)
    save.add_argument("--app-dir", type=Path, default=Path(__file__).resolve().parent)
    check = actions.add_parser("verify", help="校对清单和 SQLite，无写入")
    check.add_argument("backup", type=Path)
    recovery = actions.add_parser("restore", help="先验证，再恢复到一个尚不存在的目录")
    recovery.add_argument("backup", type=Path)
    recovery.add_argument("destination", type=Path)
    args = cli.parse_args(argv)
    try:
        if args.command == "create":
            spec = create(args.app_dir, args.destination)
        elif args.command == "verify":
            spec = verify(args.backup)
        else:
            spec = restore(args.backup, args.destination)
        print("校验通过：" + str(len(spec["workspace"]["files"])) + " 个资料文件。")
        if args.command == "restore" and PRINT_DB in spec["data"]:
            print("打印回执仅供历史核对，不能代表当前打印队列或实际出纸。请核查队列后再决定是否打印。")
        return 0
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print("备份/恢复未完成：" + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
