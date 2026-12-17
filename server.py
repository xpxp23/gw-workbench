#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公文与材料智能工作台 (GW-Workbench v3.3.0) 核心服务端
专为银河麒麟 Kylin V10 (海光 3350) 与局域网跨平台协同设计
v3.0.0 架构升级与全量缺陷清零特性：
1. 四维政务知识资产模型：
   - 📋 工作台待办 (tasks)
   - 📦 资料存档 (archives：按标题/次聚合会议记录、培训课件、下沉照片、录音等多媒体归档包)
   - 📌 重要事项记录 (important_records：左树右读零跳转直读知识库，如高密汛情基本情况、地震应急预案，支持文本+Word/PDF/Excel内嵌直读)
   - 🗂️ 公文与材料库 (documents) + 🔁 周期性工作派生 + 📊 台账导出与总结
2. 修复 12 处深层逻辑与性能缺陷：
   - 修复 FTS5 混合词检索丢弃数字前缀（如 11.17）及 IN (...) 999 变量上限问题，AI 检索全面接入 FTS5 预筛
   - 修复 00_事项要求与进展.md 本地删空最后一条细项不生效及标题/期限未反向同步问题
   - 修复周期性规则并发重复派生问题（全程 RLock 原子锁保护）
   - 修复路径前缀穿越漏洞（统一使用 _is_safe_subpath 校验）与转待办文件冗余问题
   - 新增 /api/media/<doc_id> 支持 HTTP Range (206 Partial Content) 音视频拖动播放与 PDF/高清图片流式直读
"""

import base64
import contextlib
import errno
import csv
from email.parser import BytesParser
from email.policy import default as email_default_policy
import gzip
import hashlib
import heapq
import hmac
import io
import logging
from collections import defaultdict
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import urllib.parse
import zipfile
from datetime import datetime, date, timedelta
from http import cookies

import workbench_agent
import workbench_lookup
import workbench_progress
import workbench_reports as reports
import task_batch_undo
from gw_downloads import RangeNotSatisfiable, ZipNames, byte_range
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Any, List, NamedTuple, Optional, Set, Tuple

import gw_runtime
from gw_parser import (
    extract_document_text,
    extract_structured_preview,
    IMAGE_EXTS,
    AUDIO_EXTS,
    VIDEO_EXTS,
)
from ai_engine import (
    parse_incoming_content,
    extract_search_keywords,
    synthesize_ai_search_answer,
    call_openai_compatible_api,
    infer_doc_role,
    match_best_category,
    extract_reference_terms,
)
from gw_formatter import build_gb9704_docx
import gw_text_editor as text_editor
from memory_store import (
    MIRROR_FILENAME as MEMORY_MIRROR_FILENAME,
    approve_memory,
    build_memory_brief,
    delete_memory,
    get_active_memory_prompt,
    get_redhead_profiles,
    get_memory_revision,
    init_memory_tables,
    list_memories,
    search_memories,
    toggle_memory,
    upsert_memory,
)
from digest_service import build_tasks_digest
from schedule_store import (
    init_schedule_tables,
    normalize_task_deadline,
    schedule_overview,
    list_schedules,
    get_schedule,
    create_schedule,
    update_schedule,
    delete_schedule,
    restore_schedule,
    duplicate_schedule,
    maybe_auto_create_schedule_for_task,
    sync_schedules_on_task_status_change,
    cleanup_schedules_on_task_delete,
    build_schedule_digest,
)

VERSION = (Path(__file__).resolve().parent / "VERSION").read_text(encoding="utf-8").strip() if (Path(__file__).resolve().parent / "VERSION").exists() else "未标记"
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "workbench.db"
CONFIG_PATH = DATA_DIR / "config.json"
STATIC_DIR = BASE_DIR / "static"

ARCHIVE_ROOT_DIRNAME = "资料存档"
RECORD_ROOT_DIRNAME = "重要事项记录"
RESERVED_TOP_DIRS = {ARCHIVE_ROOT_DIRNAME, RECORD_ROOT_DIRNAME}

DEFAULT_CATEGORIES = [
    "01_需反馈意见",
    "02_省及潍坊来文",
    "03_高密部门来文",
    "04_协助潍坊工作",
    "05_会议培训通知",
    "06_督查考核整改",
]

# 待办默认归入的分类（仅用于兼容常量引用，实际运行动态取现有首个目录或未分类）
DEFAULT_TASK_CATEGORY = "02_省及潍坊来文"
# 独立上传文件默认归入的分类（不再强制创建 90_历史资料）
DEFAULT_LIBRARY_CATEGORY = "未分类"
# 保留常量兼容旧调用，4.2.0 起不再按前缀隐藏分类
LIBRARY_ONLY_PREFIX = ""

QUICK_ARCHIVE_CATEGORY = "随手存"
DEFAULT_ARCHIVE_CATEGORIES = [
    "01_会议记录",
    "02_培训课件",
    "03_下沉督导照片",
    "04_应急演练档案",
    "05_宣传与专项资料",
]

DEFAULT_RECORD_CATEGORIES = [
    "01_汛情与防灾底数",
    "02_突发事件应急预案",
    "03_重点行业企业底数",
    "04_指挥体系与通讯录",
    "05_政策法规与标准",
]

DEFAULT_CONFIG = {
    "port": 8090,
    "view_password": "123456",
    "edit_password": "8888",
    "agent_token": "gw-local-agent-token",
    "workspace_root": "workspace_files",
    "default_org_name": "县应急管理局",
    "prefix_archived_folder": False,
    "ai_api_base": "",
    "ai_api_key": "",
    "ai_model": "deepseek-chat",
    "xkl_gw_cli": "",
    "fts_version": 4,  # 兼容旧配置读取；真实索引版本以 workbench_state 为准
    "lan_notice": "📌 欢迎访问科室公文与材料智能工作台！现已支持【📦 资料存档】与【📌 重要事项记录】直读速查。",
    # IP 白名单：一行一条，支持 `172.19.51.*` 通配、`172.19.51.0/24` CIDR、`172.19.51.69` 单 IP。
    # 留空 = 不限制（仅靠密码保护）。127.0.0.1 与 ::1 永远放行，不受此限制。
    "ip_whitelist": "172.19.51.*",
    # 被白名单拦截时是否直接断开 TCP 连接（不回任何 HTTP 响应）
    "ip_block_mode": "drop",
    # 是否允许灌入示例数据。仅当 seed_demo_done 为 false 且此项为 true 时才会灌一次，
    # 灌完立刻把 seed_demo_done 置 true —— 用户删光后不会再次出现。
    "demo_data_enabled": False,
    "seed_demo_done": True,
}

logger = logging.getLogger("gw_workbench.server")
DB_LOCK = threading.RLock()
_CONFIG_LOCK = threading.RLock()
_CONFIG_CACHE: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)
_SYNC_STATE_LOCK = threading.Lock()
_STAGING_LOCK = threading.Lock()
_STAGING_SESSIONS: Dict[Tuple[str, str], Dict[str, Any]] = {}
_TRAY_LAUNCHER = gw_runtime.TrayLauncher()
_PRINT_PREVIEW_CACHE: Dict[str, Dict[str, Any]] = {}
_DIRECT_PRINT_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".txt"}
_OFFICE_VERIFY_EXTS = {".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt"}
_MANUAL_OPEN_EXTS = {".ofd", ".wps", ".et", ".dps"}


def _classify_print_mode(filename: str) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext in _DIRECT_PRINT_EXTS:
        return "direct"
    if ext in _OFFICE_VERIFY_EXTS:
        return "office_verify"
    if ext in _MANUAL_OPEN_EXTS:
        return "manual_open"
    return "manual_open"


def _workspace_id(ws_root: Path) -> str:
    return hashlib.sha256(str(ws_root.resolve()).encode("utf-8")).hexdigest()[:16]


_LOCAL_RASTER_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".gif"}
_EXTERNAL_PREVIEW_EXTS = (
    _LOCAL_RASTER_EXTS | _OFFICE_VERIFY_EXTS | _MANUAL_OPEN_EXTS |
    {".pdf", ".txt", ".rtf", ".odt", ".ods", ".odp"}
)
_LIBRARY_OPEN_EXTS = _EXTERNAL_PREVIEW_EXTS | {".csv", ".md", ".log"} | AUDIO_EXTS | VIDEO_EXTS
_EXTERNAL_PREVIEW_MAX_BYTES = 128 * 1024 * 1024
_EXTERNAL_PREVIEW_LIMIT = 24
_EXTERNAL_PREVIEW_SECONDS = 3600
_EXTERNAL_PREVIEW_LOCK = threading.RLock()
_EXTERNAL_PREVIEW_TIMER: Optional[threading.Timer] = None
_EXTERNAL_PREVIEW_CLAIMS: Dict[Path, Dict[str, Any]] = {}
_EXTERNAL_PREVIEW_WRITING: Set[Path] = set()
_EXTERNAL_PREVIEW_SOURCE_LOCKS: Dict[str, Tuple[Any, int]] = {}


class _ExternalPreviewCacheMarkerError(ValueError):
    pass


class _LocalOpenChanged(RuntimeError):
    pass


def _is_visible_local_open_path(path: Path, root: Optional[Path] = None) -> bool:
    parts = path.relative_to(root).parts if root is not None else path.parts
    return not any(part.lower().startswith((".gw-", ".gw_")) or part.lower() == ".git" for part in parts)


def _local_open_stat_key(info: os.stat_result) -> Tuple[int, ...]:
    if not stat.S_ISREG(info.st_mode):
        raise OSError("not a regular file")
    return (int(info.st_dev), int(info.st_ino), int(info.st_size), int(info.st_mtime_ns), int(info.st_ctime_ns))


def _external_open_identity(path: Path) -> Tuple[int, ...]:
    # The registered path is already absolute and canonical. A later link or
    # redirected directory is a changed source, rather than another openable file.
    if not path.is_absolute() or os.path.normcase(str(path.resolve(strict=True))) != os.path.normcase(str(path)):
        raise OSError("external path changed")
    return _local_open_stat_key(path.lstat())


def _windows_preview_directory(path: Path, create: bool) -> bool:
    """Only allow a private protected DACL with user and SYSTEM full control."""
    import ctypes as c
    from ctypes import wintypes as w

    ad = c.WinDLL("advapi32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    ptr = c.c_void_p
    token = w.HANDLE()
    sid_text = w.LPWSTR()
    desired, actual, owner = ptr(), ptr(), ptr()
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes = [ptr]
    ad.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)]
    ad.GetTokenInformation.argtypes = [w.HANDLE, c.c_int, ptr, w.DWORD, c.POINTER(w.DWORD)]
    ad.ConvertSidToStringSidW.argtypes = [ptr, c.POINTER(w.LPWSTR)]
    ad.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD, c.POINTER(ptr), ptr]
    ad.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [ptr, w.DWORD, w.DWORD, c.POINTER(w.LPWSTR), ptr]
    ad.GetNamedSecurityInfoW.argtypes = [w.LPCWSTR, c.c_int, w.DWORD, c.POINTER(ptr), ptr, ptr, ptr, c.POINTER(ptr)]
    ad.GetNamedSecurityInfoW.restype = w.DWORD
    ad.EqualSid.argtypes = [ptr, ptr]

    class SecurityAttributes(c.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", ptr), ("inherit_handle", w.BOOL)]

    kernel.CreateDirectoryW.argtypes = [w.LPCWSTR, c.POINTER(SecurityAttributes)]

    def read_dacl(descriptor):
        out = w.LPWSTR()
        if not ad.ConvertSecurityDescriptorToStringSecurityDescriptorW(descriptor, 1, 4, c.byref(out), None):
            raise OSError("preview DACL unavailable")
        try:
            flags, sep, entries = out.value.partition("(")
            if not flags.startswith("D:") or "P" not in flags[2:]:
                raise OSError("preview DACL not protected")
            return sep + entries
        finally:
            kernel.LocalFree(c.cast(out, ptr))

    created = False
    try:
        if not ad.OpenProcessToken(kernel.GetCurrentProcess(), 8, c.byref(token)):
            raise OSError("preview user token unavailable")
        length = w.DWORD()
        ad.GetTokenInformation(token, 1, None, 0, c.byref(length))
        if not 0 < length.value < 4096:
            raise OSError("invalid preview user token")
        info = c.create_string_buffer(length.value)
        if not ad.GetTokenInformation(token, 1, info, length, c.byref(length)):
            raise OSError("preview user token unavailable")
        sid = c.cast(info, c.POINTER(ptr))[0]
        if not ad.ConvertSidToStringSidW(sid, c.byref(sid_text)):
            raise OSError("preview SID unavailable")
        account = sid_text.value
        sddl = f"O:{account}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{account})"
        if not ad.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, c.byref(desired), None):
            raise OSError("private preview access policy unavailable")
        if create:
            attrs = SecurityAttributes(c.sizeof(SecurityAttributes), desired.value, False)
            created = bool(kernel.CreateDirectoryW(str(path), c.byref(attrs)))
            if not created and c.get_last_error() != 183:
                raise OSError(c.get_last_error(), "cannot create private preview directory")
        if ad.GetNamedSecurityInfoW(str(path), 1, 5, c.byref(owner), None, None, None, c.byref(actual)):
            raise OSError("cannot verify preview directory ownership")
        if not owner or not ad.EqualSid(owner, sid) or read_dacl(actual) != read_dacl(desired):
            raise OSError("preview directory is not private")
        return created
    finally:
        for allocation in (actual, desired, c.cast(sid_text, ptr)):
            if allocation:
                kernel.LocalFree(allocation)
        if token:
            kernel.CloseHandle(token)


def _external_preview_parent(create: bool = False) -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    default = Path.home() / ".cache"
    configured = os.environ.get("XDG_CACHE_HOME")
    parent = Path(configured) if configured and Path(configured).is_absolute() else default
    if create and not parent.exists():
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return parent


def _external_preview_node(path: Path, directory: bool = False):
    info = path.lstat()
    regular = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not regular or _is_link_or_reparse(info) or not info.st_ino
            or (not directory and info.st_nlink != 1)
            or (hasattr(os, "geteuid") and info.st_uid != os.geteuid())):
        raise OSError("unverified preview cache object")
    return info


def _external_preview_id(info) -> List[int]:
    return [int(info.st_dev), int(info.st_ino)]


def _read_external_preview_meta(path: Path) -> Dict[str, Any]:
    expected = _external_preview_node(path)
    with path.open("rb") as source:
        if not os.path.samestat(expected, os.fstat(source.fileno())):
            raise OSError("preview metadata changed")
        raw = source.read(4097)
    entry = json.loads(raw) if len(raw) <= 4096 else None
    if not isinstance(entry, dict):
        raise ValueError("invalid preview metadata")
    return entry


def _write_external_preview_meta(path: Path, meta: Dict[str, Any], update: bool = False) -> None:
    target = path.with_name("entry.next") if update else path
    with target.open("x", encoding="ascii") as stream:
        json.dump(meta, stream, ensure_ascii=True, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    if update:
        os.replace(target, path)


def _publish_external_preview_owner(path: Path, meta: Dict[str, Any]) -> None:
    """Publish only a fully written marker; never replace an existing marker."""
    scratch = path.with_name("owner-" + uuid.uuid4().hex + ".next")
    ours = None
    try:
        with scratch.open("x", encoding="ascii") as stream:
            ours = os.fstat(stream.fileno())
            json.dump(meta, stream, ensure_ascii=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            scratch.rename(path)  # Atomic on this volume, and fails if path exists.
        else:
            os.link(scratch, path)  # Atomic create-if-absent on POSIX.
    finally:
        if ours is not None:
            try:
                live = scratch.lstat()
                if not _is_link_or_reparse(live) and os.path.samestat(ours, live):
                    scratch.unlink()
            except OSError:
                pass


def _external_preview_root(create: bool = False) -> Tuple[Path, str]:
    raw_parent = _external_preview_parent(create)
    if not raw_parent.is_absolute():
        raise OSError("invalid private cache parent")
    parent = raw_parent.resolve(strict=True)
    _external_preview_node(parent, True)
    install = hashlib.sha256(os.fsencode(os.path.normcase(str(BASE_DIR.resolve())))).hexdigest()[:12]
    root = parent / ("GW-Preview-" + install)
    marker = root / "owner.json"
    created = False
    try:
        _external_preview_node(root, True)
    except FileNotFoundError:
        if not create:
            raise
        if os.name == "nt":
            created = _windows_preview_directory(root, True)
        else:
            try:
                root.mkdir(mode=0o700)
                created = True
            except FileExistsError:
                pass
            if created:
                # Strip inherited SGID/sticky bits on newly created private cache root.
                os.chmod(root, 0o700)
    info = _external_preview_node(root, True)
    if os.name == "nt":
        _windows_preview_directory(root, False)
    elif stat.S_IMODE(info.st_mode) & 0o777 != 0o700:
        raise OSError("preview cache is not private")
    needs_marker = created
    if not needs_marker and create and not marker.exists() and not marker.is_symlink():
        if not any(root.iterdir()):
            needs_marker = True
    if needs_marker:
        try:
            _publish_external_preview_owner(marker, {"format": "gw-preview-v1", "install": install,
                                                    "root": _external_preview_id(info), "nonce": uuid.uuid4().hex})
        except FileExistsError:
            # A cooperating process may have published its marker first.
            pass
        except BaseException:
            if created:
                try:
                    root.rmdir()
                except OSError:
                    pass
            raise
    marker_help = (
        f"本机预览缓存标记缺失或损坏。可用【定位原件】直接打开；也可先关闭工作台，"
        f"将用户缓存目录中的 {root.name} 改名备份，再重开工作台。"
    )
    try:
        details = _read_external_preview_meta(marker)
    except (OSError, ValueError, RuntimeError) as exc:
        raise _ExternalPreviewCacheMarkerError(marker_help) from exc
    nonce = details.get("nonce")
    if (details.get("format") != "gw-preview-v1" or details.get("install") != install
            or details.get("root") != _external_preview_id(info)
            or not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce)):
        raise _ExternalPreviewCacheMarkerError(marker_help)
    return root, nonce


def _external_preview_name(slot: Path, source: Path) -> str:
    """Keep a legal full basename, trimming stem only when component or path limits require."""
    ext = source.suffix
    if ext.lower() not in _EXTERNAL_PREVIEW_EXTS:
        raise ValueError("这种外部文件不能直接预览，请定位原件")
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", source.stem).strip(" .") or "预览"
    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        stem = "_" + stem
    # Both Windows and the supported Linux mounts get a portable 255-byte basename.
    component_limit, path_limit = 255, 4096
    if hasattr(os, "pathconf"):
        for pname, current in (("PC_NAME_MAX", component_limit), ("PC_PATH_MAX", path_limit)):
            try:
                reported = os.pathconf(str(slot.parent), pname)
                if reported > 0:
                    if pname == "PC_NAME_MAX":
                        component_limit = min(current, reported)
                    else:
                        path_limit = min(current, reported)
            except (OSError, ValueError):
                pass
    while stem:
        name = stem + ext
        full = str(slot / name)
        path_fits = (len(full.encode("utf-16-le")) // 2 <= 259 if os.name == "nt"
                     else len(os.fsencode(full)) < path_limit)
        if len(name.encode("utf-8")) <= component_limit and path_fits:
            return name
        stem = stem[:-1].rstrip(" .")
    raise ValueError("本机预览路径过长，请定位原件后用阅读器打开")


def _external_preview_entry(slot: Path, nonce: str) -> Dict[str, Any]:
    ident = _external_preview_id(_external_preview_node(slot, True))
    entry = _read_external_preview_meta(slot / "entry.json")
    name = entry.get("filename")
    if (entry.get("cache") != nonce or entry.get("slot") != ident
            or not isinstance(name, str) or not name or Path(name).name != name
            or any(c in name for c in ("/", "\\", ":", "\x00")) or Path(name).suffix.lower() not in _EXTERNAL_PREVIEW_EXTS
            or type(entry.get("expires")) is not int or entry.get("kind") not in ("writing", "ready")):
        raise ValueError("invalid preview slot manifest")
    if entry["kind"] == "ready":
        identity, digest, size = entry.get("copy_id"), entry.get("sha256"), entry.get("size")
        if (not isinstance(identity, list) or len(identity) != 2 or not all(type(i) is int for i in identity)
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(size) is not int or not 0 <= size <= _EXTERNAL_PREVIEW_MAX_BYTES):
            raise ValueError("invalid preview data manifest")
    return entry


def _drop_external_preview_slot(slot: Path, nonce: str) -> bool:
    """Remove verified direct files only; never remove unknown files or recurse."""
    try:
        entry = _external_preview_entry(slot, nonce)
        allowed = {"entry.json", "entry.next", "copy.part"}
        if entry["kind"] == "ready":
            allowed.add(entry["filename"])
        files = {p.name: p for p in slot.iterdir()}
        ours = {name: p for name, p in files.items() if name in allowed}
        identity = {name: _external_preview_node(p) for name, p in ours.items()}
        if entry["kind"] == "ready" and any(
            _external_preview_id(identity[name]) != entry["copy_id"]
            for name in (entry["filename"], "copy.part") if name in ours
        ):
            return False
        for name in [n for n in ours if n != "entry.json"]:
            if not os.path.samestat(identity[name], _external_preview_node(ours[name])):
                return False
            ours[name].unlink()
        if files.keys() - allowed:
            return False
        marker = ours["entry.json"]
        if not os.path.samestat(identity["entry.json"], _external_preview_node(marker)):
            return False
        marker.unlink()
        slot.rmdir()
        return True
    except (OSError, ValueError, RuntimeError):
        # A Windows viewer may still hold the file open. Leave its marker and retry.
        return False


def _external_preview_inventory(root: Path, nonce: str) -> Tuple[int, List[Tuple[Path, Dict[str, Any]]]]:
    count, records, now = 0, [], int(time.time())
    for slot in root.iterdir():
        if not re.fullmatch(r"p_[0-9a-f]{12}", slot.name):
            continue
        count += 1
        try:
            entry = _external_preview_entry(slot, nonce)
        except (OSError, ValueError, RuntimeError):
            continue
        if (entry["expires"] <= now and slot not in _EXTERNAL_PREVIEW_WRITING
                and not any(p.parent == slot for p in _EXTERNAL_PREVIEW_CLAIMS)
                and _drop_external_preview_slot(slot, nonce)):
            count -= 1
        else:
            records.append((slot, entry))
    return count, records


def _recover_external_previews_on_startup() -> None:
    with _EXTERNAL_PREVIEW_LOCK:
        try:
            root, nonce = _external_preview_root()
            _, entries = _external_preview_inventory(root, nonce)
        except (OSError, ValueError, RuntimeError):
            return
        if entries:
            _ensure_external_preview_timer()


def _external_preview_timer_tick() -> None:
    global _EXTERNAL_PREVIEW_TIMER
    with _EXTERNAL_PREVIEW_LOCK:
        _EXTERNAL_PREVIEW_TIMER = None
        _recover_external_previews_on_startup()


def _ensure_external_preview_timer() -> None:
    global _EXTERNAL_PREVIEW_TIMER
    if _EXTERNAL_PREVIEW_TIMER is None:
        _EXTERNAL_PREVIEW_TIMER = threading.Timer(60, _external_preview_timer_tick)
        _EXTERNAL_PREVIEW_TIMER.daemon = True
        _EXTERNAL_PREVIEW_TIMER.start()


def _external_preview_open_stream(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    return os.fdopen(os.open(str(path), flags), "rb")


def _external_preview_digest(path: Path, expected: Tuple[int, ...]) -> str:
    digest = hashlib.sha256()
    with _external_preview_open_stream(path) as src:
        if _local_open_stat_key(os.fstat(src.fileno())) != expected:
            raise OSError("preview data changed before reading")
        remaining = expected[2]
        while remaining:
            chunk = src.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise OSError("preview data shortened")
            digest.update(chunk)
            remaining -= len(chunk)
        if src.read(1) or _local_open_stat_key(os.fstat(src.fileno())) != expected:
            raise OSError("preview data changed during read")
    return digest.hexdigest()


def _external_preview_fingerprint(path: Path, entry: Dict[str, Any]) -> Optional[Tuple[int, ...]]:
    try:
        info = _external_preview_node(path)
        before = _local_open_stat_key(info)
        if _external_preview_id(info) != entry["copy_id"] or before[2] != entry["size"]:
            return None
        if _external_preview_digest(path, before) != entry["sha256"]:
            return None
        return before if _local_open_stat_key(_external_preview_node(path)) == before else None
    except (OSError, ValueError, RuntimeError):
        return None


class _ExternalPreviewClaim(NamedTuple):
    fingerprint: Tuple[int, ...]
    nonce: str


def _claim_external_preview(path: Path, fingerprint: Tuple[int, ...], nonce: str, fresh: bool) -> _ExternalPreviewClaim:
    claim = _EXTERNAL_PREVIEW_CLAIMS.setdefault(path, {"users": 0, "discard_on_failure": fresh})
    claim["users"] += 1
    return _ExternalPreviewClaim(fingerprint, nonce)


def _finish_external_preview(path: Path, claim: _ExternalPreviewClaim, launched: bool) -> None:
    with _EXTERNAL_PREVIEW_LOCK:
        record = _EXTERNAL_PREVIEW_CLAIMS.get(path)
        if record is None:
            return
        if launched:
            record["discard_on_failure"] = False
        record["users"] -= 1
        if record["users"] == 0:
            del _EXTERNAL_PREVIEW_CLAIMS[path]
            if record["discard_on_failure"]:
                try:
                    root, nonce = _external_preview_root()
                    if path.parent.parent == root and nonce == claim.nonce:
                        _drop_external_preview_slot(path.parent, nonce)
                except (OSError, ValueError, RuntimeError):
                    pass


@contextlib.contextmanager
def _external_preview_source_guard(source_id: str):
    with _EXTERNAL_PREVIEW_LOCK:
        gate, users = _EXTERNAL_PREVIEW_SOURCE_LOCKS.get(source_id, (None, 0))
        if gate is None:
            gate = threading.Lock()
        _EXTERNAL_PREVIEW_SOURCE_LOCKS[source_id] = (gate, users + 1)
    try:
        with gate:
            yield
    finally:
        with _EXTERNAL_PREVIEW_LOCK:
            _, users = _EXTERNAL_PREVIEW_SOURCE_LOCKS[source_id]
            if users == 1:
                del _EXTERNAL_PREVIEW_SOURCE_LOCKS[source_id]
            else:
                _EXTERNAL_PREVIEW_SOURCE_LOCKS[source_id] = (gate, users - 1)


def _usable_external_preview_root() -> Tuple[Path, str]:
    try:
        return _external_preview_root(create=True)
    except _ExternalPreviewCacheMarkerError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("无法确认本机私有预览缓存，请定位原件后用对应阅读器打开") from exc


def _copy_external_preview_bytes(path: Path, expected: Tuple[int, ...], part: Path) -> Tuple[List[int], str]:
    digest = hashlib.sha256()
    with _external_preview_open_stream(path) as src, part.open("xb") as out:
        if _local_open_stat_key(os.fstat(src.fileno())) != expected:
            raise OSError("external file changed before copy")
        remaining = expected[2]
        while remaining:
            chunk = src.read(min(1024 * 1024, remaining))
            if not chunk:
                raise OSError("external file shortened")
            out.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        if src.read(1) or _local_open_stat_key(os.fstat(src.fileno())) != expected:
            raise OSError("external file changed during copy")
        out.flush()
        os.fsync(out.fileno())
        return _external_preview_id(os.fstat(out.fileno())), digest.hexdigest()


def _prepare_external_open_copy(path: Path, expected: Tuple[int, ...]) -> Tuple[Path, _ExternalPreviewClaim]:
    if expected[2] > _EXTERNAL_PREVIEW_MAX_BYTES:
        raise ValueError("原件超过 128 MB，请定位原件后用对应阅读器打开")
    source_id = hashlib.sha256(os.fsencode(os.path.normcase(str(path))) +
                               b"\x00" + repr(expected).encode("ascii")).hexdigest()
    # A request for this origin/version can reuse the previous request's completed copy.
    # Unrelated files never wait for this origin's slow hash, disk read, copy or flush.
    with _external_preview_source_guard(source_id):
        with _EXTERNAL_PREVIEW_LOCK:
            root, nonce = _usable_external_preview_root()
            _, entries = _external_preview_inventory(root, nonce)
            candidates = [(slot, entry) for slot, entry in entries
                          if entry["kind"] == "ready" and entry.get("source") == source_id]
        if _external_open_identity(path) != expected:
            raise OSError("external file changed before open")
        if candidates:
            # Windows st_ctime can be creation time: the source SHA still matters even
            # if the file's old mtime and size have been restored after an edit.
            source_digest = _external_preview_digest(path, expected)
            if _external_open_identity(path) != expected:
                raise OSError("external path changed during read")
            for slot, entry in candidates:
                if source_digest != entry["sha256"]:
                    continue
                destination = slot / entry["filename"]
                fingerprint = _external_preview_fingerprint(destination, entry)
                if fingerprint is None:
                    continue
                with _EXTERNAL_PREVIEW_LOCK:
                    try:
                        if _usable_external_preview_root() != (root, nonce):
                            break
                        live_entry = _external_preview_entry(slot, nonce)
                        live_fp = _local_open_stat_key(_external_preview_node(destination))
                        if (live_entry["kind"] != "ready" or live_entry.get("source") != source_id
                                or live_entry["filename"] != entry["filename"]
                                or live_entry["sha256"] != source_digest or live_fp != fingerprint):
                            continue
                        _write_external_preview_meta(
                            slot / "entry.json",
                            dict(live_entry, expires=int(time.time()) + _EXTERNAL_PREVIEW_SECONDS),
                            update=True,
                        )
                    except (OSError, ValueError, RuntimeError):
                        continue
                    _ensure_external_preview_timer()
                    return destination, _claim_external_preview(destination, fingerprint, nonce, False)

        # Reserve one budgeted slot before releasing the lock. Cleanup skips any
        # active writer, even past TTL; an interrupted process can be reaped later.
        with _EXTERNAL_PREVIEW_LOCK:
            live_root, live_nonce = _usable_external_preview_root()
            if (live_root, live_nonce) != (root, nonce):
                raise OSError("external preview cache changed before reservation")
            occupied, _ = _external_preview_inventory(root, nonce)
            if occupied >= _EXTERNAL_PREVIEW_LIMIT:
                raise ValueError("本机预览副本已达 24 份，请等待到期或定位原件后打开")
            slot = root / ("p_" + uuid.uuid4().hex[:12])
            filename = _external_preview_name(slot, path)
            slot.mkdir(mode=0o700)
            manifest, part, destination = slot / "entry.json", slot / "copy.part", slot / filename
            entry = {"cache": nonce, "slot": _external_preview_id(_external_preview_node(slot, True)),
                     "filename": filename, "kind": "writing", "source": source_id,
                     "expires": int(time.time()) + _EXTERNAL_PREVIEW_SECONDS}
            try:
                _write_external_preview_meta(manifest, entry)
            except BaseException:
                # The directory is exclusive; only remove it if nothing was published.
                try:
                    slot.rmdir()
                except OSError:
                    pass
                raise
            _EXTERNAL_PREVIEW_WRITING.add(slot)

        ready = False
        try:
            copy_id, digest = _copy_external_preview_bytes(path, expected, part)
            if _external_open_identity(path) != expected:
                raise OSError("external path changed during copy")
            with _EXTERNAL_PREVIEW_LOCK:
                if _usable_external_preview_root() != (root, nonce) or _external_preview_entry(slot, nonce) != entry:
                    raise OSError("external preview cache changed during copy")
                part_info = _external_preview_node(part)
                if _external_preview_id(part_info) != copy_id or part_info.st_size != expected[2]:
                    raise OSError("external preview copy changed")
                _write_external_preview_meta(
                    manifest, dict(entry, kind="ready", copy_id=copy_id, size=expected[2], sha256=digest,
                                   expires=int(time.time()) + _EXTERNAL_PREVIEW_SECONDS),
                    update=True,
                )
                part.rename(destination)
                fingerprint = _local_open_stat_key(_external_preview_node(destination))
                _ensure_external_preview_timer()
                claim = _claim_external_preview(destination, fingerprint, nonce, True)
                ready = True
                return destination, claim
        finally:
            with _EXTERNAL_PREVIEW_LOCK:
                _EXTERNAL_PREVIEW_WRITING.discard(slot)
                if not ready:
                    try:
                        if _external_preview_root() == (root, nonce) and not _drop_external_preview_slot(slot, nonce):
                            _ensure_external_preview_timer()
                    except (OSError, ValueError, RuntimeError):
                        pass


_STAGING_MAX_ITEMS = 200
_STAGING_MAX_SESSIONS = 512
_STAGING_ZIP_TICKETS: Dict[str, Dict[str, Any]] = {}


def _staging_token(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value) else ""


def _staging_capabilities(local: bool) -> Dict[str, Any]:
    linux = sys.platform.startswith("linux")
    x11 = bool(os.environ.get("DISPLAY"))
    wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    return {
        "local": local,
        "platform": sys.platform if local else "",
        "native_tray": bool(local and linux and (x11 or wayland) and (BASE_DIR / "gw_tray.py").is_file()),
        "clipboard_files": bool(local and linux and ((x11 and shutil.which("xclip")) or (wayland and shutil.which("wl-copy")))),
        "print_available": bool(local and linux and shutil.which("lp")),
        "zip": True,
        "max_items": _STAGING_MAX_ITEMS,
    }


def _staging_doc_ids(raw: Any) -> Optional[List[int]]:
    if not isinstance(raw, list) or not 0 < len(raw) <= _STAGING_MAX_ITEMS:
        return None
    if any(type(n) is not int or not 0 < n <= 9007199254740991 for n in raw):
        return None
    ids = list(dict.fromkeys(raw))
    return ids if len(ids) == len(raw) else None


def _staging_spec(raw: Any, native: bool) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind", "doc")
    if kind == "doc":
        ids = _staging_doc_ids([raw.get("doc_id")])
        return {"kind": "doc", "doc_id": ids[0]} if ids else None
    if kind == "external" and native:
        path = raw.get("abs_path")
        if not isinstance(path, str) or not path or len(path) > 4096 or "\x00" in path:
            return None
        if not Path(path).is_absolute():
            return None
        return {"kind": "external", "abs_path": path}
    return None


def _staging_key(spec: Dict[str, Any]) -> str:
    return "ext:" + spec["abs_path"] if spec["kind"] == "external" else "doc:" + str(spec["doc_id"])


def _staging_snapshot(token: str, workspace: str, root: Path, entry: Dict[str, Any]) -> Dict[str, Any]:
    specs = entry.get("specs") or []
    items, missing = _resolve_staging_items(specs, root, allow_external=True) if specs else ([], [])
    for miss in missing:
        spec = specs[miss["index"]]
        miss["key"] = _staging_key(spec)
        if not miss.get("filename"):
            miss["filename"] = spec.get("filename") or ("文件 #" + str(spec.get("doc_id") or ""))
    return {
        "ok": True, "session_token": token, "workspace_id": workspace,
        "revision": int(entry.get("revision") or 0), "clear_revision": int(entry.get("clear_revision") or 0),
        "closed": bool(entry.get("closed")), "keys": [_staging_key(x) for x in specs],
        "doc_ids": [x["doc_id"] for x in specs if x["kind"] == "doc"],
        "items": items, "missing": missing,
    }


def _prune_staging_zip_tickets(now_ts: float) -> None:
    for key, value in list(_STAGING_ZIP_TICKETS.items()):
        if value["expires"] < now_ts:
            _STAGING_ZIP_TICKETS.pop(key, None)


def _staging_mutation(body: Dict[str, Any], root: Path, native: bool) -> Tuple[Any, Any, Any]:
    """Validate the full request before touching the basket."""
    raw = body.get("operations")
    if raw is None:
        if body.get("clear") is True:
            raw = [{"op": "clear"}]
        else:
            legacy = body.get("items")
            if legacy is None and isinstance(body.get("doc_ids"), list):
                legacy = [{"kind": "doc", "doc_id": x} for x in body["doc_ids"]]
            if not isinstance(legacy, list) or len(legacy) > _STAGING_MAX_ITEMS:
                return None, None, "暂存操作格式错误"
            raw = [{"op": "clear"}] + [{"op": "add", "item": x} for x in legacy]
    if not isinstance(raw, list) or len(raw) > _STAGING_MAX_ITEMS + 1:
        return None, None, "一次暂存操作的条目过多或格式错误"
    validated = []
    adds = []
    for op in raw:
        if not isinstance(op, dict):
            return None, None, "暂存操作格式错误"
        name = op.get("op")
        if name == "clear":
            validated.append((name, None))
        elif name == "add":
            spec = _staging_spec(op.get("item"), native)
            if spec is None:
                return None, None, "文件格式无效：网页只能添加库内文件；外部文件需经本机原生窗选取"
            adds.append(spec)
            validated.append((name, len(adds) - 1))
        elif name in ("remove", "move"):
            key = op.get("key")
            delta = op.get("delta")
            if not isinstance(key, str) or not key or len(key) > 4100 or (
                name == "move" and (type(delta) is not int or delta not in (-1, 1))
            ):
                return None, None, "暂存移除或排序参数无效"
            validated.append((name, (key, delta)))
        else:
            return None, None, "不支持的暂存操作"
    if adds:
        resolved, missing = _resolve_staging_items(adds, root, allow_external=native)
        if missing:
            return None, missing, "未加入本次文件：其中有文件已失效或移走"
        by_key = {x["key"]: x for x in resolved}
        normalized_adds = []
        for spec in adds:
            if spec["kind"] == "external":
                try:
                    spec["abs_path"] = str(Path(spec["abs_path"]).resolve(strict=True))
                except (OSError, RuntimeError, ValueError):
                    return None, None, "本机原件在核验期间已移走，请重新拖入"
            item = by_key.get(_staging_key(spec))
            if item is None:
                return None, None, "文件在核验期间已变化，请重新拖入"
            if spec["kind"] == "external":
                try:
                    spec["open_identity"] = _external_open_identity(Path(spec["abs_path"]))
                except (OSError, RuntimeError, ValueError):
                    return None, None, "本机原件在核验期间已改动或不是普通文件，请重新拖入"
            normalized_adds.append({**spec, "filename": item["filename"],
                                    "physical_path": os.path.normcase(item["abs_path"])})
        validated = [(name, normalized_adds[v] if name == "add" else v) for name, v in validated]
    return validated, None, ""


def _apply_staging_operations(specs: List[Dict[str, Any]], ops) -> Tuple[List[Dict[str, Any]], bool]:
    result = list(specs)
    cleared = False
    for action, val in ops:
        if action == "clear":
            result = []
            cleared = True
            continue
        key = _staging_key(val) if action == "add" else val[0]
        idx = next((i for i, s in enumerate(result) if _staging_key(s) == key), -1)
        if action == "add" and idx < 0:
            physical = val.get("physical_path")
            alias = next((i for i, item in enumerate(result) if physical and item.get("physical_path") == physical), -1)
            if alias < 0:
                result.append(val)
            elif val["kind"] == "doc" and result[alias]["kind"] == "external":
                # Prefer an already indexed identity without moving the file or changing its queue position.
                result[alias] = val
        elif action == "remove" and idx >= 0:
            result.pop(idx)
        elif action == "move" and idx >= 0:
            dest = idx + val[1]
            if 0 <= dest < len(result):
                result.insert(dest, result.pop(idx))
    return result, cleared


def _prune_staging_sessions(now_ts: float) -> None:
    expired = [k for k, v in _STAGING_SESSIONS.items() if now_ts - float(v.get("ts") or 0) > 43200]
    for k in expired:
        _STAGING_SESSIONS.pop(k, None)
    _prune_staging_zip_tickets(now_ts)
    exp_prev = [k for k, v in _PRINT_PREVIEW_CACHE.items() if now_ts - float(v.get("ts") or 0) > 3600]
    for k in exp_prev:
        ent = _PRINT_PREVIEW_CACHE.pop(k, None)
        if ent and ent.get("tmp_dir"):
            shutil.rmtree(ent["tmp_dir"], ignore_errors=True)


def _file_fingerprint(path: Path) -> Dict[str, Any]:
    st = path.stat()
    sig = _file_content_sig(path)
    return {
        "file_size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "sha256": sig,
    }


def _resolve_staging_items(
    specs: List[Dict[str, Any]],
    ws_root: Path,
    *,
    allow_external: bool = False,
    with_fingerprint: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """严格解析有序暂存清单，返回 (valid_items, missing_items)，绝不静默吞掉缺件。"""
    doc_ids: List[int] = []
    for sp in specs or []:
        if isinstance(sp, int) or (isinstance(sp, str) and sp.isdigit()):
            doc_ids.append(int(sp))
        elif isinstance(sp, dict) and sp.get("kind", "doc") == "doc" and sp.get("doc_id"):
            try:
                doc_ids.append(int(sp["doc_id"]))
            except (TypeError, ValueError):
                pass
    by_id: Dict[int, Any] = {}
    uniq_ids = list(dict.fromkeys(i for i in doc_ids if i > 0))
    if uniq_ids:
        marks = ",".join("?" for _ in uniq_ids)
        with db_conn() as conn:
            conn.execute("BEGIN")
            for r in conn.execute(
                f"SELECT id, filename, rel_path, file_size, file_type FROM documents WHERE id IN ({marks})",
                uniq_ids,
            ).fetchall():
                by_id[int(r["id"])] = r

    valid: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    seen_keys = set()

    for idx, raw in enumerate(specs or []):
        if isinstance(raw, int) or (isinstance(raw, str) and raw.isdigit()):
            sp = {"kind": "doc", "doc_id": int(raw)}
        elif isinstance(raw, dict):
            sp = raw
        else:
            missing.append({"index": idx, "reason": "条目格式无效"})
            continue

        kind = str(sp.get("kind") or ("external" if sp.get("abs_path") and not sp.get("doc_id") else "doc"))
        if kind == "external":
            if not allow_external:
                missing.append({"index": idx, "kind": "external", "reason": "当前接口不支持本机外部文件"})
                continue
            p_str = str(sp.get("abs_path") or "").strip()
            if not p_str:
                missing.append({"index": idx, "kind": "external", "reason": "外部文件路径为空"})
                continue
            try:
                abs_p = Path(p_str).resolve()
            except (OSError, RuntimeError, ValueError):
                missing.append({"index": idx, "kind": "external", "abs_path": p_str, "reason": "路径无效"})
                continue
            try:
                actual_size = abs_p.stat().st_size if abs_p.is_file() else None
            except OSError:
                actual_size = None
            if actual_size is None:
                missing.append({"index": idx, "kind": "external", "abs_path": str(abs_p), "filename": abs_p.name, "reason": "本机文件不存在或已移动"})
                continue
            key = f"ext:{abs_p}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            item: Dict[str, Any] = {
                "key": key,
                "kind": "external",
                "doc_id": None,
                "filename": abs_p.name,
                "rel_path": "",
                "abs_path": str(abs_p),
                "file_size": int(actual_size),
                "ext": abs_p.suffix.lower(),
                "external_preview": abs_p.suffix.lower() in _EXTERNAL_PREVIEW_EXTS and actual_size <= _EXTERNAL_PREVIEW_MAX_BYTES,
                "printable_mode": _classify_print_mode(abs_p.name),
                "source": "external",
            }
            if with_fingerprint:
                item.update(_file_fingerprint(abs_p))
            valid.append(item)
        else:
            try:
                did = int(sp.get("doc_id") or 0)
            except (TypeError, ValueError):
                did = 0
            r = by_id.get(did)
            if not r:
                missing.append({"index": idx, "kind": "doc", "doc_id": did, "reason": "文档记录不存在或已删除"})
                continue
            abs_p = (ws_root / str(r["rel_path"] or "")).resolve()
            if not _is_safe_subpath(abs_p, ws_root) or not abs_p.is_file():
                missing.append({
                    "index": idx,
                    "kind": "doc",
                    "doc_id": did,
                    "filename": str(r["filename"] or ""),
                    "reason": "磁盘原件不存在或已被移动",
                })
                continue
            key = f"doc:{did}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            fname = str(r["filename"] or abs_p.name)
            item = {
                "key": key,
                "kind": "doc",
                "doc_id": did,
                "filename": fname,
                "rel_path": str(r["rel_path"] or ""),
                "abs_path": str(abs_p),
                "file_size": int(r["file_size"] or 0),
                "ext": abs_p.suffix.lower(),
                "printable_mode": _classify_print_mode(fname),
                "source": "workbench",
            }
            if with_fingerprint:
                item.update(_file_fingerprint(abs_p))
            valid.append(item)

    return valid, missing


def _resolve_staging_docs(doc_ids: List[int], ws_root: Path) -> List[Dict[str, Any]]:
    valid, _ = _resolve_staging_items([{"kind": "doc", "doc_id": x} for x in (doc_ids or [])], ws_root)
    return valid


def _list_cups_printers() -> Dict[str, Any]:
    if not shutil.which("lpstat"):
        return {"ok": True, "available": False, "default_printer": "", "printers": [], "reason": "未检测到 CUPS 打印服务 (lpstat)"}
    default_p = ""
    printers: List[Dict[str, str]] = []
    try:
        r_def = subprocess.run(["lpstat", "-d"], capture_output=True, text=True, timeout=3, env={**os.environ, "LC_ALL": "C"})
        for line in (r_def.stdout or "").splitlines():
            if ":" in line:
                default_p = line.split(":", 1)[1].strip()
    except Exception:
        pass
    try:
        r_all = subprocess.run(["lpstat", "-p"], capture_output=True, text=True, timeout=3, env={**os.environ, "LC_ALL": "C"})
        for line in (r_all.stdout or "").splitlines():
            m = re.match(r"^(?:printer|打印机)\s+(\S+)\s*(.*)$", line.strip())
            if m:
                printers.append({"name": m.group(1), "status": m.group(2).strip()})
    except Exception:
        pass
    return {"ok": True, "available": bool(printers), "default_printer": default_p, "printers": printers}


# 打印审批只在本次服务生命周期内有效；作业回执必须跨重启保留，不能依赖暂存会话。
_PRINT_SIGNING_KEY = os.urandom(32)
_PRINT_ACTIVE = set()
_PRINT_QUEUES = {}
_PRINT_ACTIVE_LOCK = threading.Lock()


class _PrintBlocked(Exception):
    def __init__(self, reason, error, status=409, **info):
        super().__init__(error)
        self.status = status
        self.payload = {"ok": False, "blocked_reason": reason, "error": error, **info}


def _print_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _print_settings(body):
    opts = {k: body.get(k, default) for k, default in (
        ("printer", ""), ("copies", 1), ("duplex", "one-sided"), ("media", "A4"),
        ("set_mode", "collated_sets"), ("allow_partial", False))}
    if (not isinstance(opts["printer"], str) or opts["printer"].strip() != opts["printer"]
            or type(opts["copies"]) is not int or not 1 <= opts["copies"] <= 99
            or opts["duplex"] not in ("one-sided", "two-sided-long-edge", "two-sided-short-edge")
            or opts["media"] not in ("A4", "A3", "Letter")
            or opts["set_mode"] not in ("collated_sets", "per_file")
            or type(opts["allow_partial"]) is not bool):
        raise _PrintBlocked("invalid_settings", "请检查打印机、份数、单双面、纸张和编排方式。", 400)
    return opts


def _print_session_keys(body, ws):
    token, revision = body.get("session_token", ""), body.get("revision", 0)
    if body.get("workspace_id", ws) != ws or not isinstance(token, str) or type(revision) is not int:
        raise _PrintBlocked("stale_review", "工作区或暂存版本已变，请重新预检。")
    if not token and revision == 0:  # 单独直打接口同样需要整单签名，但不能共享 Office 核对。
        return None
    with _STAGING_LOCK:
        entry = _STAGING_SESSIONS.get((token, ws)) or {}
        specs = list(entry.get("specs") or [])
        fresh = not entry.get("closed") and entry.get("revision") == revision
    if not fresh:
        raise _PrintBlocked("stale_review", "暂存清单已更新或关闭，请同步后重新预检。")
    return [("ext:" + str(x.get("abs_path"))) if x.get("kind") == "external"
            else ("doc:" + str(x.get("doc_id"))) for x in specs]


def _print_check_session(body, ws, items):
    keys = _print_session_keys(body, ws)
    if keys is not None and keys != [it["key"] for it in items]:
        raise _PrintBlocked("stale_review", "暂存清单已更新或关闭，请同步后重新预检。")


def _print_source(body, ws, item):
    # 原稿预览与纸型、份数和清单修订分开，只在原工作区/暂存窗口和匹配的原件版本内有效。
    return [ws, body.get("session_token", ""), item["key"], item["abs_path"], item["sha256"]]


def _print_preview_grant(body, ws, item):
    value = ["office-source", _print_source(body, ws, item)]
    return hmac.new(_PRINT_SIGNING_KEY, _print_json(value).encode(), hashlib.sha256).hexdigest()


def _print_approval_ack(body):
    ack = body.get("acknowledged_batch_id", "")
    if not isinstance(ack, str) or (ack and not re.fullmatch("[0-9a-f]{32}", ack)):
        raise _PrintBlocked("invalid_ack", "待核批次标识不正确，请重新查看回执。", 400)
    return ack


def _print_review(body, ws, items, batch_id):
    files = [[it[k] for k in ("key", "abs_path", "filename", "sha256", "printable_mode")] for it in items]
    approved = [ws, body.get("session_token", ""), body.get("revision", 0), batch_id,
                files, _print_settings(body), _print_approval_ack(body)]
    return hmac.new(_PRINT_SIGNING_KEY, _print_json(approved).encode(), hashlib.sha256).hexdigest()


def _print_read_items(body, root):
    specs = body.get("items")
    if not isinstance(specs, list) or not specs or not all(isinstance(sp, dict) for sp in specs):
        raise _PrintBlocked("invalid_list", "请提交完整的文件清单。", 400)
    items, missing = _resolve_staging_items(specs, root, allow_external=True, with_fingerprint=True)
    if len(items) + len(missing) != len(specs):
        raise _PrintBlocked("duplicate_items", "清单存在重复文件，请移除重复项后重试。")
    if any(not it.get("sha256") for it in items):
        raise _PrintBlocked("version_mismatch", "无法读取完整文件指纹，未提交任何作业。")
    return items, missing


def _print_preflight(body, root):
    ws = _workspace_id(root)
    items, missing = _print_read_items(body, root)
    result = {"ok": True, "can_print": bool(items) and not missing, "items": items,
              "missing": missing, "workspace_id": ws, "revision": body.get("revision", 0)}
    if not missing:
        _print_check_session(body, ws, items)
        batch_id = uuid.uuid4().hex
        result.update(batch_id=batch_id, review_id=_print_review(body, ws, items, batch_id))
        for it, spec in zip(items, body["items"]):
            if it["printable_mode"] != "office_verify" or not body.get("session_token"):
                continue
            it["preview_grant"] = _print_preview_grant(body, ws, it)
            if spec.get("preview_token"):
                try:
                    ent = _print_preview(spec["preview_token"], _print_source(body, ws, it))
                    it["preview_valid"] = ent["pdf_sha256"] == spec.get("preview_sha256")
                except _PrintBlocked:
                    it["preview_valid"] = False
    return result


def _print_copy(src, dest, expected):
    """先冻结到本批专属目录。核验真正递交的副本，而非仅核验复制前的源文件。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(src), str(dest))
    if not expected or _file_content_sig(dest) != expected:
        raise _PrintBlocked("version_mismatch", "文件在准备期间发生变化，未递交整批，请重新预检。")
    return dest


def _print_convert(body, root):
    spec = body.get("item")
    items, missing = _print_read_items({"items": [spec]}, root)
    if missing:
        raise _PrintBlocked("missing_files", "待转换文件不存在或已移动。", missing=missing)
    it = items[0]
    ws = _workspace_id(root)
    keys = _print_session_keys(body, ws)
    grant = spec.get("preview_grant")
    if (it["printable_mode"] != "office_verify" or it["sha256"] != spec.get("expected_sha256")
            or not keys or it["key"] not in keys or not isinstance(grant, str)
            or grant != _print_preview_grant(body, ws, it)):
        raise _PrintBlocked("stale_review", "请先预检并确认本窗口中的 Office 文件版本。")
    converter = shutil.which("soffice") or shutil.which("libreoffice")
    if not converter:
        raise _PrintBlocked("no_converter", "未检测到 LibreOffice。请用 WPS 核对并导出 PDF。", 400)
    out = Path(tempfile.mkdtemp(prefix="gw_print_preview_"))
    try:
        # 不让转换器访问原件或复用正在运行的用户办公进程。
        with tempfile.TemporaryDirectory(prefix="gw_convert_") as tmp:
            source = _print_copy(it["abs_path"], Path(tmp) / Path(it["abs_path"]).name, it["sha256"])
            profile = (Path(tmp) / "profile").as_uri()
            proc = subprocess.run([converter, "-env:UserInstallation=" + profile, "--headless",
                                   "--convert-to", "pdf", "--outdir", str(out), str(source)],
                                  capture_output=True, timeout=60)
        pdf = out / (source.stem + ".pdf")
        if proc.returncode or not pdf.is_file():
            raise _PrintBlocked("convert_failed", "转换失败，请用 WPS 打开并导出 PDF。")
        with pdf.open("rb") as stream:
            if stream.read(5) != b"%PDF-":
                raise _PrintBlocked("convert_failed", "转换结果不是有效的 PDF 文件。")
        sig = _file_content_sig(pdf)
        if not sig or _file_content_sig(Path(it["abs_path"])) != it["sha256"]:
            raise _PrintBlocked("version_mismatch", "原件在转换期间已变化，请重新预检。")
        token = uuid.uuid4().hex
        if it["key"] not in (_print_session_keys(body, ws) or []):
            raise _PrintBlocked("stale_review", "转换期间暂存清单已变化。")
        with _STAGING_LOCK:
            _prune_staging_sessions(time.time())
            _PRINT_PREVIEW_CACHE[token] = {
                "ts": time.time(), "tmp_dir": str(out), "pdf_path": str(pdf), "pdf_sha256": sig,
                "scope": _print_source(body, ws, it), "viewed": False,
            }
        return {"ok": True, "preview_token": token, "preview_sha256": sig,
                "source_sha256": it["sha256"], "preview_url": "/api/local/print/preview-pdf/" + token}
    except BaseException:
        shutil.rmtree(str(out), ignore_errors=True)
        raise


def _print_preview(token, scope):
    ws = scope if isinstance(scope, str) else scope[0]
    with _STAGING_LOCK:
        _prune_staging_sessions(time.time())
        ent = _PRINT_PREVIEW_CACHE.get(token) if isinstance(token, str) else None
    if not ent or ent["scope"][0] != ws or not Path(ent["pdf_path"]).is_file():
        raise _PrintBlocked("preview_expired", "原稿 PDF 预览已过期或无法读取，请重新生成并核对。")
    if not isinstance(scope, str) and ent["scope"] != scope:
        raise _PrintBlocked("preview_mismatch", "原稿版本或暂存窗口已变化，请重新生成并核对。")
    return ent


def _print_freeze(body, root, tmp):
    ws = _workspace_id(root)
    items, missing = _print_read_items(body, root)
    if missing:
        raise _PrintBlocked("missing_files", "存在缺件，已阻止整批打印。", missing=missing)
    specs = body["items"]
    if any(sp.get("expected_sha256") and sp["expected_sha256"] != it["sha256"]
           for it, sp in zip(items, specs)):
        raise _PrintBlocked("version_mismatch", "预检后原件已变化，请重新预检。")
    settings = _print_settings(body)
    unready = [it for it, sp in zip(items, specs) if it["printable_mode"] == "manual_open"
               or (it["printable_mode"] == "office_verify" and sp.get("preview_confirmed") is not True)]
    if unready and not settings["allow_partial"]:
        raise _PrintBlocked("incomplete_set", "有未核对或特殊格式文件，已阻止残套。", unready=unready)
    if body.get("excluded_keys", []) != [it["key"] for it in unready]:
        raise _PrintBlocked("exclusion_mismatch", "排除清单有变化，请逐项核对后再确认。")
    if len(unready) == len(items):
        raise _PrintBlocked("nothing_printable", "没有可递交的文件。")
    if any(it["sha256"] != sp.get("expected_sha256") for it, sp in zip(items, specs)):
        raise _PrintBlocked("missing_fingerprint", "每份文件都必须核对版本，请刷新预检。")
    bid = body.get("batch_id")
    if (not isinstance(bid, str) or not re.fullmatch("[0-9a-f]{32}", bid)
            or body.get("review_id") != _print_review(body, ws, items, bid)):
        raise _PrintBlocked("stale_review", "清单、设置或批次已变化，请重新预检。")
    if not settings["printer"]:
        raise _PrintBlocked("no_printer", "请明确选择本次使用的打印队列。")
    targets = {}
    for i, (it, sp) in enumerate(zip(items, specs)):
        if it in unready:
            continue
        path, expected = Path(it["abs_path"]), it["sha256"]
        if it["printable_mode"] == "office_verify":
            try:
                ent = _print_preview(sp.get("preview_token"), _print_source(body, ws, it))
                if ent["pdf_sha256"] != sp.get("preview_sha256"):
                    raise _PrintBlocked("preview_mismatch", "原稿预览指纹不匹配。")
                if not ent["viewed"]:
                    raise _PrintBlocked("preview_unread", "请先打开并核对本窗口的原稿 PDF。")
                path = Path(ent["pdf_path"])
                targets[i] = _print_copy(path, tmp / str(i) / path.name, ent["pdf_sha256"])
            except (_PrintBlocked, OSError) as exc:
                reason = exc.payload["blocked_reason"] if isinstance(exc, _PrintBlocked) else "preview_expired"
                if reason == "version_mismatch":
                    reason = "preview_mismatch"
                msg = "请先打开并核对原稿 PDF。未递交整批。" if reason == "preview_unread" else (
                    "原稿 PDF 已过期或变更，未递交整批。请重新生成并核对。")
                raise _PrintBlocked(reason, msg, preview_key=it["key"]) from exc
            continue
        targets[i] = _print_copy(path, tmp / str(i) / path.name, expected)
    _print_check_session(body, ws, items)
    if _workspace_id(get_workspace_root(load_config())) != ws:
        raise _PrintBlocked("stale_review", "工作区已切换，请重新预检。")
    if not shutil.which("lp"):
        raise _PrintBlocked("no_lp", "未检测到 CUPS 的 lp 命令，未递交任何作业。")
    return items, targets, settings


@contextlib.contextmanager
def _print_db():
    # 不把有外部副作用的 lp 放在业务库事务中；作业收据与工作台数据同驻本机。
    with contextlib.closing(sqlite3.connect(str(DATA_DIR / "print_jobs.sqlite3"), timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS batches(
            id TEXT PRIMARY KEY, workspace TEXT NOT NULL, digest TEXT NOT NULL,
            plan TEXT NOT NULL, attempt INTEGER NOT NULL, running INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS jobs(
            batch TEXT NOT NULL, slot INTEGER NOT NULL, attempt INTEGER NOT NULL,
            idx INTEGER NOT NULL, set_no INTEGER NOT NULL, state TEXT NOT NULL,
            job_id TEXT, detail TEXT, PRIMARY KEY(batch,attempt,slot))""")
        db.execute("CREATE TABLE IF NOT EXISTS acknowledgements(batch TEXT PRIMARY KEY)")
        yield db


def _print_latest(db, bid):
    # 旧失败仍保留，用最后一次尝试决定该作业当前状态。
    latest = {}
    for row in db.execute("SELECT * FROM jobs WHERE batch=? ORDER BY attempt,slot", (bid,)):
        latest[row["slot"]] = row
    return latest


def _print_receipt(db, ws, bid):
    batch = db.execute("SELECT * FROM batches WHERE workspace=? AND id=?", (ws, bid)).fetchone()
    if not batch:
        raise _PrintBlocked("not_found", "尚未查到批次，请稍后再查，勿重复提交。", 404)
    with _PRINT_ACTIVE_LOCK:
        active = bool(batch["running"] and bid in _PRINT_ACTIVE)
    plan = json.loads(batch["plan"])
    results = [{"filename": name, "jobs": [], "status": "excluded"} for name in plan["names"]]
    counts = defaultdict(int)
    for job in _print_latest(db, bid).values():
        status = job["state"]
        if not active:
            # 上次进程在系统调用前后中断，不能根据没有回执推断调用失败。
            status = {"dispatching": "unknown", "queued": "not_submitted"}.get(status, status)
        counts[status] += 1
        results[job["idx"]]["jobs"].append({
            "set_no": job["set_no"], "attempt": job["attempt"], "status": status,
            "job_id": job["job_id"] or "", "detail": job["detail"] or "",
        })
    for result in results:
        states = {job["status"] for job in result["jobs"]}
        if states:
            result["status"] = next(iter(states)) if len(states) == 1 else "partial"
    excluded = sum(r["status"] == "excluded" for r in results)
    if active:
        status = "running"
    elif batch["running"] or counts.get("unknown"):
        status = "unknown"
    elif counts.get("failed"):
        status = "partial" if counts.get("sent") else "failed"
    else:
        status = "sent_selected" if excluded else "sent"
    replaced = db.execute("SELECT 1 FROM acknowledgements WHERE batch=?", (bid,)).fetchone() is not None
    return {"ok": status in ("sent", "sent_selected"), "batch_id": bid, "attempt": batch["attempt"],
            "status": status, "counts": dict(counts), "excluded": excluded, "results": results,
            "settings": plan["settings"], "set_mode": plan["settings"]["set_mode"],
            "replaced": replaced, "can_retry": not replaced and not batch["running"] and bool(counts.get("failed"))}


def _print_workspace_receipts(db, ws):
    # 失败与待核独立于已入队历史。只按每个作业最后一次尝试判断，避免旧失败挡住已补打批次。
    unresolved = """(b.running OR EXISTS (
        SELECT 1 FROM jobs j WHERE j.batch=b.id AND j.state IN ('failed','unknown','queued','dispatching')
        AND NOT EXISTS (
            SELECT 1 FROM jobs newer WHERE newer.batch=j.batch AND newer.slot=j.slot AND newer.attempt>j.attempt
        )
    ))"""
    pending = db.execute(
        "SELECT b.id FROM batches b WHERE b.workspace=? AND " + unresolved +
        " AND NOT EXISTS (SELECT 1 FROM acknowledgements a WHERE a.batch=b.id) ORDER BY b.rowid DESC LIMIT 1",
        (ws,),
    ).fetchone()
    recent = db.execute(
        "SELECT b.id FROM batches b WHERE b.workspace=? AND NOT " + unresolved + " ORDER BY b.rowid DESC LIMIT 1",
        (ws,),
    ).fetchone()
    return {"ok": True, "pending_batch_id": pending[0] if pending else "", "recent_batch_id": recent[0] if recent else ""}


def _print_check_pending(db, ws, bid, body):
    pending = _print_workspace_receipts(db, ws)["pending_batch_id"]
    ack = _print_approval_ack(body)
    if db.execute("SELECT 1 FROM acknowledgements WHERE batch=?", (bid,)).fetchone():
        raise _PrintBlocked("batch_ack_stale", "该批次已被核对并替代，禁止继续递交。")
    if pending:
        with _PRINT_ACTIVE_LOCK:
            active = pending in _PRINT_ACTIVE
        if active or pending != ack:
            raise _PrintBlocked("receipt_pending", "还有一批未核清，请先查看回执或系统队列。",
                                pending_batch_id=pending)
    if ack:
        previous = db.execute("SELECT workspace FROM batches WHERE id=?", (ack,)).fetchone()
        if (ack == bid or (previous and (previous["workspace"] != ws or not pending))
                or db.execute("SELECT 1 FROM acknowledgements WHERE batch=?", (ack,)).fetchone()):
            raise _PrintBlocked("batch_ack_stale", "待核回执已变化，请刷新后再操作。")
        # 同事务替换；即使旧请求尚未到达，也不能在用户另开一批之后迟到启动。
        db.execute("INSERT INTO acknowledgements VALUES(?)", (ack,))


def _print_guard(db, ws, bid, digest, retry):
    batch = db.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
    if not batch:
        if retry:
            raise _PrintBlocked("not_found", "未查到原始批次，禁止重试。")
        return []
    if batch["workspace"] != ws or batch["digest"] != digest:
        raise _PrintBlocked("batch_conflict", "该批号已用于另一份清单或设置，禁止再次递交。")
    receipt = _print_receipt(db, ws, bid)
    if not retry or batch["running"] or batch["attempt"] != retry or not receipt["can_retry"]:
        reason = "duplicate_running" if receipt["status"] == "running" else "duplicate_submitted"
        raise _PrintBlocked(reason, "该批次已有回执，未重复递交。", receipt=receipt,
                            previous_results=receipt["results"])
    return [(j["slot"], j["idx"], j["set_no"]) for j in _print_latest(db, bid).values()
            if j["state"] == "failed"]


def _print_one(options, target, copies):
    """lp 退出不等于设备出纸。结果不明确时宁可让用户核查队列，也不能重复出纸。"""
    cmd = ["lp", "-d", options["printer"], "-n", str(copies), "-o", "media=" + options["media"],
           "-o", "sides=" + options["duplex"], "--", str(target)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=30,
                              env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired:
        return "unknown", "", "等待队列回执超时，请先核查队列。"
    except (FileNotFoundError, PermissionError):
        return "failed", "", "无法启动 lp，请检查本机打印服务。"
    except Exception:
        return "unknown", "", "未获取到可靠回执，请先核查队列。"
    match = re.search(r"\brequest id is\s+(\S+-\d+)\b", proc.stdout or "", re.I)
    if proc.returncode == 0 and match:
        return "sent", match.group(1), ""
    detail = (proc.stderr or proc.stdout or "").strip().replace(str(target), target.name)[:220]
    # 只有确认未接收的错误才开放补打。无回执、负退出码、断联/超时等都不能推断为未送达。
    rejected = re.search(r"does not exist|unknown (?:printer|destination)|not accepting jobs|"
                         r"rejected|access denied|permission denied|not authorized|"
                         r"unsupported (?:document|file)|no such file|file is empty|明确拒绝", detail, re.I)
    if proc.returncode > 0 and not match and rejected:
        return "failed", "", detail
    return "unknown", match.group(1) if match else "", detail or "未收到可核对的队列作业号。"


def _print_dispatch(db, bid, options, targets, slots, attempt):
    for slot, idx, _ in slots:
        params = (bid, attempt, slot)
        # 先记下即将递交的唯一作业；网络中断或进程崩溃时绝不把它重新当作待打印。
        with db:
            db.execute("UPDATE jobs SET state='dispatching' WHERE batch=? AND attempt=? AND slot=?", params)
        copies = options["copies"] if options["set_mode"] == "per_file" else 1
        outcome = _print_one(options, targets[idx], copies)
        with db:
            db.execute("""UPDATE jobs SET state=?,job_id=?,detail=?
                          WHERE batch=? AND attempt=? AND slot=?""", outcome + params)
    with db:
        db.execute("UPDATE batches SET running=0 WHERE id=? AND attempt=?", (bid, attempt))


@contextlib.contextmanager
def _print_queue(printer, bid):
    # lp 每份独立提交；同一进程中不能让第二批插进同一队列。CUPS 的其他客户端不受此锁控制。
    queue = printer.split("/", 1)[0].casefold()
    with _PRINT_ACTIVE_LOCK:
        if queue in _PRINT_QUEUES:
            if _PRINT_QUEUES[queue] == bid:
                raise _PrintBlocked("duplicate_running", "同一批次正在递交，请查询原批回执。")
            raise _PrintBlocked("queue_busy", "此打印队列正在递交另一批，当前批次未递交，请稍后再试。")
        _PRINT_QUEUES[queue] = bid
        _PRINT_ACTIVE.add(bid)
    try:
        yield
    finally:
        with _PRINT_ACTIVE_LOCK:
            _PRINT_QUEUES.pop(queue, None)
            _PRINT_ACTIVE.discard(bid)


def _print_submit(body, root):
    bid = body.get("batch_id", "")
    retry = body.get("retry_attempt", 0)
    if not isinstance(bid, str) or type(retry) is not int or retry < 0:
        raise _PrintBlocked("invalid_batch", "批次或重试标识不正确。", 400)
    ws = _workspace_id(root)
    binding = {k: v for k, v in body.items() if k != "retry_attempt"}
    digest = hashlib.sha256(_print_json(binding).encode()).hexdigest()
    with _print_db() as db, tempfile.TemporaryDirectory(prefix="gw_print_batch_") as tmp:
        # 已经递交的批次直接返回原收据，哪怕原件已被移动、服务重启或预览已经过期。
        _print_guard(db, ws, bid, digest, retry)
        items, targets, options = _print_freeze(body, root, Path(tmp))
        with _print_queue(options["printer"], bid):
            attempt = retry + 1
            with db:
                db.execute("BEGIN IMMEDIATE")
                slots = _print_guard(db, ws, bid, digest, retry)
                if retry:
                    db.execute("UPDATE batches SET running=1,attempt=? WHERE id=?", (attempt, bid))
                else:
                    _print_check_pending(db, ws, bid, body)
                    rounds = options["copies"] if options["set_mode"] == "collated_sets" else 1
                    slots = [(n * len(items) + i, i, n + 1) for n in range(rounds) for i in targets]
                    plan = _print_json({"names": [it["filename"] for it in items], "settings": options})
                    db.execute("INSERT INTO batches VALUES(?,?,?,?,1,1)", (bid, ws, digest, plan))
                db.executemany("INSERT INTO jobs VALUES(?,?,?,?,?,'queued',NULL,NULL)",
                               [(bid, slot, attempt, idx, n) for slot, idx, n in slots])
            _print_dispatch(db, bid, options, targets, slots, attempt)
        return _print_receipt(db, ws, bid)


def _print_api(path, body, root):
    if path.endswith("/preflight"):
        return _print_preflight(body, root)
    if path.endswith("/convert-preview"):
        return _print_convert(body, root)
    if path.endswith("/status"):
        with _print_db() as db:
            db.execute("BEGIN")
            ws = _workspace_id(root)
            if not body.get("batch_id"):
                return _print_workspace_receipts(db, ws)
            return _print_receipt(db, ws, str(body["batch_id"]))
    return _print_submit(body, root)


def _spawn_detached_proc(cmd: List[str]) -> None:
    kw: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name != "nt":
        kw["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kw)
    threading.Thread(target=proc.wait, daemon=True, name="local-detached-reaper").start()
_SYNC_RUNNING_LOCK = threading.Lock()
_BG_SYNC_STOP = threading.Event()
_LAST_SYNC_TIME: float = 0.0
_LAST_SYNC_STATS: Dict[str, int] = {"skipped": 1}
_FILE_STAT_SNAPSHOT: Dict[str, Tuple[int, ...]] = {}
_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAIL_MAP: Dict[str, List[float]] = {}
_LOGIN_FAIL_LAST_CLEANUP: float = 0.0
_LAN_IP_LOCK = threading.Lock()
_LAN_IP_CACHE: Tuple[float, str] = (0.0, "")
_WL_RULES_LOCK = threading.Lock()
_WL_RULES_CACHE: Tuple[str, List[Tuple[str, Any]]] = ("", [])
_STATIC_ETAG_CACHE: Dict[str, Tuple[int, int, str]] = {}
MAX_JSON_BODY_BYTES = 64 * 1024 * 1024  # 64 MB
MAX_MULTIPART_BODY_BYTES = 256 * 1024 * 1024  # 256 MB
DEFAULT_AGENT_TOKEN = "gw-local-agent-token"
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}

DOC_LIGHT_COLS = """
    id, task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder, file_type,
    file_size, mtime, content_hash, substr(extracted_text, 1, 240) AS content_preview,
    tags_json, is_starred, is_pinned, created_at, updated_at
"""


def _is_safe_subpath(target_path: Path, base_root: Path) -> bool:
    """严格判断 target_path 是否位于 base_root 目录内部，彻底杜绝同名前缀目录穿越漏洞 (BUG-06)"""
    try:
        t_res = target_path.resolve()
        b_res = base_root.resolve()
        # 隔离区只由服务器事务与离线备份访问；禁止旧版可传相对路径的文件接口绕过索引。
        if t_res != b_res and b_res in t_res.parents and ".gw-delete-recovery" in t_res.relative_to(b_res).parts:
            return False
        if hasattr(t_res, "is_relative_to"):
            return t_res.is_relative_to(b_res)
        return os.path.commonpath([str(t_res), str(b_res)]) == str(b_res)
    except Exception:
        return False


def _cookie_sign_token(role: str, secret_pwd: str, cfg: Dict[str, Any]) -> str:
    salt = str(cfg.get("agent_token") or "gw-workbench-salt")
    msg = f"{role}:{secret_pwd}".encode("utf-8")
    return hmac.new(salt.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _verify_cookie_token(cookie_val: str, role: str, secret_pwd: str, cfg: Dict[str, Any]) -> bool:
    if not cookie_val or not secret_pwd:
        return False
    expected = _cookie_sign_token(role, secret_pwd, cfg)
    return hmac.compare_digest(cookie_val, expected) or hmac.compare_digest(cookie_val, secret_pwd)


def load_config() -> Dict[str, Any]:
    global _CONFIG_CACHE
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _CONFIG_LOCK:
        if CONFIG_PATH.exists():
            try:
                mtime = CONFIG_PATH.stat().st_mtime
                if _CONFIG_CACHE[1] is not None and _CONFIG_CACHE[0] == mtime:
                    return dict(_CONFIG_CACHE[1])
                cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(cfg, dict):
                    merged = {**DEFAULT_CONFIG, **cfg}
                    _CONFIG_CACHE = (mtime, merged)
                    return dict(merged)
            except Exception as e:
                logger.error("Failed to parse config.json (preserving file): %s", e)
                if _CONFIG_CACHE[1] is not None:
                    return dict(_CONFIG_CACHE[1])
                return dict(DEFAULT_CONFIG)
        save_config(dict(DEFAULT_CONFIG))
        return dict(DEFAULT_CONFIG)


def save_config(cfg: Dict[str, Any]) -> None:
    global _CONFIG_CACHE
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cfg_copy = dict(cfg)
    ws_raw = str(cfg_copy.get("workspace_root") or "workspace_files").strip()
    try:
        ws_abs = Path(ws_raw).expanduser().resolve()
        if ws_abs == (BASE_DIR / "workspace_files").resolve():
            cfg_copy["workspace_root"] = "workspace_files"
    except Exception:
        pass
    payload = json.dumps(cfg_copy, ensure_ascii=False, indent=2) + "\n"
    with _CONFIG_LOCK:
        tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(str(tmp_path), str(CONFIG_PATH))
        try:
            _CONFIG_CACHE = (CONFIG_PATH.stat().st_mtime, {**DEFAULT_CONFIG, **cfg_copy})
        except Exception:
            _CONFIG_CACHE = (0.0, None)


def _check_and_prune_rate_limit(client_ip: str, now_t: Optional[float] = None) -> bool:
    """线程安全地检查客户端 IP 是否触发 5 分钟 10 次失败速率限制，并定期清理过期 IP 防止内存泄漏"""
    global _LOGIN_FAIL_LAST_CLEANUP
    t = now_t if now_t is not None else time.time()
    with _LOGIN_FAIL_LOCK:
        if t - _LOGIN_FAIL_LAST_CLEANUP > 60.0 or len(_LOGIN_FAIL_MAP) > 128:
            expired_ips = [
                ip for ip, ts_list in _LOGIN_FAIL_MAP.items()
                if not any(t - ts < 300.0 for ts in ts_list)
            ]
            for ip in expired_ips:
                _LOGIN_FAIL_MAP.pop(ip, None)
            _LOGIN_FAIL_LAST_CLEANUP = t
        fails = [ts for ts in _LOGIN_FAIL_MAP.get(client_ip, []) if t - ts < 300.0]
        if fails:
            _LOGIN_FAIL_MAP[client_ip] = fails
        else:
            _LOGIN_FAIL_MAP.pop(client_ip, None)
        return len(fails) >= 10


def _record_auth_failure(client_ip: str) -> None:
    t = time.time()
    with _LOGIN_FAIL_LOCK:
        fails = [ts for ts in _LOGIN_FAIL_MAP.get(client_ip, []) if t - ts < 300.0]
        fails.append(t)
        _LOGIN_FAIL_MAP[client_ip] = fails


def _clear_auth_failures(client_ip: str) -> None:
    with _LOGIN_FAIL_LOCK:
        _LOGIN_FAIL_MAP.pop(client_ip, None)


def parse_whitelist_rules(raw: Any) -> List[Tuple[str, Any]]:
    """把白名单文本解析成规则列表。每条形如 ("net", ip_network) 或 ("exact", ip_address)。

    支持写法（一行一条，# 开头为注释）：
      172.19.51.*          → 等价于 172.19.51.0/24
      172.19.51.0/24       → CIDR
      172.19.51.69         → 单个 IP
      172.19.51.69/32      → 同上
    无法解析的行直接忽略（不静默扩大放行范围）。
    """
    rules: List[Tuple[str, Any]] = []
    text = str(raw or "")
    for line in re.split(r"[\n,;]+", text):
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if item.startswith("!"):
            continue
        try:
            if "*" in item:
                octets = item.split(".")
                # 只允许形如 a.b.c.* / a.b.* / * 这种尾部通配
                if not all(o == "*" or (o.isdigit() and 0 <= int(o) <= 255) for o in octets):
                    continue
                first_star = next((i for i, o in enumerate(octets) if o == "*"), len(octets))
                # 通配符之后不允许再出现具体数字
                if any(o != "*" for o in octets[first_star:]):
                    continue
                cidr = f"{'.'.join(octets[:first_star])}.{'0.' * (4 - first_star)}".rstrip(".")
                prefix = first_star * 8
                rules.append(("net", ipaddress.ip_network(f"{cidr}/{prefix}", strict=False)))
            elif "/" in item:
                rules.append(("net", ipaddress.ip_network(item, strict=False)))
            else:
                rules.append(("exact", ipaddress.ip_address(item)))
        except ValueError:
            continue
    return rules


def ip_allowed(client_ip: str, cfg: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """判断来源 IP 是否放行。返回 (是否放行, 原因)。

    - 127.0.0.1 / ::1 永远放行（保证本机永远能改回设置）
    - 白名单为空时视为不限制
    - 非 IPv4 地址（IPv6）默认拒绝，除非白名单里显式写了 IPv6 规则
    """
    ip_txt = (client_ip or "").strip()
    if ip_txt in ("127.0.0.1", "::1", "localhost"):
        return True, "本机直连"

    c = cfg or load_config()
    raw_wl = str(c.get("ip_whitelist") or "")
    with _WL_RULES_LOCK:
        global _WL_RULES_CACHE
        if _WL_RULES_CACHE[0] == raw_wl:
            rules = _WL_RULES_CACHE[1]
        else:
            rules = parse_whitelist_rules(raw_wl)
            _WL_RULES_CACHE = (raw_wl, rules)

    # 去掉可能的 IPv6 域后缀，如 ::ffff:172.19.51.3
    try:
        addr = ipaddress.ip_address(ip_txt)
    except ValueError:
        return False, f"无法识别的来源地址 {ip_txt}"

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped

    # 白名单为空 = 不限制，但 IPv6 仍然默认拒绝（除白名单里显式写了 IPv6 规则）
    if not rules:
        if isinstance(addr, ipaddress.IPv6Address):
            return False, "IPv6 访问默认拒绝（白名单为空）"
        return True, "白名单为空（未限制）"

    for kind, target in rules:
        if kind == "net":
            if addr.version == target.version and addr in target:
                return True, f"匹配规则 {target}"
        else:
            if addr == target:
                return True, f"匹配规则 {target}"
    return False, f"{ip_txt} 不在白名单内"


# ---------------- 访问记录（内存环形缓冲，仅本机可读） ----------------
_ACCESS_LOG: List[Dict[str, Any]] = []
_ACCESS_LOG_LOCK = threading.Lock()
_ACCESS_LOG_MAX = 300


def record_access(
    client_ip: str,
    path: str,
    method: str,
    result: str,
    reason: str = "",
) -> None:
    """记一条访问记录。result: allow / block / badpwd / denied。"""
    entry = {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ip": client_ip or "?",
        "method": method or "",
        "path": (path or "")[:180],
        "result": result,
        "reason": (reason or "")[:160],
    }
    with _ACCESS_LOG_LOCK:
        _ACCESS_LOG.append(entry)
        if len(_ACCESS_LOG) > _ACCESS_LOG_MAX:
            del _ACCESS_LOG[: len(_ACCESS_LOG) - _ACCESS_LOG_MAX]


def get_access_log(limit: int = 100) -> List[Dict[str, Any]]:
    with _ACCESS_LOG_LOCK:
        items = list(_ACCESS_LOG)
    return items[-max(1, min(limit, _ACCESS_LOG_MAX)):][::-1]


WORKSPACE_MARKER = ".gw-workspace-id"
_WORKSPACE_BINDING = None  # (数据库绝对路径，资料根目录，标识)。仅在初始化/重新定位时切换。


class WorkspaceUnavailable(RuntimeError):
    """不能确认资料库身份时保留原始资料及数据库，不切换到回退目录。"""


def _workspace_path(cfg: Dict[str, Any]) -> Path:
    raw = str(cfg.get("workspace_root") or "").strip() or "workspace_files"
    try:
        root = Path(raw).expanduser()
        return (root if root.is_absolute() else BASE_DIR / root).resolve()
    except (OSError, RuntimeError, ValueError) as e:
        raise WorkspaceUnavailable("无法读取资料库路径，请检查挂载点。") from e


def _workspace_marker(root: Path) -> str:
    marker = root / WORKSPACE_MARKER
    try:
        if marker.is_symlink():
            raise WorkspaceUnavailable("资料库标识不是普通文件。")
        with marker.open("r", encoding="ascii") as stream:
            return stream.read(80).strip()
    except (OSError, UnicodeError):
        return ""


def _check_workspace_contents(conn: sqlite3.Connection, root: Path) -> None:
    # 仅首次旧库绑定、显式迁移时执行。仅带走标识而漏掉资料不能触发清理。
    for table in ("tasks", "archives", "important_records"):
        for row in conn.execute(f"SELECT folder_rel_path FROM {table} WHERE folder_rel_path != ''"):
            if not (root / row[0]).is_dir():
                raise WorkspaceUnavailable("原事项或存档目录不完整，请确认已挂载或完整还原资料库。")
    for row in conn.execute("SELECT rel_path FROM documents WHERE rel_path != ''"):
        if not (root / row[0]).is_file():
            raise WorkspaceUnavailable("资料库缺少已登记的原件，未切换路径。请核对完整备份。")


def _bind_workspace(conn: sqlite3.Connection, cfg: Dict[str, Any]) -> Tuple[Path, Path, str]:
    root = _workspace_path(cfg)
    conn.execute("CREATE TABLE IF NOT EXISTS workspace_delete_batches ("
                 "id TEXT PRIMARY KEY, identity TEXT NOT NULL, committed_at TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS workspace_detached ("
                 "kind TEXT NOT NULL, owner_id INTEGER NOT NULL, rel_path TEXT NOT NULL, digest TEXT NOT NULL, "
                 "snapshot TEXT NOT NULL, PRIMARY KEY(kind,owner_id), UNIQUE(kind,rel_path))")
    conn.execute("CREATE TABLE IF NOT EXISTS workspace_readme_versions ("
                 "kind TEXT NOT NULL, owner_id INTEGER NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(kind,owner_id))")
    conn.execute("CREATE TABLE IF NOT EXISTS workspace_identity ("
                 "singleton INTEGER PRIMARY KEY CHECK(singleton=1), workspace_id TEXT NOT NULL, root_path TEXT NOT NULL)")
    row = conn.execute("SELECT workspace_id, root_path FROM workspace_identity WHERE singleton=1").fetchone()
    if row:
        identity = row["workspace_id"]
        if not identity or _workspace_marker(root) != identity:
            raise WorkspaceUnavailable("资料库离线或标识不匹配，已暂停写入与同步。请重新挂载或定位原资料库（含 .gw-workspace-id）。")
        if Path(row["root_path"]) != root:
            _check_workspace_contents(conn, root)
            conn.execute("UPDATE workspace_identity SET root_path=? WHERE singleton=1", (str(root),))
    else:
        _check_workspace_contents(conn, root)
        root.mkdir(parents=True, exist_ok=True)
        marker = root / WORKSPACE_MARKER
        identity = os.urandom(16).hex()
        try:
            with marker.open("x", encoding="ascii") as stream:
                stream.write(identity + "\n")
        except FileExistsError as e:
            raise WorkspaceUnavailable("该目录已属于另一数据库，请恢复配套数据库和资料库，不要删除标识文件。") from e
        conn.execute("INSERT INTO workspace_identity VALUES (1,?,?)", (identity, str(root)))
    return (DB_PATH.resolve(), root, identity)


def get_workspace_root(cfg: Optional[Dict[str, Any]] = None) -> Path:
    root = _workspace_path(cfg or load_config())
    binding = _WORKSPACE_BINDING
    if not binding or binding[:2] != (DB_PATH.resolve(), root) or _workspace_marker(root) != binding[2]:
        raise WorkspaceUnavailable("资料库未连接，已暂停写入和同步。请在本机重新挂载或定位完整资料库。")
    return root


def workspace_is_available() -> bool:
    try:
        get_workspace_root()
        return True
    except WorkspaceUnavailable:
        return False


def _save_settings_with_workspace(cfg: Dict[str, Any]) -> None:
    global _WORKSPACE_BINDING, _FILE_STAT_SNAPSHOT, _LAST_SYNC_TIME
    # 与同步保持相同锁顺序。先校验，失败时配置、数据库和旧的绑定均不变。
    with _SYNC_RUNNING_LOCK, DB_LOCK:
        previous = load_config()
        with db_conn() as conn:
            binding = _bind_workspace(conn, cfg)
            try:
                save_config(cfg)
                conn.commit()
            except Exception:
                save_config(previous)
                raise
        if binding != _WORKSPACE_BINDING:
            _WORKSPACE_BINDING = binding
            with _SYNC_STATE_LOCK:
                _FILE_STAT_SNAPSHOT = {}
                _LAST_SYNC_TIME = 0.0
            with _STATIC_DIR_SNAP_LOCK:
                _STATIC_DIR_SNAP_CACHE.clear()


def ensure_category_dir(ws_root: Path, cat_name: str, scope: str = "task", *, batch=None) -> Path:
    safe_cat = sanitize_filename(cat_name)
    if scope == "archive":
        cat_dir = ws_root / ARCHIVE_ROOT_DIRNAME / safe_cat
    elif scope == "record":
        cat_dir = ws_root / RECORD_ROOT_DIRNAME / safe_cat
    else:
        cat_dir = ws_root / safe_cat
    gitkeep = cat_dir / ".gitkeep"
    if batch is not None:
        if cat_dir.is_symlink() or not _is_safe_subpath(cat_dir, ws_root) or cat_dir == ws_root:
            raise ReadmeConflict("目标分类目录不可用，请刷新核对。")
        if not cat_dir.parent.is_dir():
            batch.directory(cat_dir.parent)
        batch.directory(cat_dir)
        if not gitkeep.exists() and not gitkeep.is_symlink():
            batch.create(gitkeep, b"")
        return cat_dir
    cat_dir.mkdir(parents=True, exist_ok=True)
    if not gitkeep.exists():
        try:
            gitkeep.write_text("", encoding="utf-8")
        except Exception:
            pass
    return cat_dir


def get_lan_ip() -> str:
    global _LAN_IP_CACHE
    now_t = time.time()
    with _LAN_IP_LOCK:
        if _LAN_IP_CACHE[1] and (now_t - _LAN_IP_CACHE[0]) < 60.0:
            return _LAN_IP_CACHE[1]
    ip = "127.0.0.1"
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
    with _LAN_IP_LOCK:
        _LAN_IP_CACHE = (now_t, ip)
    return ip


def _bounded_component(stem: str, suffix: str = "", counter: Optional[int] = None,
                       dest_dir: Optional[Path] = None) -> str:
    """按文件系统字节限长，始终给重名序号、扩展名留位置，不切断 UTF-8 字符。"""
    tail = (f"_{counter}" if counter is not None else "") + suffix
    capacity = 255
    if dest_dir is not None and hasattr(os, "pathconf"):
        try:
            name_max = os.pathconf(str(dest_dir), "PC_NAME_MAX")
            if name_max > 0:
                capacity = min(name_max, capacity)
        except (OSError, ValueError):
            pass
    # Windows 文件名以 UTF-16 计数；同时遵守 UTF-8 字节上限，便于整库迁回麒麟。
    path_units = None
    if os.name == "nt" and dest_dir is not None:
        prefix = str(dest_dir.absolute()) + os.sep
        path_units = 259 - len(prefix.encode("utf-16-le")) // 2
    stem = stem[:max(1, 85 - len(tail))].rstrip(". ")
    while stem:
        candidate = stem + tail
        if (len(candidate.encode("utf-8")) <= capacity and
                (path_units is None or len(candidate.encode("utf-16-le")) // 2 <= path_units)):
            return candidate
        stem = stem[:-1].rstrip(". ")
    raise ValueError("保存路径太长，请缩短上级目录名称后重试")


def task_attachment_name(name: str) -> str:
    """角色由 documents.doc_role 记录。仅在新建副本或主动重命名时去除历史标记。"""
    clean = re.sub(r"^(?:(?:\[(?:来文|材料)\]|【(?:来文|材料)】)_)+", "", name.strip())
    if clean != name.strip() and (not clean or clean.startswith(".")):
        clean = "未命名" + (Path(name).suffix or "")
    return sanitize_filename(clean)


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    if cleaned in ("", ".", ".."):
        return "未命名"
    ext = Path(cleaned).suffix
    suffix = ext if len(ext) <= 15 else ""
    stem = cleaned[:-len(suffix)] if suffix else cleaned
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = "_" + stem
    return _bounded_component(stem, suffix)


def _safe_destination(dest_dir: Path, filename: str, counter: Optional[int] = None) -> Path:
    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix
    suffix = ext if len(ext) <= 15 else ""
    stem = safe_name[:-len(suffix)] if suffix else safe_name
    return dest_dir / _bounded_component(stem, suffix, counter, dest_dir)


def resolve_unique_dest_path(dest_dir: Path, filename: str, incoming_bytes: Optional[bytes] = None) -> Path:
    """防止同名文件静默覆盖"""
    candidate = _safe_destination(dest_dir, filename)
    if not candidate.exists():
        return candidate

    if incoming_bytes is not None and candidate.is_file():
        try:
            if candidate.stat().st_size == len(incoming_bytes):
                if hashlib.md5(candidate.read_bytes()).hexdigest() == hashlib.md5(incoming_bytes).hexdigest():
                    return candidate
        except Exception:
            pass

    counter = 2
    while True:
        alt = _safe_destination(dest_dir, filename, counter)
        if not alt.exists():
            return alt
        if incoming_bytes is not None and alt.is_file():
            try:
                if alt.stat().st_size == len(incoming_bytes) and hashlib.md5(alt.read_bytes()).hexdigest() == hashlib.md5(incoming_bytes).hexdigest():
                    return alt
            except Exception:
                pass
        counter += 1


def get_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


@contextlib.contextmanager
def db_conn():
    """统一数据库连接上下文管理器：异常自动 rollback，finally 必然 close，杜绝连接与锁泄漏"""
    conn = get_db()
    try:
        yield conn
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _cjk_segment_for_fts(text: str) -> str:
    """
    为 SQLite FTS5 (unicode61) 提供零依赖中文字符二元切分 (Bigram) + 数字编号词元 + 原词混合索引流
    修复 BUG-03：确保像 11.17、2026、G204 这样的数字/日期编号与中文双字词同时被索引！
    """
    if not text:
        return ""
    tokens: List[str] = [text]
    for num_tok in re.findall(r"[A-Za-z0-9]+(?:[\.\-][A-Za-z0-9]+)*", text):
        tokens.append(num_tok)
        if "." in num_tok:
            tokens.append(num_tok.replace(".", "_"))
    for cjk_run in re.findall(r"[\u4e00-\u9fa5]{2,}", text):
        n = len(cjk_run)
        for i in range(n - 1):
            tokens.append(cjk_run[i : i + 2])
    return " ".join(tokens)


def _build_fts_match_expr(keywords: List[str], join_op: str = "AND") -> str:
    """
    将用户输入的多关键词转化为 FTS5 MATCH 查询表达式
    修复 BUG-03：同时提取关键词中的英数编号词元（如 11.17）与中文 Bigram，不再因含中文而丢弃数字前缀！
    """
    clauses = []
    for kw in keywords:
        clean_kw = re.sub(r'["\'()*+:\^?\\]+', " ", kw).strip()
        if not clean_kw:
            continue
        cjk_runs = re.findall(r"[\u4e00-\u9fa5]{2,}", clean_kw)
        alnum_runs = re.findall(r"[A-Za-z0-9]+(?:[\.\-][A-Za-z0-9]+)*", clean_kw)
        if cjk_runs or alnum_runs:
            for ar in alnum_runs:
                if "." in ar:
                    clauses.append(f'"{ar.replace(".", "_")}"*')
                else:
                    clauses.append(f'"{ar}"*')
            for run in cjk_runs:
                for i in range(len(run) - 1):
                    bg = run[i : i + 2]
                    clauses.append(f'"{bg}"')
        else:
            # 单个汉字或特殊短词
            for part in clean_kw.split():
                if not re.match(r"^[\u4e00-\u9fa5]$", part):
                    clauses.append(f'"{part}"*')
    seen = set()
    uniq = []
    for c in clauses:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    if not uniq:
        return ""
    return f" {join_op} ".join(uniq)


# 版本状态保存在当前工作库，而不是共用 config.json；回滚业务事务时版本也回滚。
_FTS_VERSION = 4
_FTS_INSERT = (
    "INSERT OR REPLACE INTO documents_fts "
    "(rowid,doc_id,filename,category,tags,extracted_text) VALUES (?,?,?,?,?,?)"
)


def _init_workbench_state(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS workbench_state ("
        "id INTEGER PRIMARY KEY CHECK(id=1), generation TEXT NOT NULL, "
        "revision INTEGER NOT NULL DEFAULT 0, fts_version INTEGER NOT NULL DEFAULT 0, "
        "categories_seeded INTEGER NOT NULL DEFAULT 0)"
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(workbench_state)").fetchall()}
    if "categories_seeded" not in cols:
        conn.execute("ALTER TABLE workbench_state ADD COLUMN categories_seeded INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "INSERT OR IGNORE INTO workbench_state(id,generation) VALUES(1,lower(hex(randomblob(12))))"
    )
    # 表名、操作名来自固定清单；触发器也覆盖 CLI、后台派生和落盘反向同步。
    for table in ("tasks", "documents", "archives", "important_records", "schedules",
                  "agent_memories", "memory_meta", "recurring_rules", "custom_categories"):
        for action in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS gw_revision_{table}_{action} "
                f"AFTER {action} ON {table} BEGIN "
                "UPDATE workbench_state SET revision=revision+1 WHERE id=1; END"
            )


def _state_revision(conn: sqlite3.Connection, cfg: Dict[str, Any], can_edit: bool,
                    categories: Optional[Tuple[List[str], List[str], List[str]]] = None) -> str:
    row = conn.execute("SELECT generation,revision,fts_version FROM workbench_state WHERE id=1").fetchone()
    # 文件夹的增删不一定落到业务表，配置和日期也会改变首页；仅使用公开配置字段。
    if categories is None:
        categories = (list_physical_categories("task"), list_physical_categories("archive"),
                      list_physical_categories("record"))
    view = [date.today().isoformat(), can_edit, categories, cfg.get("port"), cfg.get("lan_notice"),
            cfg.get("prefix_archived_folder"), bool(cfg.get("ai_api_base"))]
    if can_edit:
        view.extend(cfg.get(k) for k in ("workspace_root", "ai_model", "ai_api_base",
                                          "xkl_gw_cli", "ip_whitelist", "default_org_name"))
    digest = hashlib.sha256(json.dumps(view, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    return f"{row[0]}:{row[1]}:{row[2]}:{digest}"


def _has_fts(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT fts_version FROM workbench_state WHERE id=1").fetchone()
    return bool(row and row[0] == _FTS_VERSION)


def _fts_values(row: sqlite3.Row) -> Tuple[Any, ...]:
    return (row["id"], row["id"], *(_cjk_segment_for_fts(row[name] or "") for name in
            ("filename", "category", "tags_json", "extracted_text")))


def _disable_fts(conn: sqlite3.Connection, exc: Exception) -> None:
    # 不在索引不完整时返回“部分正确”的结果：立即降级，下一次初始化再整体重建。
    conn.execute("UPDATE workbench_state SET fts_version=0 WHERE id=1")
    logger.warning("FTS5 不可用，已切换到逐字检索；下次启动将重试建索引：%s", exc)


def _init_fts(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.execute("SAVEPOINT gw_fts_migration")
    try:
        cur.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5("
            "doc_id UNINDEXED,filename,category,tags,extracted_text,tokenize='unicode61')"
        )
        # 旧库 rowid 可能与 doc_id 不同。即使总行数相等也要检查一一映射。
        if (not _has_fts(conn)
                or cur.execute("SELECT (SELECT COUNT(*) FROM documents_fts) != "
                               "(SELECT COUNT(*) FROM documents)").fetchone()[0]
                or cur.execute("SELECT 1 FROM documents_fts f LEFT JOIN documents d ON d.id=f.rowid "
                               "WHERE d.id IS NULL OR f.doc_id IS NOT d.id LIMIT 1").fetchone()):
            cur.execute("DELETE FROM documents_fts")
            rows = conn.execute("SELECT id,filename,category,tags_json,extracted_text FROM documents")
            cur.executemany(_FTS_INSERT, (_fts_values(r) for r in rows))
            cur.execute("UPDATE workbench_state SET fts_version=? WHERE id=1", (_FTS_VERSION,))
    except sqlite3.Error as exc:
        cur.execute("ROLLBACK TO gw_fts_migration")
        _disable_fts(conn, exc)
    finally:
        cur.execute("RELEASE gw_fts_migration")


def _delete_fts_doc(conn: sqlite3.Connection, doc_id: int) -> None:
    if not _has_fts(conn):
        return
    try:
        conn.execute("DELETE FROM documents_fts WHERE rowid=?", (doc_id,))
    except sqlite3.Error as exc:
        _disable_fts(conn, exc)


def _sync_fts_doc(conn: sqlite3.Connection, doc_id: int) -> None:
    if not _has_fts(conn):
        return
    row = conn.execute(
        "SELECT id,filename,category,tags_json,extracted_text FROM documents WHERE id=?", (doc_id,)
    ).fetchone()
    if row is None:
        _delete_fts_doc(conn, doc_id)
        return
    try:
        conn.execute(_FTS_INSERT, _fts_values(row))
    except sqlite3.Error as exc:
        _disable_fts(conn, exc)


# 只补可根据固定默认值无损还原的旧版字段；不可推断的主键、路径和正文不做重建。
_LEGACY_COLUMNS = {
    "tasks": {
        "deadline_time": "TEXT DEFAULT ''", "received_date": "TEXT DEFAULT ''",
        "short_title": "TEXT DEFAULT ''", "followup_json": "TEXT DEFAULT ''",
        "is_pinned": "INTEGER DEFAULT 0", "is_collapsed": "INTEGER DEFAULT 0",
        "completed_at": "TEXT DEFAULT ''", "recurring_id": "INTEGER DEFAULT NULL",
        "folder_rel_path": "TEXT DEFAULT ''", "readme_mtime": "REAL DEFAULT 0",
    },
    "documents": {
        "archive_id": "INTEGER DEFAULT NULL REFERENCES archives(id) ON DELETE SET NULL",
        "record_id": "INTEGER DEFAULT NULL REFERENCES important_records(id) ON DELETE SET NULL",
        "content_hash": "TEXT DEFAULT ''", "role_locked": "INTEGER DEFAULT 0",
        "sub_folder": "TEXT DEFAULT ''", "is_starred": "INTEGER DEFAULT 0",
        "is_pinned": "INTEGER DEFAULT 0", "tags_json": "TEXT DEFAULT '[]'",
    },
    "archives": {
        "is_quick": "INTEGER NOT NULL DEFAULT 0",
        "linked_task_id": "INTEGER REFERENCES tasks(id) ON DELETE SET NULL",
        "linked_record_id": "INTEGER REFERENCES important_records(id) ON DELETE SET NULL",
        "is_pinned": "INTEGER DEFAULT 0", "readme_mtime": "REAL DEFAULT 0",
        "tags_json": "TEXT DEFAULT '[]'",
    },
    "important_records": {
        "archive_date": "TEXT DEFAULT ''",
        "linked_task_id": "INTEGER REFERENCES tasks(id) ON DELETE SET NULL",
        "is_pinned": "INTEGER DEFAULT 0", "sort_order": "INTEGER DEFAULT 0",
        "primary_doc_id": "INTEGER DEFAULT NULL", "readme_mtime": "REAL DEFAULT 0",
        "tags_json": "TEXT DEFAULT '[]'",
    },
}


def _upgrade_base_schema(cur: sqlite3.Cursor) -> None:
    # DDL 标识符和声明仅来自上方固定映射，不接受用户输入。
    for table, columns in _LEGACY_COLUMNS.items():
        present = {row[1] for row in cur.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in present:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def init_db() -> None:
    global _WORKSPACE_BINDING
    if sqlite3.sqlite_version_info < (3, 24, 0):
        raise RuntimeError("需要 SQLite 3.24.0 或更高版本（含 UPSERT 支持），当前为 " + sqlite3.sqlite_version)
    cfg = load_config()
    with DB_LOCK:
        with db_conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            cur = conn.cursor()
            cur.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    source_channel TEXT DEFAULT '上级来文',
                    doc_number TEXT DEFAULT '',
                    issuing_org TEXT DEFAULT '',
                    priority TEXT DEFAULT '普通',
                    deadline TEXT DEFAULT '',
                    category TEXT DEFAULT '02_省及潍坊来文',
                    summary TEXT DEFAULT '',
                    raw_notice_text TEXT DEFAULT '',
                    checklist_json TEXT DEFAULT '[]',
                    progress_json TEXT DEFAULT '[]',
                    status TEXT DEFAULT 'in_progress',
                    is_pinned INTEGER DEFAULT 0,
                    is_collapsed INTEGER DEFAULT 0,
                    completed_at TEXT DEFAULT '',
                    recurring_id INTEGER DEFAULT NULL,
                    folder_rel_path TEXT DEFAULT '',
                    readme_mtime REAL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                -- 回执与事项同时提交；删除事项仍保留已使用的操作号，防止旧请求将其复活。
                CREATE TABLE IF NOT EXISTS task_create_receipts (
                    operation_id TEXT PRIMARY KEY,
                    payload_hash TEXT NOT NULL,
                    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS archives (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    archive_date TEXT NOT NULL,
                    category TEXT DEFAULT '未分类',
                    notes_md TEXT DEFAULT '',
                    tags_json TEXT DEFAULT '[]',
                    is_pinned INTEGER DEFAULT 0,
                    folder_rel_path TEXT NOT NULL UNIQUE,
                    readme_mtime REAL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS important_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    category TEXT DEFAULT '未分类',
                    content_md TEXT DEFAULT '',
                    tags_json TEXT DEFAULT '[]',
                    primary_doc_id INTEGER DEFAULT NULL,
                    is_pinned INTEGER DEFAULT 0,
                    sort_order INTEGER DEFAULT 0,
                    folder_rel_path TEXT NOT NULL UNIQUE,
                    readme_mtime REAL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS custom_categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    name TEXT NOT NULL,
                    sort_order INTEGER DEFAULT 0,
                    UNIQUE(scope, name)
                );

                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER,
                    archive_id INTEGER DEFAULT NULL,
                    record_id INTEGER DEFAULT NULL,
                    filename TEXT NOT NULL,
                    rel_path TEXT NOT NULL UNIQUE,
                    category TEXT DEFAULT '02_省及潍坊来文',
                    doc_role TEXT DEFAULT 'incoming',
                    sub_folder TEXT DEFAULT '',
                    file_type TEXT DEFAULT '',
                    file_size INTEGER DEFAULT 0,
                    mtime REAL DEFAULT 0,
                    extracted_text TEXT DEFAULT '',
                    tags_json TEXT DEFAULT '[]',
                    is_starred INTEGER DEFAULT 0,
                    is_pinned INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    content_hash TEXT DEFAULT '',
                    role_locked INTEGER DEFAULT 0,
                    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL,
                    FOREIGN KEY(archive_id) REFERENCES archives(id) ON DELETE SET NULL,
                    FOREIGN KEY(record_id) REFERENCES important_records(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS recurring_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title_template TEXT NOT NULL,
                    category TEXT DEFAULT '02_省及潍坊来文',
                    source_channel TEXT DEFAULT '上级来文',
                    issuing_org TEXT DEFAULT '',
                    priority TEXT DEFAULT '重要',
                    freq_type TEXT DEFAULT 'weekly',
                    freq_value INTEGER DEFAULT 4,
                    deadline_offset_days INTEGER DEFAULT 1,
                    summary TEXT DEFAULT '',
                    checklist_json TEXT DEFAULT '[]',
                    reference_doc_id INTEGER DEFAULT NULL,
                    enabled INTEGER DEFAULT 1,
                    last_spawned_period TEXT DEFAULT '',
                    last_spawned_at TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )
            # executescript 会隐式提交已有事务。先补列，再逐条建索引；
            # 任一失败由 db_conn 回滚整个基础表迁移，避免留下半升级状态。
            _upgrade_base_schema(cur)
            cur.execute("CREATE TABLE IF NOT EXISTS archive_create_receipts("
                        "operation_id TEXT PRIMARY KEY,archive_id INTEGER NOT NULL,payload_hash TEXT NOT NULL)")
            cur.execute("CREATE TABLE IF NOT EXISTS task_write_receipts("
                        "operation_id TEXT PRIMARY KEY,task_id INTEGER NOT NULL,payload_hash TEXT NOT NULL)")
            cur.execute("UPDATE tasks SET received_date=substr(created_at,1,10) "
                        "WHERE COALESCE(received_date,'')='' AND length(created_at)>=10")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_category ON tasks(category)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_pinned_id ON tasks(is_pinned DESC, id DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_recurring ON tasks(recurring_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_folder ON tasks(folder_rel_path)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_task_id ON documents(task_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_category ON documents(category)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_role ON documents(doc_role)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_task_role ON documents(task_id, doc_role)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_mtime ON documents(mtime)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_archives_cat ON archives(category)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_archives_pinned_date ON archives(is_pinned DESC, archive_date DESC, id DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_records_cat ON important_records(category)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_records_title ON important_records(title)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_records_pinned_sort ON important_records(is_pinned DESC, sort_order ASC, id DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_archive_id ON documents(archive_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_record_id ON documents(record_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_starred_id ON documents(is_starred DESC, id DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_content_hash ON documents(content_hash)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_docs_task_subfolder ON documents(task_id, sub_folder)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status_deadline ON tasks(status, deadline)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at DESC)")
            if cur.execute("PRAGMA user_version").fetchone()[0] == 0:
                cur.execute("PRAGMA user_version = 1")
            conn.commit()
            init_memory_tables(conn)
            init_schedule_tables(conn)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS recurring_spawns (
                    rule_id INTEGER NOT NULL REFERENCES recurring_rules(id) ON DELETE CASCADE,
                    period TEXT NOT NULL,
                    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                    PRIMARY KEY(rule_id, period)
                )
            """)

            task_batch_undo.init(conn)
            _init_workbench_state(conn)
            _init_fts(conn)
            conn.commit()

    try:
        with DB_LOCK, db_conn() as conn:
            binding = _bind_workspace(conn, cfg)
            conn.commit()
            _WORKSPACE_BINDING = binding
        ws_root = get_workspace_root(cfg)
    except (WorkspaceUnavailable, OSError) as e:
        _WORKSPACE_BINDING = None
        logger.error("工作区未连接，保留数据库，等待本机重新定位：%s", e)
        return
    with DB_LOCK, db_conn() as conn:
        pending_recovery = _recover_uncommitted_isolations(conn, ws_root, binding[2])
        if pending_recovery:
            _DELETE_RECOVERY_BLOCKED[ws_root] = pending_recovery
        else:
            _DELETE_RECOVERY_BLOCKED.pop(ws_root, None)
            _repair_library_attachment_indexes(conn, ws_root)
        conn.commit()
    # 资料分类只随用户操作创建。保留既有目录、附件路径和外部脚本使用的 ID。
    for dirname in (ARCHIVE_ROOT_DIRNAME, RECORD_ROOT_DIRNAME):
        (ws_root / dirname).mkdir(parents=True, exist_ok=True)
    # 4.2.0: 仅在全新空工作区首次初始化预设业务分类；既有工作区或删空后重启绝不复活模板目录。
    with DB_LOCK, db_conn() as conn:
        row = conn.execute("SELECT categories_seeded FROM workbench_state WHERE id=1").fetchone()
        seeded = bool(row and row[0])
        if not seeded:
            existing_dirs = [
                d.name for d in ws_root.iterdir()
                if d.is_dir() and not d.name.startswith(".") and d.name not in RESERVED_TOP_DIRS
            ]
            has_data = (
                conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] > 0
                or conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] > 0
            )
            if not existing_dirs and not has_data:
                for cat in DEFAULT_CATEGORIES:
                    ensure_category_dir(ws_root, cat, scope="task")
            conn.execute("UPDATE workbench_state SET categories_seeded=1 WHERE id=1")
            conn.commit()


def list_physical_categories(scope: str = "task") -> List[str]:
    ws_root = get_workspace_root()
    if scope in ("archive", "record"):
        base = ws_root / (ARCHIVE_ROOT_DIRNAME if scope == "archive" else RECORD_ROOT_DIRNAME)
        if not base.is_dir():
            return []
        return sorted(d.name for d in base.iterdir() if d.is_dir() and not d.name.startswith("."))
    else:
        if not ws_root.is_dir():
            return []
        dirs = [
            d.name for d in ws_root.iterdir()
            if d.is_dir() and not d.name.startswith(".") and d.name not in RESERVED_TOP_DIRS
        ]
        dirs.sort()
        return dirs


def get_fallback_task_category() -> str:
    """动态取首个现有业务分类；若工作区无任何业务目录则落入未分类，绝不复活预设目录。"""
    cats = list_physical_categories(scope="task")
    return cats[0] if cats else "未分类"


# ==================== 物理目录说明文件双向读写引擎 ====================
_README_SPECS = {
    "tasks": ("00_事项要求与进展.md", "gw_task_id"),
    "archives": ("00_存档说明与纪要.md", "gw_archive_id"),
    "important_records": ("00_重要事项内容.md", "gw_record_id"),
}


class ReadmeConflict(RuntimeError):
    """说明文件有尚未合并的本地修改；不能用旧的网页内容覆写。"""


def _remember_readme(conn, table, owner, digest):
    conn.execute("INSERT OR REPLACE INTO workspace_readme_versions(kind,owner_id,digest) VALUES (?,?,?)",
                 (table, owner, digest))


def _readme_pending(conn, table, row, path, digest):
    saved = conn.execute("SELECT digest FROM workspace_readme_versions WHERE kind=? AND owner_id=?",
                         (table, row["id"])).fetchone()
    if saved:
        return saved[0] != digest
    # 升级前只记录了 0.01s 精度的 mtime；首次确认后不再用宽松的时间差判断。
    mtime = path.stat().st_mtime
    if row["readme_mtime"] in (mtime, round(mtime, 2)):
        _remember_readme(conn, table, row["id"], digest)
        return False
    return True


def _readme_digest(path):
    with path.open("rb") as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def _import_readme(conn, table, row, path, *, strict=False):
    """只认同一个实体的说明文件。反向解析与联动要么全成，要么全部回滚。"""
    if not path.is_file():
        return False
    try:
        digest = _readme_digest(path)
        if not _readme_pending(conn, table, row, path, digest):
            return False
        if _extract_anchor_id(path, _README_SPECS[table][1]) != row["id"]:
            raise ReadmeConflict("本地说明文件的编号与当前记录不一致，未覆盖文件。")
        parse = {"tasks": _parse_and_reverse_sync_readme,
                 "archives": _parse_and_reverse_sync_archive_readme,
                 "important_records": _parse_and_reverse_sync_record_readme}[table]
        if not conn.in_transaction:
            conn.execute("BEGIN")
        conn.execute("SAVEPOINT import_readme")
        try:
            if not parse(conn, row["id"], path) or _readme_digest(path) != digest:
                raise ReadmeConflict("本地说明文件正在编辑或格式异常，未覆盖文件。")
            _remember_readme(conn, table, row["id"], digest)
        except Exception:
            conn.execute("ROLLBACK TO import_readme")
            raise
        finally:
            conn.execute("RELEASE import_readme")
        return True
    except (OSError, ReadmeConflict) as e:
        if strict:
            raise ReadmeConflict("本地说明文件已变动或暂不可用。请先核对原件并同步，再重试。") from e
        logger.warning("跳过无法安全同步的说明文件 %s：%s", path, e)
        return False


def _before_readme_edit(conn, table, row, body):
    """先导入本地编辑；只合并不同字段和追加操作，同一字段冲突保留磁盘原件。"""
    path = get_workspace_root() / row["folder_rel_path"] / _README_SPECS[table][0]
    if not _import_readme(conn, table, row, path, strict=True):
        return row
    latest = conn.execute(f"SELECT * FROM {table} WHERE id=?", (row["id"],)).fetchone()
    fields = set(body) & set(row.keys())
    if table == "tasks":
        if any(k.endswith("progress") and k != "append_progress" for k in body) or "progress_logs" in body:
            fields.add("progress_json")
        if any("check" in k and k != "append_check_text" for k in body):
            fields.add("checklist_json")
    if table == "important_records" and "content" in body:
        fields.add("content_md")
    if any(row[key] != latest[key] and latest[key] != body.get(key) for key in fields):
        raise ReadmeConflict("本地与网页同时修改了相同内容。已保留本地原件，请先同步并核对后再保存。")
    return latest


def _write_readme(conn, table, row, path, lines, batch=None):
    data = ("\n".join(lines) + "\n").encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=str(path.parent), prefix=".gw-note-", delete=False) as tmp:
            temp_path = Path(tmp.name)
            tmp.write(data)
        previous = None
        if path.exists():
            if batch is not None:
                previous = path.read_bytes()
                current = hashlib.sha256(previous).hexdigest()
            else:
                current = _readme_digest(path)
            if _readme_pending(conn, table, row, path, current):
                # 关联附件变化无需替换尚未导入的本地说明，下一次同步优先读原件。
                logger.warning("本地说明有未同步的变更，已保留原件：%s", path)
                return False
            shutil.copymode(path, temp_path)
        os.replace(str(temp_path), str(path))
        if batch is not None:
            batch.track_file(path, previous)
        conn.execute(f"UPDATE {table} SET readme_mtime=? WHERE id=?", (path.stat().st_mtime, row["id"]))
        _remember_readme(conn, table, row["id"], digest)
        return True
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def write_task_readme_file(conn: sqlite3.Connection, task_id: int, batch=None) -> Optional[bool]:
    """在工作事项对应的本地物理文件夹中生成/更新 `00_事项要求与进展.md`"""
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        return
    ws_root = get_workspace_root()
    folder_rel = row["folder_rel_path"]
    if not folder_rel:
        return
    folder_path = ws_root / folder_rel
    folder_path.mkdir(parents=True, exist_ok=True)

    docs = conn.execute(
        "SELECT filename, doc_role, sub_folder, updated_at FROM documents WHERE task_id = ? ORDER BY id ASC",
        (task_id,),
    ).fetchall()

    status_map = {"pending": "⏳ 待办", "in_progress": "🔄 进行中", "archived": "✅ 已完成（归档）"}
    checklist = json.loads(row["checklist_json"] or "[]")
    progress_list = json.loads(row["progress_json"] or "[]")

    md_lines = [
        f"<!-- gw_task_id: {row['id']} -->",
        f"# {row['title']}",
        "",
        f"- **事项编号**：`#{row['id']}`",
        f"- **当前状态**：{status_map.get(row['status'], row['status'])}",
        f"- **来源渠道**：{row['source_channel'] or '无'}",
        f"- **发文字号**：{row['doc_number'] or '无'}",
        f"- **来文单位**：{row['issuing_org'] or '无'}",
        f"- **紧急程度**：{row['priority'] or '普通'}",
        f"- **截止日期**：{row['deadline'] or '常态化/无明确截止期'}",
        f"- **截止时刻**：{row['deadline_time'] or '未指定'}",
        f"- **所属分类**：{row['category'] or ''}",
        f"- **更新时间**：{row['updated_at']}",
        "",
        "## 一、核心工作要求摘要",
        row["summary"] or "（暂无摘要）",
        "",
        "## 二、待办细项清单 (Checklist)",
    ]
    if checklist:
        for item in checklist:
            mark = "x" if item.get("done") else " "
            md_lines.append(f"- [{mark}] {item.get('text', '')}")
    else:
        md_lines.append("- [ ] 暂无细项")

    md_lines.extend(["", "## 三、实时进展流水"])
    if progress_list:
        md_lines.extend(workbench_progress.format_markdown(progress_list, task_id))
    else:
        md_lines.append("- （暂无进展记录）")

    md_lines.extend(["", "## 四、本文件夹内关联公文与材料清单"])
    incoming_files = [d for d in docs if d["doc_role"] == "incoming"]
    draft_files = [d for d in docs if d["doc_role"] != "incoming"]
    md_lines.append("### 1. 来文/通知原件")
    if incoming_files:
        for d in incoming_files:
            sf_prefix = f"{d['sub_folder']}/" if (d["sub_folder"] or "") else ""
            md_lines.append(f"- 📄 `{sf_prefix}{d['filename']}`")
    else:
        md_lines.append("- （无独立原件，详见下方原始通知文本）")

    md_lines.append("### 2. 我撰写的材料")
    if draft_files:
        root_drafts = [d for d in draft_files if not (d["sub_folder"] or "")]
        grouped_drafts: Dict[str, List[Any]] = defaultdict(list)
        for d in draft_files:
            sf = (d["sub_folder"] or "").strip()
            if sf:
                grouped_drafts[sf].append(d)
        for d in root_drafts:
            md_lines.append(f"- ✍️ `{d['filename']}` （更新于 {d['updated_at']}）")
        for sf_name in sorted(grouped_drafts.keys()):
            md_lines.append(f"#### 📁 {sf_name}")
            for d in grouped_drafts[sf_name]:
                md_lines.append(f"- ✍️ `{sf_name}/{d['filename']}` （更新于 {d['updated_at']}）")
    else:
        md_lines.append("- （暂未放入产出材料，可直接将写好的 WPS/Word 文档拖入本文件夹）")

    if (row["raw_notice_text"] or "").strip():
        md_lines.extend([
            "",
            "## 五、原始来文 / 微信电话通知内容留存",
            "```text",
            row["raw_notice_text"].strip(),
            "```",
        ])

    return _write_readme(conn, "tasks", row, folder_path / "00_事项要求与进展.md", md_lines, batch)


def write_archive_readme_file(conn: sqlite3.Connection, archive_id: int, batch=None) -> Optional[bool]:
    """在【资料存档】归档包物理文件夹中生成/更新 `00_存档说明与纪要.md`"""
    row = conn.execute("SELECT * FROM archives WHERE id = ?", (archive_id,)).fetchone()
    if not row:
        return
    ws_root = get_workspace_root()
    folder_rel = row["folder_rel_path"]
    if not folder_rel:
        return
    folder_path = ws_root / folder_rel
    folder_path.mkdir(parents=True, exist_ok=True)

    docs = conn.execute(
        "SELECT filename, file_type, file_size, updated_at FROM documents WHERE archive_id = ? ORDER BY id ASC",
        (archive_id,),
    ).fetchall()
    tags = json.loads(row["tags_json"] or "[]")

    md_lines = [
        f"<!-- gw_archive_id: {row['id']} -->",
        f"# {row['title']}",
        "",
        f"- **存档编号**：`#A{row['id']}`",
        f"- **存档日期**：{row['archive_date'] or ''}",
        f"- **存档分类**：{row['category'] or ''}",
        *(["- **收纳方式**：随手存"] if row["is_quick"] else []),
        f"- **标签归纳**：{'、'.join(tags) if tags else '无'}",
        f"- **更新时间**：{row['updated_at']}",
        "",
        "## 一、会议纪要 / 现场说明与备注",
        (row["notes_md"] or "").strip() or "（暂无文字说明）",
        "",
        "## 二、本归档包内多媒体与文档清单",
    ]
    if docs:
        for d in docs:
            kb = max(1, int(d["file_size"] or 0) // 1024)
            md_lines.append(f"- `{d['filename']}` （{d['file_type']}，{kb} KB）")
    else:
        md_lines.append("- （可将录音、现场照片、PPT课件或Word纪要直接放入此文件夹）")

    return _write_readme(conn, "archives", row, folder_path / "00_存档说明与纪要.md", md_lines, batch)


def write_record_readme_file(conn: sqlite3.Connection, record_id: int, batch=None) -> Optional[bool]:
    """在【重要事项记录】物理文件夹中生成/更新 `00_重要事项内容.md`"""
    row = conn.execute("SELECT * FROM important_records WHERE id = ?", (record_id,)).fetchone()
    if not row:
        return
    ws_root = get_workspace_root()
    folder_rel = row["folder_rel_path"]
    if not folder_rel:
        return
    folder_path = ws_root / folder_rel
    folder_path.mkdir(parents=True, exist_ok=True)

    tags = json.loads(row["tags_json"] or "[]")
    md_lines = [
        f"<!-- gw_record_id: {row['id']} -->",
        f"# {row['title']}",
        "",
        f"- **记录编号**：`#R{row['id']}`",
        f"- **所属分类**：{row['category'] or ''}",
        f"- **标签归纳**：{'、'.join(tags) if tags else '无'}",
        f"- **更新时间**：{row['updated_at']}",
        "",
        "## 正文内容",
        (row["content_md"] or "").strip() or "（详见本目录下挂载的 Word / PDF / Excel 原件）",
    ]
    return _write_readme(conn, "important_records", row, folder_path / "00_重要事项内容.md", md_lines, batch)


def _extract_anchor_id(readme_path: Path, tag_name: str = "gw_task_id") -> Optional[int]:
    if not readme_path.is_file():
        return None
    try:
        with readme_path.open("r", encoding="utf-8", errors="ignore") as stream:
            head = stream.read(300)
        m = re.search(rf"<!--\s*{tag_name}:\s*(\d+)\s*-->", head)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def _parse_and_reverse_sync_readme(conn: sqlite3.Connection, task_id: int, readme_path: Path) -> bool:
    """
    v3.3.0 反向同步修复：
    1. 标题保留中文标点（不调用 sanitize_filename）
    2. 二级标题正则仅在行首匹配 `^## [一二三四]、` 防止正文截断
    3. 手写无时间戳进展保持稳定时间（优先沿用原记录时间或文件 mtime），不每次刷成当前时间
    4. 异常记录日志，不再静默吞错
    """
    try:
        raw = readme_path.read_text(encoding="utf-8", errors="ignore")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return False

        new_title = row["title"]
        m_title = re.search(r"^#\s+(.+)$", raw, flags=re.MULTILINE)
        if m_title and m_title.group(1).strip():
            new_title = m_title.group(1).strip()[:200]

        new_status = row["status"]
        m_st = re.search(r"\*\*当前状态\*\*[：:]\s*([^\n]+)", raw)
        if m_st:
            st_txt = m_st.group(1)
            if "已完成" in st_txt or "归档" in st_txt:
                new_status = "archived"
            elif "进行中" in st_txt:
                new_status = "in_progress"
            elif "待办" in st_txt:
                new_status = "pending"

        new_doc_num = row["doc_number"]
        m_dn = re.search(r"\*\*发文字号\*\*[：:]\s*([^\n]+)", raw)
        if m_dn:
            val = m_dn.group(1).strip()
            new_doc_num = "" if val == "无" else val

        new_org = row["issuing_org"]
        m_org = re.search(r"\*\*来文单位\*\*[：:]\s*([^\n]+)", raw)
        if m_org:
            val = m_org.group(1).strip()
            new_org = "" if val == "无" else val

        new_prio = row["priority"]
        m_prio = re.search(r"\*\*紧急程度\*\*[：:]\s*([^\n]+)", raw)
        if m_prio and m_prio.group(1).strip() in ("普通", "重要", "紧急"):
            new_prio = m_prio.group(1).strip()

        new_dl = row["deadline"]
        m_dl = re.search(r"\*\*截止日期\*\*[：:]\s*([^\n]+)", raw)
        if m_dl:
            val = m_dl.group(1).strip()
            if val in ("", "无", "常态", "常态化", "常态化/无明确截止期"):
                new_dl = ""
            elif val != new_dl:
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", val):
                    raise ValueError("本地说明的截止日期必须使用 YYYY-MM-DD，未修改现有事项。")
                new_dl = date.fromisoformat(val).isoformat()

        m_time = re.search(r"\*\*截止时刻\*\*[：:][ \t]*([^\n]+)", raw)
        new_time = m_time.group(1).strip() if m_time else row["deadline_time"]
        new_time = reports.clock(new_time if new_dl and new_time != "未指定" else "", new_dl)
        new_summary = row["summary"]
        m_sum = re.search(r"^## 一、核心工作要求摘要\s*\n+([\s\S]*?)(?=\n+^## 二、|\Z)", raw, flags=re.MULTILINE)
        if m_sum:
            s_val = m_sum.group(1).strip()
            new_summary = "" if s_val == "（暂无摘要）" else s_val

        new_checklist = json.loads(row["checklist_json"] or "[]")
        m_chk = re.search(r"^## 二、待办细项清单[^\n]*\n+([\s\S]*?)(?=\n+^## 三、|\Z)", raw, flags=re.MULTILINE)
        if m_chk is not None:
            parsed_chk = []
            for idx, ln in enumerate(m_chk.group(1).splitlines()):
                cm = re.match(r"^\s*-\s*\[([xX√\s])\]\s*(.+)$", ln.strip())
                if cm:
                    done_flag = cm.group(1).strip().lower() in ("x", "√")
                    txt_val = cm.group(2).strip()
                    if txt_val and txt_val != "暂无细项":
                        parsed_chk.append({
                            "id": f"chk_{idx+1}",
                            "text": txt_val,
                            "done": done_flag,
                        })
            new_checklist = parsed_chk

        old_progress = json.loads(row["progress_json"] or "[]")
        file_mtime_ts = readme_path.stat().st_mtime
        stable_fallback_time = datetime.fromtimestamp(file_mtime_ts).strftime("%Y-%m-%d %H:%M")
        new_progress = workbench_progress.normalize(old_progress, task_id)
        m_prog = re.search(r"^## 三、实时进展流水[^\n]*\n+([\s\S]*?)(?=\n+^## 四、|\Z)", raw, flags=re.MULTILINE)
        if m_prog is not None:
            new_progress = workbench_progress.parse_markdown(
                m_prog.group(1), old_progress, task_id, stable_fallback_time
            )

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        new_mtime = round(file_mtime_ts, 2)
        comp_at = row["completed_at"] or ""
        if new_status == "archived" and row["status"] != "archived":
            comp_at = now_str
        elif new_status != "archived":
            comp_at = ""

        conn.execute(
            """
            UPDATE tasks SET
                title = ?,
                status = ?,
                doc_number = ?,
                issuing_org = ?,
                priority = ?,
                deadline = ?, deadline_time = ?,
                summary = ?,
                checklist_json = ?,
                progress_json = ?,
                completed_at = ?,
                readme_mtime = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                new_title,
                new_status,
                new_doc_num,
                new_org,
                new_prio,
                new_dl, new_time,
                new_summary,
                json.dumps(new_checklist, ensure_ascii=False),
                json.dumps(new_progress, ensure_ascii=False),
                comp_at,
                new_mtime,
                now_str,
                task_id,
            ),
        )
        if new_dl != row["deadline"] or new_time != row["deadline_time"]:
            _update_auto_deadline(conn, task_id, new_dl, new_time, now_str)
        sync_schedules_on_task_status_change(conn, task_id, row["status"], new_status)
        return True
    except Exception as e:
        logger.warning("Reverse sync task readme failed (task_id=%s, path=%s): %s", task_id, readme_path, e)
        return False


def _parse_and_reverse_sync_archive_readme(conn: sqlite3.Connection, archive_id: int, readme_path: Path) -> bool:
    """当用户在本地直接修改 `00_存档说明与纪要.md` 时反向同步回 archives 表"""
    try:
        raw = readme_path.read_text(encoding="utf-8", errors="ignore")
        row = conn.execute("SELECT * FROM archives WHERE id = ?", (archive_id,)).fetchone()
        if not row:
            return False
        new_title = row["title"]
        m_title = re.search(r"^#\s+(.+)$", raw, flags=re.MULTILINE)
        if m_title and m_title.group(1).strip():
            new_title = m_title.group(1).strip()[:200]

        new_notes = row["notes_md"]
        m_notes = re.search(r"^## 一、会议纪要[^\n]*\n+([\s\S]*?)(?=\n+^## 二、|\Z)", raw, flags=re.MULTILINE)
        if m_notes is not None:
            val = m_notes.group(1).strip()
            new_notes = "" if val == "（暂无文字说明）" else val

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        new_mtime = round(readme_path.stat().st_mtime, 2)
        conn.execute(
            "UPDATE archives SET title = ?, notes_md = ?, readme_mtime = ?, updated_at = ? WHERE id = ?",
            (new_title, new_notes, new_mtime, now_str, archive_id),
        )
        return True
    except Exception as e:
        logger.warning("Reverse sync archive readme failed (archive_id=%s, path=%s): %s", archive_id, readme_path, e)
        return False


def _parse_and_reverse_sync_record_readme(conn: sqlite3.Connection, record_id: int, readme_path: Path) -> bool:
    """当用户在本地直接修改 `00_重要事项内容.md` 时反向同步回 important_records 表"""
    try:
        raw = readme_path.read_text(encoding="utf-8", errors="ignore")
        row = conn.execute("SELECT * FROM important_records WHERE id = ?", (record_id,)).fetchone()
        if not row:
            return False
        new_title = row["title"]
        m_title = re.search(r"^#\s+(.+)$", raw, flags=re.MULTILINE)
        if m_title and m_title.group(1).strip():
            new_title = m_title.group(1).strip()[:200]

        new_content = row["content_md"]
        m_body = re.search(r"^## 正文内容\s*\n+([\s\S]*)\Z", raw, flags=re.MULTILINE)
        if m_body is not None:
            val = m_body.group(1).strip()
            new_content = "" if val.startswith("（详见本目录下") else val

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        new_mtime = round(readme_path.stat().st_mtime, 2)
        conn.execute(
            "UPDATE important_records SET title = ?, content_md = ?, readme_mtime = ?, updated_at = ? WHERE id = ?",
            (new_title, new_content, new_mtime, now_str, record_id),
        )
        return True
    except Exception as e:
        logger.warning("Reverse sync record readme failed (record_id=%s, path=%s): %s", record_id, readme_path, e)
        return False


_STATIC_DIR_SNAP_CACHE: Dict[str, Tuple[float, float, Dict[str, Tuple[int, ...]]]] = {}
_STATIC_DIR_SNAP_LOCK = threading.Lock()
_STATIC_DIR_TTL = 120.0


def _collect_fast_file_snapshot(ws_root: Path, force: bool = False) -> Dict[str, Tuple[int, ...]]:
    """快速采集工作区所有文件与目录的 (mtime, size) 元组；对 90_ 历史静态目录做 mtime + TTL 剪枝避免 4000+ 文件每 15s 全盘遍历"""
    snap: Dict[str, Tuple[int, ...]] = {}
    now_t = time.time()
    try:
        for top_dir in ws_root.iterdir():
            if top_dir.is_symlink() or not top_dir.is_dir() or top_dir.name.startswith("."):
                continue
            try:
                st_c = top_dir.stat()
            except OSError:
                continue
            dir_mtime = st_c.st_mtime_ns
            snap[str(top_dir)] = (dir_mtime, 0)
            is_static_hist = top_dir.name.startswith("90_")
            if is_static_hist and not force:
                with _STATIC_DIR_SNAP_LOCK:
                    cached = _STATIC_DIR_SNAP_CACHE.get(str(top_dir))
                if cached and cached[0] == dir_mtime and (now_t - cached[1]) < _STATIC_DIR_TTL:
                    snap.update(cached[2])
                    continue
            dir_snap: Dict[str, Tuple[int, ...]] = {}
            for f in top_dir.rglob("*"):
                if f.is_symlink():
                    continue
                if f.name.startswith(".") or f.name.startswith("~$") or f.name == ".gitkeep":
                    continue
                try:
                    st_f = f.stat()
                except OSError:
                    continue
                dir_snap[str(f)] = _stat_key(st_f)
            snap.update(dir_snap)
            if is_static_hist:
                with _STATIC_DIR_SNAP_LOCK:
                    _STATIC_DIR_SNAP_CACHE[str(top_dir)] = (dir_mtime, now_t, dir_snap)
    except Exception as e:
        logger.warning("Snapshot collection error: %s", e)
    return snap


def _bytes_content_sig(raw_bytes: bytes) -> str:
    """完整指纹用于认回具体附件，不能仅凭常见模板的文件头判断。"""
    return "sha256:" + hashlib.sha256(raw_bytes).hexdigest() if raw_bytes is not None else ""


def _file_content_sig(path: Path) -> str:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return "sha256:" + digest.hexdigest()
    except OSError:
        return ""


def _stat_key(st: os.stat_result) -> Tuple[int, int, int, int]:
    return st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino


class _PreparedDoc(NamedTuple):
    stat_key: Tuple[int, int, int, int]
    signature: str
    extracted: Optional[Tuple[str, str]]


def _prepare_doc(path: Path, old: Optional[Tuple[float, int, str]], force: bool) -> Optional[_PreparedDoc]:
    """锁外完成散列与解析。强制同步核对内容，不相信相同大小与时间戳。"""
    try:
        st = path.stat()
        unchanged = bool(old and old[:2] == (st.st_mtime, st.st_size))
        legacy = bool(old and not old[2].startswith("sha256:"))
        if unchanged and not force and not legacy:
            return _PreparedDoc(_stat_key(st), old[2], None)
        signature = _file_content_sig(path)
        if not signature:
            return None
        changed = not old or signature != old[2]
        if legacy and old[1] == st.st_size and old[0] in (st.st_mtime, round(st.st_mtime, 2)):
            # 首次升级：避免对全部未变的 Office、影像文件重新跑 OCR / 转换。
            changed = path.suffix.lower() in (".md", ".txt", ".markdown", ".csv", ".json")
        parsed = extract_document_text(path) if changed else None
        if _stat_key(path.stat()) != _stat_key(st):
            return None
        return _PreparedDoc(_stat_key(st), signature, parsed)
    except OSError:
        return None


def _resolve_subfolder_doc_role(
    fname: str,
    extracted_preview: str,
    task_id: Optional[int],
    cat_name: str,
    sub_folder: str,
    forced_role: Optional[str] = None,
) -> str:
    if forced_role:
        return forced_role
    if sub_folder:
        fn_s = (fname or "").strip()
        if not fn_s.startswith(("[来文]", "【来文】", "来文_")):
            return "draft"
    return infer_doc_role(fname, extracted_preview, in_task_folder=bool(task_id), cat_name=cat_name)


def _detach_from_sync(conn, kind, row):
    """仅移除工作台记录，不动说明和原件。单文件按原路径和内容排除，目录兼顾锚点。"""
    item = dict(row)
    documents = []
    if kind == "documents":
        rel = item["rel_path"]
        digest = item.get("content_hash") or ""
        if not digest.startswith("sha256:"):
            digest = _file_content_sig(get_workspace_root() / rel)
        snapshot = ""
    else:
        rel = item["folder_rel_path"]
        digest = ""
        fk = "archive_id" if kind == "archives" else "record_id"
        for doc in conn.execute(f"SELECT * FROM documents WHERE {fk}=?", (item["id"],)):
            saved = dict(doc)
            # 保留标签、星标及关联，不在移除记录中重复存放全文；撤销时再从原件索引。
            saved.update(extracted_text="", mtime=0, content_hash="")
            documents.append(saved)
        snapshot = json.dumps([item, documents], ensure_ascii=False)
    conn.execute("INSERT OR REPLACE INTO workspace_detached(kind, owner_id, rel_path, digest, snapshot) "
                 "VALUES (?,?,?,?,?)", (kind, item["id"], rel, digest, snapshot))


def _restore_kept_bundle(conn, kind, item_id):
    """只有原目录仍然存在且没有被其他记录占用时才允许撤销。"""
    saved = conn.execute("SELECT snapshot FROM workspace_detached WHERE kind=? AND owner_id=?",
                         (kind, item_id)).fetchone()
    if not saved or kind not in ("archives", "important_records"):
        raise ValueError("该项目已恢复或没有可撤销的移除操作。")
    item, docs = json.loads(saved[0])
    root = get_workspace_root()
    folder = root / item["folder_rel_path"]
    if not folder.is_dir() or not _is_safe_subpath(folder, root):
        raise ValueError("原目录已移动，请将其放回原位后再恢复。")
    filename, tag = _README_SPECS[kind]
    if (folder / filename).is_file() and _extract_anchor_id(folder / filename, tag) != item_id:
        raise ValueError("原目录已被其他记录占用，未恢复。")

    def restore_row(table, record):
        columns = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})") if r["name"] in record]
        marks = ",".join("?" for _ in columns)
        conn.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({marks})", [record[k] for k in columns])

    restore_row(kind, item)
    for doc in docs:
        if (root / doc["rel_path"]).is_file():
            restore_row("documents", doc)
    conn.execute("DELETE FROM workspace_detached WHERE kind=? AND owner_id=?", (kind, item_id))


def _upsert_synced_doc(
    conn: sqlite3.Connection,
    sub_file: Path,
    ws_root: Path,
    existing_docs: Dict[str, Dict[str, Any]],
    seen_rel_paths: set,
    cat_name: str,
    now_str: str,
    stats: Dict[str, int],
    task_id: Optional[int] = None,
    archive_id: Optional[int] = None,
    record_id: Optional[int] = None,
    forced_role: Optional[str] = None,
    auto_tags: Optional[List[str]] = None,
    sub_folder: str = "",
    pre_parsed: Optional[Dict[str, _PreparedDoc]] = None,
    move_sources: Optional[Dict[str, str]] = None,
    detached_docs: Optional[Dict[str, str]] = None,
) -> Optional[int]:
    rel_file = sub_file.relative_to(ws_root).as_posix()
    seen_rel_paths.add(rel_file)
    cached = (pre_parsed or {}).get(rel_file)
    try:
        st = sub_file.stat()
    except OSError:
        st = None
    if cached is None or st is None or _stat_key(st) != cached.stat_key:
        # 新文件/并发写入跳过本轮，防止把旧的解析结果记到新版本或在锁内重新提取。
        stats["deferred"] = stats.get("deferred", 0) + 1
        return None
    mtime, fsize = st.st_mtime, st.st_size
    fname = sub_file.name
    sub_folder = (sub_folder or "").strip()
    content_sig = cached.signature
    doc = existing_docs.get(rel_file)
    if detached_docs and rel_file in detached_docs:
        if doc is None and detached_docs[rel_file] == content_sig:
            return None
        # 同一路径放入了新文件，或用户明确重新上传，恢复正常管理。
        conn.execute("DELETE FROM workspace_detached WHERE kind='documents' AND rel_path=?", (rel_file,))
    if doc is None and move_sources:
        old_rel = move_sources.get(content_sig)
        if old_rel and not (ws_root / old_rel).exists():
            candidate = existing_docs.get(old_rel)
            if candidate and candidate["content_hash"] == content_sig:
                doc = candidate

    if doc is not None:
        old_rel = doc["rel_path"]
        moved = old_rel != rel_file
        old_record = doc.get("record_id")
        old_owners = (doc.get("task_id"), doc.get("archive_id"), old_record)
        new_owners = (task_id, archive_id, record_id)
        role = doc.get("doc_role") or "draft"
        if forced_role:
            role = forced_role
        elif role in ("archive", "record"):
            preview = cached.extracted[0][:300] if cached.extracted else ""
            role = _resolve_subfolder_doc_role(fname, preview, task_id, cat_name, sub_folder)
        elif sub_folder and not doc.get("role_locked") and not fname.strip().startswith(("[来文]", "【来文】", "来文_")):
            role = "draft"
        meaningful = (moved or cached.extracted is not None or old_owners != new_owners
                      or doc.get("category") != cat_name or doc.get("doc_role") != role
                      or (doc.get("sub_folder") or "") != sub_folder)
        if meaningful:
            text, ftype = cached.extracted or (None, None)
            conn.execute(
                """UPDATE documents SET filename=?, rel_path=?, category=?, task_id=?, archive_id=?, record_id=?,
                   sub_folder=?, doc_role=?, content_hash=?, file_size=?, mtime=?,
                   extracted_text=COALESCE(?,extracted_text), file_type=COALESCE(?,file_type), updated_at=?
                   WHERE id=?""",
                (fname, rel_file, cat_name, *new_owners, sub_folder, role, content_sig,
                 fsize, mtime, text, ftype, now_str, doc["id"]),
            )
            if old_record and old_record != record_id:
                _reselect_record_primary_doc(conn, old_record, doc["id"])
            _sync_fts_doc(conn, doc["id"])
            stats["renamed" if moved else "updated"] += 1
        elif doc.get("content_hash") != content_sig or doc["mtime"] != mtime:
            # 仅升级指纹或文件被 touch，不重写全文索引或用户的更新日期。
            conn.execute("UPDATE documents SET content_hash=?, mtime=? WHERE id=?", (content_sig, mtime, doc["id"]))
        if moved:
            existing_docs.pop(old_rel)
        doc.update(filename=fname, rel_path=rel_file, category=cat_name, task_id=task_id,
                   archive_id=archive_id, record_id=record_id, sub_folder=sub_folder,
                   doc_role=role, content_hash=content_sig, file_size=fsize, mtime=mtime)
        existing_docs[rel_file] = doc
        return int(doc["id"])
    else:
        if cached.extracted is None:
            stats["deferred"] = stats.get("deferred", 0) + 1
            return None
        extracted, ftype = cached.extracted
        role = _resolve_subfolder_doc_role(fname, extracted[:300], task_id, cat_name, sub_folder, forced_role=forced_role)
        tags_list = auto_tags or []
        cur = conn.execute(
            """
            INSERT INTO documents (
                task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                file_type, file_size, mtime, extracted_text,
                tags_json, is_starred, is_pinned, created_at, updated_at, content_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                task_id,
                archive_id,
                record_id,
                fname,
                rel_file,
                cat_name,
                role,
                sub_folder,
                ftype,
                fsize,
                mtime,
                extracted,
                json.dumps(tags_list, ensure_ascii=False),
                1 if role == "template" else 0,
                now_str,
                now_str,
                content_sig,
            ),
        )
        new_id = int(cur.lastrowid)
        existing_docs[rel_file] = {
            "id": new_id,
            "rel_path": rel_file,
            "mtime": mtime,
            "file_size": fsize,
            "category": cat_name,
            "task_id": task_id,
            "archive_id": archive_id,
            "record_id": record_id,
            "sub_folder": sub_folder,
            "doc_role": role,
            "role_locked": 0,
            "content_hash": content_sig,
        }
        _sync_fts_doc(conn, new_id)
        stats["added"] += 1
        return new_id


def sync_filesystem(force: bool = False) -> Dict[str, int]:
    """
    真·四维双向对等物理文件夹同步引擎（v3.3.0）：
    1. 同步普通业务分类下的【待办事项】（含单层子文件夹）与【公文与材料库】
    2. 同步 `workspace_files/资料存档/<分类>/<归档包>/`（含本地移动同步与磁盘删除孤儿清理）
    3. 同步 `workspace_files/重要事项记录/<分类>/<条目>/`（含本地移动同步与磁盘删除孤儿清理）
    4. 重 I/O（文本提取与哈希计算）全部在获取 DB_LOCK 前完成，彻底避免阻塞请求线程
    """
    global _LAST_SYNC_TIME, _FILE_STAT_SNAPSHOT, _LAST_SYNC_STATS
    stats = {"added": 0, "updated": 0, "removed": 0, "moved_tasks": 0, "reverse_synced_tasks": 0, "renamed": 0, "skipped": 0}
    try:
        ws_root = get_workspace_root()
    except WorkspaceUnavailable:
        stats.update(skipped=1, workspace_offline=1)
        return stats
    if ws_root in _DELETE_RECOVERY_BLOCKED:
        stats.update(skipped=1, recovery_pending=1)
        return stats
    now_ts = time.time()

    with _SYNC_STATE_LOCK:
        last_t = _LAST_SYNC_TIME

    if not force and last_t > 0 and (now_ts - last_t) < 6.0:
        stats["skipped"] = 1
        return stats

    if not _SYNC_RUNNING_LOCK.acquire(blocking=force):
        stats["skipped"] = 1
        return stats

    try:
        # 排队期间根目录可能已被重新定位；只允许同步当前绑定。
        ws_root = get_workspace_root()
        current_snap = _collect_fast_file_snapshot(ws_root, force=force)
        with _SYNC_STATE_LOCK:
            if not force and _FILE_STAT_SNAPSHOT and current_snap == _FILE_STAT_SNAPSHOT:
                _LAST_SYNC_TIME = time.time()
                stats["skipped"] = 1
                return stats

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        anchors = {
            "00_事项要求与进展.md": "gw_task_id",
            "00_存档说明与纪要.md": "gw_archive_id",
            "00_重要事项内容.md": "gw_record_id",
        }
        README_NAMES = set(anchors) | {MEMORY_MIRROR_FILENAME}
        anchor_dirs = defaultdict(set)
        ignored_task_dirs = set()
        unresolved = set()

        def is_duplicate(tag: str, obj: Dict[str, Any], rel: str) -> bool:
            # 只有旧目录确已消失、且只发现一个目标时才是移动。
            # 副本沿用原 ID，不能按排序顺序反复改写归属和附件路径。
            original = obj.get("folder_rel_path")
            if not original or original == rel:
                return False
            old = ws_root / original
            key = (tag, obj["id"])
            try:
                old_exists = old.exists()
                if not old_exists and len(anchor_dirs[key]) <= 1:
                    return False
                if old_exists and old.samefile(ws_root / rel):
                    return False
            except OSError:
                old_exists = False
            if not old_exists:
                unresolved.add(key)
            stats["conflicts"] = stats.get("conflicts", 0) + 1
            logger.warning("发现重复的事项或存档标记，已跳过副本：%s", rel)
            return True

        # Phase 1: 快速读取既有文档索引（微秒级持锁），随后在锁外完成耗时文本解析与指纹计算
        with DB_LOCK:
            with db_conn() as conn:
                snap_docs = {
                    r["rel_path"]: (float(r["mtime"] or 0.0), int(r["file_size"] or 0), r["content_hash"] or "")
                    for r in conn.execute("SELECT rel_path, mtime, file_size, content_hash FROM documents")
                }

                excluded = conn.execute("SELECT kind, rel_path, digest FROM workspace_detached").fetchall()
                detached_paths = {r["rel_path"] for r in excluded if r["kind"] != "documents"}
                for r in excluded:
                    if r["kind"] == "documents":
                        snap_docs.setdefault(r["rel_path"], (0, -1, r["digest"]))
        pre_parsed: Dict[str, _PreparedDoc] = {}
        try:
            for top_dir in sorted(ws_root.iterdir()):
                if top_dir.is_symlink() or not top_dir.is_dir() or top_dir.name.startswith("."):
                    continue
                for f in top_dir.rglob("*"):
                    if f.is_symlink() or not f.is_file():
                        continue
                    if detached_paths and top_dir.name in RESERVED_TOP_DIRS:
                        parts = f.relative_to(ws_root).parts
                        if len(parts) >= 4 and "/".join(parts[:3]) in detached_paths:
                            continue
                    if f.name in anchors:
                        tag = anchors[f.name]
                        anchor_id = _extract_anchor_id(f, tag)
                        if anchor_id:
                            anchor_dirs[(tag, anchor_id)].add(f.parent.relative_to(ws_root).as_posix())
                        continue
                    if f.name.startswith(".") or f.name.startswith("~$") or f.name in README_NAMES:
                        continue
                    rel_f = f.relative_to(ws_root).as_posix()
                    changed_stat = _FILE_STAT_SNAPSHOT.get(str(f)) != current_snap.get(str(f))
                    prepared = _prepare_doc(f, snap_docs.get(rel_f), force or changed_stat)
                    if prepared is not None:
                        pre_parsed[rel_f] = prepared
                    else:
                        stats["deferred"] = stats.get("deferred", 0) + 1
        except Exception as e:
            # 未完成预扫描，不能对未探测到的条目执行反向删除。
            logger.warning("未完成资料扫描，等待下次重试：%s", e)
            stats["skipped"] = 1
            return stats

        # 双侧均唯一且旧位置消失，才认定是同一个附件；集中建表避免同内容文件逐个查库。
        move_sources: Dict[str, str] = {}
        repeated = set()
        for rel, (_, _, signature) in snap_docs.items():
            if signature and rel not in pre_parsed and not (ws_root / rel).exists():
                if signature in move_sources:
                    repeated.add(signature)
                move_sources[signature] = rel
        seen_new = set()
        for rel, doc in pre_parsed.items():
            if rel not in snap_docs and doc.signature in move_sources:
                if doc.signature in seen_new:
                    repeated.add(doc.signature)
                seen_new.add(doc.signature)
        for signature in repeated:
            move_sources.pop(signature, None)

        # Phase 2: 持有 DB_LOCK 高速落盘所有变更
        with DB_LOCK:
            with db_conn() as conn:
                existing_docs = {
                    r["rel_path"]: dict(r)
                    for r in conn.execute(
                        "SELECT id, task_id, archive_id, record_id, filename, rel_path, category, doc_role, "
                        "sub_folder, file_size, mtime, content_hash, role_locked FROM documents"
                    ).fetchall()
                }
                seen_rel_paths = set()
                # 预解析和落库之间用户也可能执行“仅移除”。
                detached_docs, detached_folders, detached_ids = {}, set(), set()
                for r in conn.execute("SELECT kind, owner_id, rel_path, digest FROM workspace_detached"):
                    if r["kind"] == "documents":
                        detached_docs[r["rel_path"]] = r["digest"]
                    else:
                        detached_folders.add(r["rel_path"])
                        detached_ids.add((r["kind"], r["owner_id"]))

                previous_tasks = {d["id"]: d["task_id"] for d in existing_docs.values() if d["task_id"]}

                # ---------- A. 同步【工作台待办】与【公文与材料库】分类目录 ----------
                tasks = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()}
                task_folder_map: Dict[str, Dict[str, Any]] = {}

                for cat_dir in sorted(ws_root.iterdir()):
                    if cat_dir.is_symlink() or not cat_dir.is_dir() or cat_dir.name.startswith(".") or cat_dir.name in RESERVED_TOP_DIRS:
                        continue
                    cat_name = cat_dir.name
                    for entry in sorted(cat_dir.iterdir()):
                        if entry.is_symlink() or not entry.is_dir() or entry.name.startswith("."):
                            continue
                        rel_dir = str(entry.relative_to(ws_root)).replace("\\", "/")
                        readme_f = entry / "00_事项要求与进展.md"
                        anchored_tid = _extract_anchor_id(readme_f, "gw_task_id")
                        if anchored_tid and anchored_tid in tasks:
                            t_obj = tasks[anchored_tid]
                            if is_duplicate("gw_task_id", t_obj, rel_dir):
                                ignored_task_dirs.add(rel_dir)
                                continue
                            if t_obj["folder_rel_path"] != rel_dir or t_obj["category"] != cat_name:
                                old_rel_prefix = (t_obj["folder_rel_path"] or "").rstrip("/") + "/"
                                new_rel_prefix = rel_dir.rstrip("/") + "/"
                                conn.execute(
                                    "UPDATE tasks SET folder_rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                                    (rel_dir, cat_name, now_str, anchored_tid),
                                )
                                if old_rel_prefix != "/":
                                    moved_docs = conn.execute(
                                        "SELECT id, rel_path FROM documents WHERE task_id = ?",
                                        (anchored_tid,),
                                    ).fetchall()
                                    for md in moved_docs:
                                        old_rp = md["rel_path"] or ""
                                        if old_rp.startswith(old_rel_prefix):
                                            new_rp = new_rel_prefix + old_rp[len(old_rel_prefix):]
                                            conn.execute(
                                                "UPDATE documents SET rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                                                (new_rp, cat_name, now_str, md["id"]),
                                            )
                                            _sync_fts_doc(conn, md["id"])
                                            if old_rp in existing_docs:
                                                rec_m = existing_docs.pop(old_rp)
                                                rec_m["rel_path"] = new_rp
                                                rec_m["category"] = cat_name
                                                existing_docs[new_rp] = rec_m
                                t_obj["folder_rel_path"] = rel_dir
                                t_obj["category"] = cat_name
                                stats["moved_tasks"] += 1

                            if _import_readme(conn, "tasks", t_obj, readme_f):
                                stats["reverse_synced_tasks"] += 1

                            task_folder_map[rel_dir] = t_obj

                for tid, t_obj in tasks.items():
                    f_rel = t_obj.get("folder_rel_path") or ""
                    if f_rel and f_rel not in task_folder_map:
                        f_abs = ws_root / f_rel
                        if f_abs.exists() and f_abs.is_dir() and not f_abs.is_symlink():
                            task_folder_map[f_rel] = t_obj
                            readme_f = f_abs / "00_事项要求与进展.md"
                            if not readme_f.exists():
                                write_task_readme_file(conn, tid)
                            elif _extract_anchor_id(readme_f, "gw_task_id") != tid:
                                stats["conflicts"] = stats.get("conflicts", 0) + 1

                dirty_task_readme_ids: Set[int] = set()
                for cat_dir in sorted(ws_root.iterdir()):
                    if cat_dir.is_symlink() or not cat_dir.is_dir() or cat_dir.name.startswith(".") or cat_dir.name in RESERVED_TOP_DIRS:
                        continue
                    cat_name = cat_dir.name
                    for entry in sorted(cat_dir.iterdir()):
                        if entry.is_symlink() or entry.name.startswith(".") or entry.name.startswith("~$") or entry.name == ".gitkeep":
                            continue
                        if entry.is_dir():
                            rel_dir = str(entry.relative_to(ws_root)).replace("\\", "/")
                            if rel_dir in ignored_task_dirs:
                                continue
                            task_obj = task_folder_map.get(rel_dir)
                            for sub_file in sorted(entry.rglob("*")):
                                if sub_file.is_symlink() or not sub_file.is_file():
                                    continue
                                if sub_file.name.startswith(".") or sub_file.name.startswith("~$") or sub_file.name == ".gitkeep":
                                    continue
                                if sub_file.name in README_NAMES:
                                    continue
                                rel_to_entry = sub_file.relative_to(entry)
                                if any(part.startswith(".") for part in rel_to_entry.parts[:-1]):
                                    continue
                                sf_name = rel_to_entry.parts[0] if (task_obj and len(rel_to_entry.parts) > 1) else ""
                                auto_tags = [entry.name] if (not task_obj and entry.name != cat_name) else []
                                prev_changes = stats["added"] + stats["updated"] + stats["renamed"]
                                _upsert_synced_doc(
                                    conn, sub_file, ws_root, existing_docs, seen_rel_paths,
                                    cat_name=cat_name, now_str=now_str, stats=stats,
                                    task_id=task_obj["id"] if task_obj else None,
                                    auto_tags=auto_tags,
                                    sub_folder=sf_name,
                                    pre_parsed=pre_parsed, move_sources=move_sources, detached_docs=detached_docs,
                                )
                                if task_obj and (stats["added"] + stats["updated"] + stats["renamed"]) > prev_changes:
                                    dirty_task_readme_ids.add(int(task_obj["id"]))
                        elif entry.is_file():
                            if entry.name in README_NAMES:
                                continue
                            _upsert_synced_doc(
                                conn, entry, ws_root, existing_docs, seen_rel_paths,
                                cat_name=cat_name, now_str=now_str, stats=stats,
                                pre_parsed=pre_parsed, move_sources=move_sources, detached_docs=detached_docs,
                            )

                # ---------- B. 同步【📦 资料存档 (archives)】目录 ----------
                archives_by_id = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM archives").fetchall()}
                archives_by_rel = {r["folder_rel_path"]: dict(r) for r in archives_by_id.values()}
                arch_root = ws_root / ARCHIVE_ROOT_DIRNAME
                if arch_root.exists() and arch_root.is_dir() and not arch_root.is_symlink():
                    for acat_dir in sorted(arch_root.iterdir()):
                        if acat_dir.is_symlink() or not acat_dir.is_dir() or acat_dir.name.startswith("."):
                            continue
                        acat_name = acat_dir.name
                        for bundle_dir in sorted(acat_dir.iterdir()):
                            if bundle_dir.is_symlink() or bundle_dir.name.startswith(".") or bundle_dir.name.startswith("~$") or bundle_dir.name == ".gitkeep":
                                continue
                            if bundle_dir.is_dir():
                                rel_bundle = str(bundle_dir.relative_to(ws_root)).replace("\\", "/")
                                rm_path = bundle_dir / "00_存档说明与纪要.md"
                                aid = _extract_anchor_id(rm_path, "gw_archive_id")
                                if ("archives", aid) in detached_ids or (not aid and rel_bundle in detached_folders):
                                    continue
                                arch_obj = archives_by_id.get(aid) or archives_by_rel.get(rel_bundle)
                                if arch_obj and is_duplicate("gw_archive_id", arch_obj, rel_bundle):
                                    continue

                                if arch_obj:
                                    aid = int(arch_obj["id"])
                                    if arch_obj["folder_rel_path"] != rel_bundle or arch_obj["category"] != acat_name:
                                        old_rel_prefix = (arch_obj["folder_rel_path"] or "").rstrip("/") + "/"
                                        new_rel_prefix = rel_bundle.rstrip("/") + "/"
                                        conn.execute(
                                            "UPDATE archives SET folder_rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                                            (rel_bundle, acat_name, now_str, aid),
                                        )
                                        if old_rel_prefix != "/":
                                            for md in conn.execute("SELECT id, rel_path FROM documents WHERE archive_id = ?", (aid,)).fetchall():
                                                old_rp = md["rel_path"] or ""
                                                if old_rp.startswith(old_rel_prefix):
                                                    new_rp = new_rel_prefix + old_rp[len(old_rel_prefix):]
                                                    conn.execute(
                                                        "UPDATE documents SET rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                                                        (new_rp, acat_name, now_str, md["id"]),
                                                    )
                                                    _sync_fts_doc(conn, md["id"])
                                                    if old_rp in existing_docs:
                                                        rec_m = existing_docs.pop(old_rp)
                                                        rec_m["rel_path"] = new_rp
                                                        rec_m["category"] = acat_name
                                                        existing_docs[new_rp] = rec_m
                                        arch_obj["folder_rel_path"] = rel_bundle
                                        arch_obj["category"] = acat_name
                                    _import_readme(conn, "archives", arch_obj, rm_path)
                                else:
                                    folder_title = bundle_dir.name
                                    m_dt = re.match(r"^(\d{4}-\d{2}-\d{2})[_\s]+(.+)$", folder_title)
                                    if m_dt:
                                        arch_date = m_dt.group(1)
                                        clean_title = m_dt.group(2)
                                    else:
                                        m_short = re.match(r"^(\d{1,2})[\.\-](\d{1,2})", folder_title)
                                        if m_short:
                                            arch_date = f"{datetime.now().year}-{int(m_short.group(1)):02d}-{int(m_short.group(2)):02d}"
                                        else:
                                            arch_date = datetime.now().strftime("%Y-%m-%d")
                                        clean_title = folder_title
                                    cur_a = conn.execute(
                                        """
                                        INSERT INTO archives (
                                            title, archive_date, category, notes_md, tags_json,
                                            is_pinned, folder_rel_path, readme_mtime, created_at, updated_at
                                        ) VALUES (?, ?, ?, '', '[]', 0, ?, 0, ?, ?)
                                        """,
                                        (clean_title, arch_date, acat_name, rel_bundle, now_str, now_str),
                                    )
                                    aid = int(cur_a.lastrowid)

                                for sub_f in sorted(bundle_dir.rglob("*")):
                                    if sub_f.is_symlink() or not sub_f.is_file() or sub_f.name.startswith(".") or sub_f.name.startswith("~$") or sub_f.name in README_NAMES:
                                        continue
                                    _upsert_synced_doc(
                                        conn, sub_f, ws_root, existing_docs, seen_rel_paths,
                                        cat_name=acat_name, now_str=now_str, stats=stats,
                                        archive_id=aid, forced_role="archive",
                                        pre_parsed=pre_parsed, move_sources=move_sources, detached_docs=detached_docs,
                                    )
                                if not rm_path.exists():
                                    write_archive_readme_file(conn, aid)

                # ---------- C. 同步【📌 重要事项记录 (important_records)】目录 ----------
                records_by_id = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM important_records").fetchall()}
                records_by_rel = {r["folder_rel_path"]: dict(r) for r in records_by_id.values()}
                rec_root = ws_root / RECORD_ROOT_DIRNAME
                if rec_root.exists() and rec_root.is_dir() and not rec_root.is_symlink():
                    for rcat_dir in sorted(rec_root.iterdir()):
                        if rcat_dir.is_symlink() or not rcat_dir.is_dir() or rcat_dir.name.startswith("."):
                            continue
                        rcat_name = rcat_dir.name
                        for item_entry in sorted(rcat_dir.iterdir()):
                            if item_entry.is_symlink() or item_entry.name.startswith(".") or item_entry.name.startswith("~$") or item_entry.name == ".gitkeep":
                                continue
                            if item_entry.is_dir():
                                rel_rec = str(item_entry.relative_to(ws_root)).replace("\\", "/")
                                rm_path = item_entry / "00_重要事项内容.md"
                                rid = _extract_anchor_id(rm_path, "gw_record_id")
                                if ("important_records", rid) in detached_ids or (not rid and rel_rec in detached_folders):
                                    continue
                                rec_obj = records_by_id.get(rid) or records_by_rel.get(rel_rec)
                                if rec_obj and is_duplicate("gw_record_id", rec_obj, rel_rec):
                                    continue
                                if rec_obj:
                                    rid = int(rec_obj["id"])
                                    if rec_obj["folder_rel_path"] != rel_rec or rec_obj["category"] != rcat_name:
                                        old_rel_prefix = (rec_obj["folder_rel_path"] or "").rstrip("/") + "/"
                                        new_rel_prefix = rel_rec.rstrip("/") + "/"
                                        conn.execute(
                                            "UPDATE important_records SET folder_rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                                            (rel_rec, rcat_name, now_str, rid),
                                        )
                                        if old_rel_prefix != "/":
                                            for md in conn.execute("SELECT id, rel_path FROM documents WHERE record_id = ?", (rid,)).fetchall():
                                                old_rp = md["rel_path"] or ""
                                                if old_rp.startswith(old_rel_prefix):
                                                    new_rp = new_rel_prefix + old_rp[len(old_rel_prefix):]
                                                    conn.execute(
                                                        "UPDATE documents SET rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                                                        (new_rp, rcat_name, now_str, md["id"]),
                                                    )
                                                    _sync_fts_doc(conn, md["id"])
                                                    if old_rp in existing_docs:
                                                        rec_m = existing_docs.pop(old_rp)
                                                        rec_m["rel_path"] = new_rp
                                                        rec_m["category"] = rcat_name
                                                        existing_docs[new_rp] = rec_m
                                        rec_obj["folder_rel_path"] = rel_rec
                                        rec_obj["category"] = rcat_name
                                    _import_readme(conn, "important_records", rec_obj, rm_path)
                                else:
                                    cur_r = conn.execute(
                                        """
                                        INSERT INTO important_records (
                                            title, category, content_md, tags_json, primary_doc_id,
                                            is_pinned, sort_order, folder_rel_path, readme_mtime, created_at, updated_at
                                        ) VALUES (?, ?, '', '[]', NULL, 0, 0, ?, 0, ?, ?)
                                        """,
                                        (item_entry.name, rcat_name, rel_rec, now_str, now_str),
                                    )
                                    rid = int(cur_r.lastrowid)

                                first_doc_id = None
                                for sub_f in sorted(item_entry.rglob("*")):
                                    if sub_f.is_symlink() or not sub_f.is_file() or sub_f.name.startswith(".") or sub_f.name.startswith("~$") or sub_f.name in README_NAMES:
                                        continue
                                    did = _upsert_synced_doc(
                                        conn, sub_f, ws_root, existing_docs, seen_rel_paths,
                                        cat_name=rcat_name, now_str=now_str, stats=stats,
                                        record_id=rid, forced_role="record",
                                        pre_parsed=pre_parsed, move_sources=move_sources, detached_docs=detached_docs,
                                    )
                                    if first_doc_id is None:
                                        first_doc_id = did
                                if first_doc_id is not None:
                                    conn.execute(
                                        "UPDATE important_records SET primary_doc_id = COALESCE(primary_doc_id, ?) WHERE id = ?",
                                        (first_doc_id, rid),
                                    )
                                if not rm_path.exists():
                                    write_record_readme_file(conn, rid)

                # ---------- D. 清理磁盘上已移除的文件索引及孤儿目录记录（带空盘熔断保护，防止挂载盘掉线清空数据库） ----------
                # 长时间扫描途中发生卸载时，回滚本轮索引更新，尤其不能执行删除。
                if get_workspace_root() != ws_root:
                    raise WorkspaceUnavailable("扫描期间资料库发生变化，本次同步已取消。")
                _total_known = len(existing_docs) + len(tasks) + len(archives_by_id) + len(records_by_id)
                _disk_has_any = bool(seen_rel_paths) or any(
                    (ws_root / t_o["folder_rel_path"]).exists()
                    for t_o in list(tasks.values())[:20]
                    if t_o.get("folder_rel_path")
                )
                if unresolved or stats.get("deferred") or (_total_known >= 5 and not _disk_has_any):
                    logger.warning("sync_filesystem: 扫描未完成、存在重复目录或磁盘为空，已暂停清理。")
                    conn.commit()
                    return stats

                for rel_p, doc_rec in existing_docs.items():
                    if rel_p not in seen_rel_paths:
                        abs_p = ws_root / rel_p
                        if not abs_p.exists():
                            conn.execute("DELETE FROM documents WHERE id = ?", (doc_rec["id"],))
                            if doc_rec["record_id"]:
                                _reselect_record_primary_doc(conn, doc_rec["record_id"], doc_rec["id"])
                            if doc_rec["task_id"]:
                                dirty_task_readme_ids.add(doc_rec["task_id"])
                            _delete_fts_doc(conn, doc_rec["id"])
                            stats["removed"] += 1

                for tid, t_obj in tasks.items():
                    frel = t_obj.get("folder_rel_path") or ""
                    if frel and not (ws_root / frel).exists():
                        cleanup_schedules_on_task_delete(conn, tid)
                        conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
                        stats["removed"] += 1

                for aid, a_obj in archives_by_id.items():
                    frel = a_obj.get("folder_rel_path") or ""
                    if frel and not (ws_root / frel).exists():
                        for d_r in conn.execute("SELECT id FROM documents WHERE archive_id = ?", (aid,)).fetchall():
                            _delete_fts_doc(conn, d_r["id"])
                        conn.execute("DELETE FROM documents WHERE archive_id = ?", (aid,))
                        conn.execute("DELETE FROM archives WHERE id = ?", (aid,))
                        stats["removed"] += 1

                for rid, r_obj in records_by_id.items():
                    frel = r_obj.get("folder_rel_path") or ""
                    if frel and not (ws_root / frel).exists():
                        for d_r in conn.execute("SELECT id FROM documents WHERE record_id = ?", (rid,)).fetchall():
                            _delete_fts_doc(conn, d_r["id"])
                        conn.execute("DELETE FROM documents WHERE record_id = ?", (rid,))
                        conn.execute("DELETE FROM important_records WHERE id = ?", (rid,))
                        stats["removed"] += 1

                for doc in existing_docs.values():
                    previous = previous_tasks.get(doc["id"])
                    if previous and previous != doc.get("task_id"):
                        dirty_task_readme_ids.add(previous)
                for _dirty_tid in sorted(dirty_task_readme_ids):
                    if (tasks.get(_dirty_tid) or {}).get("folder_rel_path") and (ws_root / tasks[_dirty_tid]["folder_rel_path"]).exists():
                        try:
                            write_task_readme_file(conn, _dirty_tid)
                        except Exception as _rm_err:
                            logger.warning("刷新任务 %s 说明文档失败: %s", _dirty_tid, _rm_err)
                conn.commit()

        # 本轮扫描期间发生的变化不能被最后一次快照吞掉，下一轮再核对。
        new_snap = {} if stats.get("deferred") else current_snap
        with _SYNC_STATE_LOCK:
            _LAST_SYNC_TIME = time.time()
            _FILE_STAT_SNAPSHOT = new_snap
            _LAST_SYNC_STATS = dict(stats)
        return stats
    except WorkspaceUnavailable:
        stats.update(skipped=1, workspace_offline=1)
        return stats
    finally:
        _SYNC_RUNNING_LOCK.release()


def start_background_sync_thread(interval: float = 15.0) -> threading.Thread:
    """启动轻量后台守护线程：每 15 秒增量检测磁盘变动并定期检查周期性任务派生，受防重入保护"""
    def _worker():
        last_recurring_check = time.time()
        while not _BG_SYNC_STOP.wait(interval):
            if not workspace_is_available():
                continue
            try:
                sync_filesystem(force=False)
            except Exception as e:
                logger.warning("Background sync_filesystem error: %s", e)
            now_t = time.time()
            if now_t - last_recurring_check >= 60.0:
                last_recurring_check = now_t
                try:
                    check_and_spawn_all_recurring()
                except Exception as e:
                    logger.warning("Background check_and_spawn_all_recurring error: %s", e)

    t = threading.Thread(target=_worker, name="gw-bg-sync", daemon=True)
    t.start()
    return t


def _move_task_folder_to_category(
    conn: sqlite3.Connection,
    ws_root: Path,
    task_id: int,
    new_cat: str,
    new_title: Optional[str] = None,
    new_status: Optional[str] = None,
    prefix_archived: bool = False,
    batch=None, restore_rel: Optional[str] = None,
) -> Tuple[str, str]:
    t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not t_row:
        return "", ""
    t = dict(t_row)
    title_use = sanitize_filename(new_title if new_title is not None else t["title"])
    cat_use = sanitize_filename(new_cat or t["category"])
    status_use = new_status if new_status is not None else t["status"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    old_rel_folder = t.get("folder_rel_path") or ""
    new_rel_folder = old_rel_folder
    if old_rel_folder:
        old_abs = ws_root / old_rel_folder
        old_leaf = Path(old_rel_folder).name
        date_match = re.search(r"(\d{4}-\d{2}-\d{2})", old_leaf)
        date_prefix = date_match.group(1) if date_match else (t["created_at"][:10] if t.get("created_at") else datetime.now().strftime("%Y-%m-%d"))

        if title_use != t["title"]:
            folder_leaf = sanitize_filename(f"{date_prefix}_{title_use}")
        else:
            folder_leaf = re.sub(r"^\[已办\]_", "", old_leaf)

        if prefix_archived and status_use == "archived":
            if not folder_leaf.startswith("[已办]_"):
                folder_leaf = _bounded_component("[已办]_" + folder_leaf)

        if not old_abs.is_dir() or old_abs.is_symlink() or not _is_safe_subpath(old_abs, ws_root) or old_abs.resolve() == ws_root:
            raise ReadmeConflict("原事项目录不可用，未修改。请同步本地资料后重试。")
        target_cat_dir = ensure_category_dir(ws_root, cat_use, scope="task", batch=batch)
        new_abs = target_cat_dir / _bounded_component(folder_leaf, dest_dir=target_cat_dir)
        if restore_rel is not None:
            new_abs = ws_root / restore_rel
            if not _is_safe_subpath(new_abs, ws_root) or new_abs.parent != old_abs.parent:
                raise ReadmeConflict("原事项目录已变更，未撤销本批。")
        if old_abs.exists() and old_abs.resolve() != new_abs.resolve():
            if restore_rel is not None and (new_abs.exists() or new_abs.is_symlink()):
                raise ReadmeConflict("原事项目录已被占用，未覆盖，未撤销本批。")
            counter = 2
            while new_abs.exists() and new_abs.resolve() != old_abs.resolve():
                new_abs = target_cat_dir / _bounded_component(folder_leaf, counter=counter, dest_dir=target_cat_dir)
                counter += 1
            if batch is None:
                shutil.move(str(old_abs), str(new_abs))
            else:
                batch.move(old_abs, new_abs)
            new_rel_folder = str(new_abs.relative_to(ws_root)).replace("\\", "/")
            docs_in_task = conn.execute("SELECT id, rel_path FROM documents WHERE task_id = ?", (task_id,)).fetchall()
            for dr in docs_in_task:
                old_doc_rel = dr["rel_path"]
                if old_doc_rel.startswith(old_rel_folder + "/"):
                    updated_doc_rel = new_rel_folder + old_doc_rel[len(old_rel_folder):]
                    conn.execute(
                        "UPDATE documents SET rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                        (updated_doc_rel, cat_use, now_str, dr["id"]),
                    )
                    _sync_fts_doc(conn, dr["id"])
    return cat_use, new_rel_folder


def _update_auto_deadline(conn, task_id, deadline, clock, now):
    # Never reschedule manually maintained appointments or promoted milestones.
    where = (" WHERE task_id=? AND source='task_auto' AND is_auto_weak=1 AND is_deleted=0 "
             "AND category='节点' AND title LIKE '【截止】%'")
    if not deadline:
        conn.execute("UPDATE schedules SET is_deleted=1,updated_at=?" + where, (now, task_id))
    else:
        result = conn.execute("UPDATE schedules SET start_date=?,start_time=?,all_day=?,updated_at=?" + where,
                              (deadline, clock, int(not clock), now, task_id))
        if not result.rowcount and not conn.execute(
                "SELECT 1 FROM schedules WHERE task_id=? AND source='task_auto' AND is_deleted=0", (task_id,)).fetchone():
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            maybe_auto_create_schedule_for_task(conn, dict(row))


def compute_deadline_badge(deadline_str: str, status: str) -> Dict[str, Any]:
    if status == "archived":
        return {"level": "archived", "label": "已办结归档", "days_left": 9999}
    if not deadline_str:
        return {"level": "routine", "label": "常态化/持续", "days_left": 999}
    try:
        dl = datetime.strptime(deadline_str[:10], "%Y-%m-%d").date()
        today = date.today()
        diff = (dl - today).days
        if diff < 0:
            return {"level": "danger", "label": f"已超期 {abs(diff)} 天 ({deadline_str})", "days_left": diff}
        elif diff == 0:
            return {"level": "danger", "label": f"今日到期 ({deadline_str})", "days_left": 0}
        elif diff <= 3:
            return {"level": "warning", "label": f"剩 {diff} 天 ({deadline_str})", "days_left": diff}
        else:
            return {"level": "normal", "label": f"剩 {diff} 天 ({deadline_str})", "days_left": diff}
    except Exception:
        return {"level": "routine", "label": deadline_str, "days_left": 999}


_REFERENCE_ROLES = ("draft", "template", "historical", "record")
_REFERENCE_SKIP = ("image", "audio", "video")


def _reference_pool(conn: sqlite3.Connection, task_id: int) -> List[Dict[str, Any]]:
    """只读轻字段，不因最新来文/本事项附件的数量而挤掉真正的旧稿。"""
    rows = conn.execute(
        "SELECT id,task_id,filename,rel_path,category,doc_role,is_starred,"
        "substr(extracted_text,1,240) AS content_preview FROM documents "
        "WHERE doc_role IN (?,?,?,?) AND (task_id IS NULL OR task_id<>?)",
        (*_REFERENCE_ROLES, task_id))
    result = []
    for row in rows:
        if _get_media_kind(row["filename"]) not in _REFERENCE_SKIP:
            doc = dict(row)
            doc["is_starred"] = bool(doc["is_starred"])
            result.append(doc)
    return result


def _task_references(conn: sqlite3.Connection, task: sqlite3.Row, query: str) -> List[Dict[str, Any]]:
    """推荐先评分再截取；主动查找则按文件名、正文、分类、标签逐字匹配。"""
    task_id = int(task["id"])
    if not query:
        return find_similar_library_docs_fast(
            _reference_pool(conn, task_id), task["title"], task["summary"] or "",
            exclude_task_id=task_id, category=task["category"] or "", conn=conn)

    words = list(dict.fromkeys(query.casefold().split()))

    def score(filename, category, tags, content):
        if _get_media_kind(filename) in _REFERENCE_SKIP:
            return 0
        fields = [(field or "").casefold() for field in (filename, category, tags, content)]
        if not all(any(word in field for field in fields) for word in words):
            return 0
        return 1 + sum(word in fields[0] for word in words)

    conn.create_function("gw_ref_score", 4, score)
    rows = conn.execute(
        "SELECT id,task_id,filename,rel_path,category,doc_role,is_starred,"
        "gw_ref_score(filename,category,tags_json,extracted_text) AS score "
        "FROM documents WHERE doc_role IN (?,?,?,?) AND (task_id IS NULL OR task_id<>?) "
        "AND score>0 ORDER BY score DESC,is_starred DESC,id DESC LIMIT 20",
        (*_REFERENCE_ROLES, task_id))
    return [dict(row) for row in rows]


def find_similar_library_docs_fast(
    light_docs: List[Dict[str, Any]],
    title: str,
    summary: str,
    exclude_task_id: Optional[int] = None,
    limit: int = 4,
    category: str = "",
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    term_weights = extract_reference_terms(title, summary)
    if not term_weights:
        return []

    candidates = [
        d for d in light_docs
        if (exclude_task_id is None or d.get("task_id") != exclude_task_id)
        and d.get("doc_role") in _REFERENCE_ROLES
        and d.get("media_kind") not in _REFERENCE_SKIP
    ]
    if not candidates:
        return []

    fts_bonus: Dict[int, float] = {}
    if conn is not None and _has_fts(conn):
        top_terms = [t for t, _ in sorted(term_weights.items(), key=lambda x: -x[1])[:8]]
        fts_parts = []
        for t in top_terms:
            seg = _cjk_segment_for_fts(t).strip()
            if seg:
                fts_parts.append(f'"{seg.replace(chr(34), "")}"')
        if fts_parts:
            fts_q = " OR ".join(fts_parts)
            try:
                rows_fts = conn.execute(
                    "SELECT doc_id, bm25(documents_fts, 0, 5.0, 1.5, 2.5, 1.0) AS rank "
                    "FROM documents_fts JOIN documents AS d ON d.id = documents_fts.rowid "
                    "WHERE documents_fts MATCH ? AND d.doc_role IN (?,?,?,?) "
                    "AND (? IS NULL OR d.task_id IS NULL OR d.task_id<>?) ORDER BY rank LIMIT 25",
                    (fts_q, *_REFERENCE_ROLES, exclude_task_id, exclude_task_id),
                ).fetchall()
                for idx_r, rf in enumerate(rows_fts):
                    fts_bonus[int(rf["doc_id"])] = max(1.0, 6.0 - idx_r * 0.25)
            except Exception:
                pass

    n_docs = max(1, len(candidates))
    doc_freq: Dict[str, int] = {}
    if n_docs >= 5:
        for t in term_weights:
            cnt = sum(
                1 for d in candidates
                if t in (d.get("filename") or "") or t in (d.get("content_preview") or "")
            )
            doc_freq[t] = cnt

    scored = []
    for d in candidates:
        hay_title = (d.get("filename") or "")
        hay_body = (d.get("content_preview") or "")
        base_score = 0.0
        matched_terms = 0
        strong_phrase_hit = False

        for term, w in term_weights.items():
            if n_docs >= 5 and doc_freq.get(term, 0) > n_docs * 0.45 and len(term) <= 2:
                continue
            hit_t = term in hay_title
            hit_b = term in hay_body
            if hit_t or hit_b:
                matched_terms += 1
                if len(term) >= 4 and hit_t:
                    strong_phrase_hit = True
                base_score += (w * 2.5 if hit_t else 0.0) + (w * 0.9 if hit_b else 0.0)

        fts_sc = fts_bonus.get(int(d["id"]), 0.0)
        if fts_sc > 0:
            base_score += fts_sc
            if matched_terms == 0 and fts_sc >= 3.5:
                matched_terms = 2

        if base_score < 4.5 or (matched_terms < 2 and not strong_phrase_hit):
            continue

        final_score = base_score
        if category and d.get("category") == category:
            final_score *= 1.2
        if d.get("doc_role") in ("draft", "template"):
            final_score += 1.5
        if d.get("is_starred"):
            final_score += 2.0

        scored.append((final_score, {
            "id": d["id"],
            "task_id": d.get("task_id"),
            "filename": d["filename"],
            "rel_path": d["rel_path"],
            "category": d["category"],
            "doc_role": d["doc_role"],
            "is_starred": d["is_starred"],
            "match_score": round(final_score, 1),
        }))

    scored.sort(key=lambda x: (-x[0], -x[1]["id"]))
    return [item[1] for item in scored[:limit]]


def _get_media_kind(filename: str) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in VIDEO_EXTS:
        return "video"
    if ext == ".pdf":
        return "pdf"
    if ext in (".xlsx", ".xls", ".csv", ".et"):
        return "spreadsheet"
    if ext in (".pptx", ".ppt", ".dps"):
        return "presentation"
    if ext in (".docx", ".doc", ".wps", ".ofd"):
        return "document"
    return "text"


def _fast_abs_path(root: Path, rel_path: str) -> str:
    """无磁盘 syscall 的绝对路径拼接（root 已在 get_workspace_root() 中 resolve）"""
    if not rel_path:
        return ""
    return os.path.normpath(os.path.join(str(root), *rel_path.replace("\\", "/").split("/")))


def serialize_doc_light(row: Any, snippet: str = "", ws_root: Optional[Path] = None) -> Dict[str, Any]:
    d = dict(row)
    preview = d.get("content_preview")
    if preview is None:
        full_text = d.pop("extracted_text", "") or ""
        preview = full_text[:240]
    else:
        d.pop("extracted_text", None)

    d["tags"] = json.loads(d.pop("tags_json", "[]") or "[]")
    d["is_starred"] = bool(d.get("is_starred", 0))
    d["is_pinned"] = bool(d.get("is_pinned", 0))
    d["sub_folder"] = d.get("sub_folder") or ""
    d["content_preview"] = preview
    d["snippet"] = snippet or (preview[:180].replace("\n", " ") if preview else "")
    d["media_kind"] = _get_media_kind(d.get("filename", ""))
    d["media_url"] = f"/api/media/{d['id']}"
    root = ws_root or get_workspace_root()
    d["abs_path"] = _fast_abs_path(root, d.get("rel_path") or "")
    return d



_SUBFOLDER_CACHE: Dict[str, Tuple[float, List[str]]] = {}
_SUBFOLDER_CACHE_LOCK = threading.Lock()
_SUBFOLDER_CACHE_TTL = 8.0


def _list_task_subfolders_cached(root: Path, folder_rel: str) -> List[str]:
    now_t = time.monotonic()
    key = f"{root}|{folder_rel}"
    with _SUBFOLDER_CACHE_LOCK:
        cached = _SUBFOLDER_CACHE.get(key)
        if cached and (now_t - cached[0]) < _SUBFOLDER_CACHE_TTL:
            return cached[1]
    names: List[str] = []
    f_abs = root / folder_rel
    try:
        if f_abs.is_dir() and not f_abs.is_symlink():
            for child in f_abs.iterdir():
                if not child.is_symlink() and child.is_dir() and not child.name.startswith("."):
                    names.append(child.name)
    except OSError:
        pass
    with _SUBFOLDER_CACHE_LOCK:
        if len(_SUBFOLDER_CACHE) > 512:
            _SUBFOLDER_CACHE.clear()
        _SUBFOLDER_CACHE[key] = (now_t, names)
    return names


def _invalidate_subfolder_cache(folder_rel: str = "") -> None:
    with _SUBFOLDER_CACHE_LOCK:
        if not folder_rel:
            _SUBFOLDER_CACHE.clear()
        else:
            for k in [k for k in _SUBFOLDER_CACHE if k.endswith(f"|{folder_rel}")]:
                _SUBFOLDER_CACHE.pop(k, None)


def serialize_task(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    include_refs: bool = True,
    preloaded_docs: Optional[List[Dict[str, Any]]] = None,
    ws_root: Optional[Path] = None,
    docs_by_task: Optional[Dict[int, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    t = dict(row)
    t.pop("readme_mtime", None)
    t["tracking"] = reports.followup(t)
    t["tracking_revision"] = reports.signature(t["tracking"])
    t.pop("followup_json", None)
    t["checklist"] = json.loads(t.pop("checklist_json", "[]") or "[]")
    progress = workbench_progress.normalize(json.loads(t.pop("progress_json", "[]") or "[]"), int(t["id"]))
    t["progress_logs"] = workbench_progress.serialized(progress, int(t["id"]))
    t["progress_revision"] = workbench_progress.revision(progress)
    t["is_pinned"] = bool(t.get("is_pinned", 0))
    t["is_collapsed"] = bool(t.get("is_collapsed", 0))
    t["deadline_info"] = compute_deadline_badge(t.get("deadline", ""), t.get("status", "in_progress"))
    root = ws_root or get_workspace_root()

    if docs_by_task is not None:
        task_docs = docs_by_task.get(t["id"], [])
        all_light_docs = preloaded_docs or []
    elif preloaded_docs is not None:
        task_docs = [d for d in preloaded_docs if d.get("task_id") == t["id"]]
        all_light_docs = preloaded_docs
    else:
        doc_rows = conn.execute(
            f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE task_id = ? ORDER BY id ASC",
            (t["id"],),
        ).fetchall()
        task_docs = [serialize_doc_light(r, ws_root=root) for r in doc_rows]
        if include_refs and t.get("status") != "archived":
            all_light_docs = _reference_pool(conn, t["id"])
        else:
            all_light_docs = []

    t["incoming_files"] = [d for d in task_docs if d["doc_role"] == "incoming"]
    t["drafted_files"] = [d for d in task_docs if d["doc_role"] != "incoming"]
    folder_rel = t.get("folder_rel_path") or ""
    t["folder_abs_path"] = _fast_abs_path(root, folder_rel) if folder_rel else ""

    # v3.3.0/v3.4.0：「我写的材料」单层子文件夹统计（带轻量 TTL 缓存，避免 /api/bootstrap 持锁扫盘卡顿）
    folder_counts: Dict[str, int] = {}
    if folder_rel and t.get("status") != "archived":
        for _sf_name in _list_task_subfolders_cached(root, folder_rel):
            folder_counts.setdefault(_sf_name, 0)
    for d in t["drafted_files"]:
        sf = (d.get("sub_folder") or "").strip()
        if sf:
            folder_counts[sf] = folder_counts.get(sf, 0) + 1
    t["material_folders"] = [
        {"name": name, "file_count": folder_counts[name]}
        for name in sorted(folder_counts.keys())
    ]

    # 性能优化：按需计算相似旧稿（/api/bootstrap 默认 include_refs=False，由 /api/tasks/<id>/references 异步拉取）
    if include_refs and t.get("status") != "archived":
        t["reference_docs"] = find_similar_library_docs_fast(
            all_light_docs, t["title"], t.get("summary", ""), exclude_task_id=t["id"], limit=4, category=t.get("category", ""), conn=conn
        )
    else:
        t["reference_docs"] = []
    return t


def _archive_revision(row) -> str:
    fields = ("id", "title", "category", "notes_md", "archive_date", "tags_json", "is_pinned",
              "is_quick", "linked_task_id", "linked_record_id")
    raw = json.dumps([row[key] for key in fields], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def serialize_archive(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    preloaded_docs: Optional[List[Dict[str, Any]]] = None,
    ws_root: Optional[Path] = None,
    docs_by_archive: Optional[Dict[int, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    a = dict(row)
    a.pop("readme_mtime", None)
    if "notes_md" in a:
        a["revision"] = _archive_revision(row)
    a["tags"] = json.loads(a.pop("tags_json", "[]") or "[]")
    a["is_pinned"] = bool(a.get("is_pinned", 0))
    a["is_quick"] = bool(a.get("is_quick"))
    root = ws_root or get_workspace_root()
    if docs_by_archive is not None:
        files = docs_by_archive.get(a["id"], [])
    elif preloaded_docs is not None:
        files = [d for d in preloaded_docs if d.get("archive_id") == a["id"]]
    else:
        d_rows = conn.execute(
            f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE archive_id = ? ORDER BY id ASC",
            (a["id"],),
        ).fetchall()
        files = [serialize_doc_light(r, ws_root=root) for r in d_rows]
    a["files"] = files
    a["images"] = [f for f in files if f.get("media_kind") == "image"]
    a["audios"] = [f for f in files if f.get("media_kind") == "audio"]
    a["videos"] = [f for f in files if f.get("media_kind") == "video"]
    a["other_docs"] = [f for f in files if f.get("media_kind") not in ("image", "audio", "video")]
    a["folder_abs_path"] = _fast_abs_path(root, a.get("folder_rel_path") or "") if a.get("folder_rel_path") else ""
    return a


def _record_revision(row: sqlite3.Row) -> str:
    """Version of the editable fields; timestamps have only second precision."""
    fields = ("id", "title", "category", "content_md", "tags_json", "is_pinned", "archive_date", "linked_task_id")
    raw = json.dumps([row[key] for key in fields], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class RecordConflictError(Exception):
    """The record changed since the editor was opened."""


class RecordMissingError(Exception):
    """A write targeted a record which no longer exists."""


def serialize_record(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    preloaded_docs: Optional[List[Dict[str, Any]]] = None,
    ws_root: Optional[Path] = None,
    include_structured_preview: bool = False,
    docs_by_record: Optional[Dict[int, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    rec = dict(row)
    rec.pop("readme_mtime", None)
    if "content_md" in rec:
        rec["revision"] = _record_revision(row)
    rec["tags"] = json.loads(rec.pop("tags_json", "[]") or "[]")
    rec["is_pinned"] = bool(rec.get("is_pinned", 0))
    root = ws_root or get_workspace_root()
    if docs_by_record is not None:
        files = docs_by_record.get(rec["id"], [])
    elif preloaded_docs is not None:
        files = [d for d in preloaded_docs if d.get("record_id") == rec["id"]]
    else:
        d_rows = conn.execute(
            f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE record_id = ? ORDER BY id ASC",
            (rec["id"],),
        ).fetchall()
        files = [serialize_doc_light(r, ws_root=root) for r in d_rows]

    if include_structured_preview:
        enriched_files = []
        for f in files:
            f_copy = dict(f)
            f_abs = root / f_copy["rel_path"]
            f_copy["structured_preview"] = extract_structured_preview(f_abs, doc_id=f_copy["id"])
            full_row = conn.execute("SELECT extracted_text FROM documents WHERE id = ?", (f_copy["id"],)).fetchone()
            f_copy["extracted_text"] = (full_row["extracted_text"] or "") if full_row else ""
            enriched_files.append(f_copy)
        rec["files"] = enriched_files
    else:
        rec["files"] = files

    rec["folder_abs_path"] = _fast_abs_path(root, rec.get("folder_rel_path") or "") if rec.get("folder_rel_path") else ""
    return rec


def build_highlight_snippet(text: str, keywords: List[str], max_len: int = 160) -> str:
    if not text:
        return ""
    clean = re.sub(r"\s+", " ", text).strip()
    folded = clean.casefold()
    first_pos = -1
    for kw in keywords:
        pos = folded.find(kw.casefold())
        if pos != -1 and (first_pos == -1 or pos < first_pos):
            first_pos = pos
    if first_pos == -1:
        return clean[:max_len]
    start = max(0, first_pos - 35)
    end = min(len(clean), start + max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


def _id_batches(conn: sqlite3.Connection, ids: List[int]):
    """老版 Python 无 getlimit；400 也给历史 SQLite 的 999 变量上限留余量。"""
    size = 400
    if hasattr(conn, "getlimit"):
        size = max(1, min(size, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)))
    for offset in range(0, len(ids), size):
        yield ids[offset:offset + size]


# 工作台导航与筛选要覆盖所有待办，但卡片正文、空目录扫描只属于当前页。
# 旧 API 默认仍给出原有完整结构；compact 模式中的文件行按 columns 描述，传输一次。
_TASK_PAGE_SIZE = 40


def agent_task_page(conn, status="", category="", page=1, limit=15):
    """Agent 列表只枚举一页元数据，单条详情另取。"""
    conditions, params = [], []
    for column, value in (("status", status), ("category", category)):
        if value:
            conditions.append(column + "=?")
            params.append(value)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    page, limit = max(1, min(int(page), 1000000)), max(1, min(int(limit), 50))
    total = conn.execute("SELECT count(*) FROM tasks" + where, params).fetchone()[0]
    rows = conn.execute("SELECT id,title,status,deadline,deadline_time,priority,doc_number,category FROM tasks" +
                        where + " ORDER BY (status='archived'),is_pinned DESC,deadline='',deadline ASC,id DESC"
                        " LIMIT ? OFFSET ?", [*params, limit, (page - 1) * limit])
    result = [{k: v for k, v in dict(r).items() if v not in (None, "")} for r in rows]
    return {"ok": True, "count": len(result), "total": total, "page": page,
            "has_more": page * limit < total, "tasks": result}


def _workbench_index(conn: sqlite3.Connection) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    tasks = []
    for row in conn.execute(
            "SELECT id,title,category,doc_number,issuing_org,priority,deadline,status,is_pinned,"
            "is_collapsed,folder_rel_path,created_at,updated_at,completed_at,received_date,deadline_time,short_title,recurring_id,"
            "COALESCE(raw_notice_text,'')<>'' AS has_notice FROM tasks ORDER BY is_pinned DESC,id DESC"):
        task = dict(row)
        task["deadline_info"] = compute_deadline_badge(task["deadline"], task["status"])
        tasks.append(task)
    files = conn.execute(
        # 标准相对路径可由已下发的父目录和文件名无损拼回；非标准/多层目录原样保留。
        "SELECT d.id,d.task_id,d.filename,d.doc_role,d.sub_folder,d.is_starred,d.is_pinned,d.file_size,"
        "d.updated_at,d.content_hash,CASE WHEN d.rel_path=t.folder_rel_path||'/'||d.filename THEN NULL "
        "ELSE d.rel_path END AS rel_path FROM documents d JOIN tasks t ON t.id=d.task_id "
        "ORDER BY d.is_starred DESC,d.id DESC"
    )
    return tasks, {"columns": [d[0] for d in files.description], "rows": [tuple(r) for r in files]}


def _workbench_details(conn: sqlite3.Connection, ids: List[int], root: Path) -> List[Dict[str, Any]]:
    """仅补本页卡片字段。通知原文由单条详情接口读取，不能拿摘要冒充可编辑正文。"""
    data = []
    for batch in _id_batches(conn, ids):
        marks = ",".join("?" for _ in batch)
        rows = conn.execute(
            "SELECT id,source_channel,summary,checklist_json,progress_json,folder_rel_path,status,followup_json "
            f"FROM tasks WHERE id IN ({marks})", batch)
        for row in rows:
            rel = row["folder_rel_path"] or ""
            folders = _list_task_subfolders_cached(root, rel) if rel and row["status"] != "archived" else []
            tracking = reports.followup(dict(row))
            progress = workbench_progress.normalize(json.loads(row["progress_json"] or "[]"), row["id"])
            data.append({
                "tracking": tracking, "tracking_revision": reports.signature(tracking),
                "id": row["id"], "source_channel": row["source_channel"], "summary": row["summary"],
                "checklist": json.loads(row["checklist_json"] or "[]"),
                "progress_logs": workbench_progress.serialized(progress, row["id"]),
                "progress_revision": workbench_progress.revision(progress),
                "folder_abs_path": _fast_abs_path(root, rel),
                "material_folders": [{"name": name} for name in folders],
            })
    return data


def _docs_for_owners(conn: sqlite3.Connection, owner: str, ids: List[int],
                     root: Path, *, starred_first: bool = False) -> Dict[int, List[Dict[str, Any]]]:
    if owner not in ("task_id", "archive_id", "record_id"):
        raise ValueError("未知的附件关联类型")
    groups: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    order = "is_starred DESC,id DESC" if starred_first else "id"
    for batch in _id_batches(conn, ids):
        marks = ",".join("?" for _ in batch)
        for row in conn.execute(
                f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE {owner} IN ({marks}) ORDER BY {order}", batch):
            groups[int(row[owner])].append(serialize_doc_light(row, ws_root=root))
    return groups


def _search_documents(conn: sqlite3.Connection, keywords: List[str], title_only: bool,
                      category: str, role: str, limit: int, root: Path,
                      compact: bool) -> List[Dict[str, Any]]:
    where = []
    params: Dict[str, Any] = {"lim": limit}
    if category:
        where.append("d.category=:cat")
        params["cat"] = category
    if role:
        where.append("d.doc_role=:role")
        params["role"] = role
    fields = ["filename"] if title_only else ["filename", "category", "tags_json", "extracted_text"]
    if keywords:
        where.append("gw_contains(" + ",".join("d." + f for f in fields) + ")")
    # 只把必然存在的中文二元词作为候选筛选，不能以英文前缀替代原文子串。
    # 最终逐词、逐字段按字面量复核，先复核再 LIMIT，混合单字和标点也不会遗漏。
    runs = [run for kw in keywords for run in re.findall(r"[\u4e00-\u9fa5]{2,}", kw)]
    match_expr = _build_fts_match_expr(runs) if runs and not title_only and _has_fts(conn) else ""
    cols = ("d.id,d.task_id,d.archive_id,d.record_id,d.filename,d.rel_path,d.category,d.doc_role,"
            "d.sub_folder,d.file_type,d.file_size,d.mtime,d.tags_json,d.is_starred,d.is_pinned,"
            "d.created_at,d.updated_at,")
    cols += "d.extracted_text" if keywords and not title_only else "substr(d.extracted_text,1,240) AS content_preview"

    def select(use_fts: bool):
        clauses = list(where)
        sql = f"SELECT {cols} FROM documents d "
        order = "d.is_starred DESC, d.id DESC"
        if use_fts:
            sql += "JOIN documents_fts ON documents_fts.rowid=d.id "
            clauses.insert(0, "documents_fts MATCH :terms")
            params["terms"] = match_expr
            order = "bm25(documents_fts), " + order
        if clauses:
            sql += "WHERE " + " AND ".join(clauses)
        return conn.execute(sql + " ORDER BY " + order + " LIMIT :lim", params)

    try:
        rows = select(bool(match_expr))
    except sqlite3.OperationalError:
        if not match_expr:
            raise
        # 部分旧 SQLite 编译时无 FTS5；查询表达式过长时也保持相同的逐字语义。
        rows = select(False)
    result = []
    for row in rows:
        snip = ""
        if keywords:
            sources = [row["filename"]] if title_only else [
                row["extracted_text"], row["filename"], row["category"], row["tags_json"]]
            best = next((s for s in sources if s and any(k.casefold() in s.casefold() for k in keywords)), "")
            snip = build_highlight_snippet(best, keywords)
        if compact:
            doc = {k: row[k] for k in ("id", "task_id", "archive_id", "record_id", "filename", "category", "doc_role")}
            doc["snippet"] = snip
        else:
            doc = serialize_doc_light(row, snippet=snip, ws_root=root)
        result.append(doc)
    return result


def execute_search(
    query: str,
    scope: str = "full",
    category: str = "",
    doc_role: str = "",
    limit: int = 200,
    compact: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """全局检索：标题/文号严格限字段。默认仍返回 CLI 与旧客户端使用的完整关联结构。"""
    keywords = list(dict.fromkeys((query or "").split()))
    folded = [kw.casefold() for kw in keywords]
    title_only = scope == "title"
    root = get_workspace_root()
    eff_limit = max(1, min(int(limit or 200), 1000))

    def contains(*fields: Any) -> bool:
        texts = [(s or "").casefold() for s in fields]
        return all(any(word in text for text in texts) for word in folded)

    with db_conn() as conn:
        conn.execute("BEGIN")
        conn.create_function("gw_contains", -1, contains)
        docs = _search_documents(conn, keywords, title_only, category, doc_role, eff_limit, root, compact)
        # 取命中附件的父项，不把整库 ID 拼成 IN；按主键之外的排序也不会丢掉结果。
        linked = {key: {d[key]: d["snippet"] for d in docs if d.get(key)}
                  for key in ("task_id", "archive_id", "record_id")}

        def search_owners(table: str, owner: str, fields: List[str], order: str):
            is_task = owner == "task_id"
            parents = linked.get(owner, {}) if not title_only else {}
            conn.create_function("gw_linked", 1, lambda ident: ident in parents)
            args = ["p." + name for name in fields]
            where, params = [], []
            if category:
                where.append("p.category=?")
                params.append(category)
            if keywords:
                if not is_task and not title_only:
                    args.append(f"(SELECT group_concat(filename,' ') FROM documents WHERE {owner}=p.id)")
                where.append("(gw_linked(p.id) OR gw_contains(" + ",".join(args) + "))")
            sql = f"SELECT p.* FROM {table} p"
            if where:
                sql += " WHERE " + " AND ".join(where)
            rows = conn.execute(sql + f" ORDER BY {order} LIMIT ?", [*params, eff_limit]).fetchall()
            ids = [r["id"] for r in rows]
            groups = {} if compact else _docs_for_owners(conn, owner, ids, root)
            file_counts: Dict[int, int] = {}
            if compact and table == "archives":
                for batch in _id_batches(conn, ids):
                    marks = ",".join("?" for _ in batch)
                    file_counts.update(conn.execute(
                        f"SELECT archive_id,count(*) FROM documents WHERE archive_id IN ({marks}) GROUP BY archive_id",
                        batch))
            result = []
            for row in rows:
                if compact:
                    item = {k: row[k] for k in ("id", "title", "category", "doc_number", "archive_date")
                            if k in row.keys()}
                    if table == "archives":
                        item["file_count"] = file_counts.get(row["id"], 0)
                        item["is_quick"] = bool(row["is_quick"])
                elif is_task:
                    item = serialize_task(conn, row, include_refs=False, ws_root=root, docs_by_task=groups)
                elif table == "archives":
                    item = serialize_archive(conn, row, ws_root=root, docs_by_archive=groups)
                else:
                    item = serialize_record(conn, row, ws_root=root, docs_by_record=groups)
                if keywords:
                    snippet = parents.get(row["id"])
                    if not snippet:
                        hay = " ".join(row[f] or "" for f in fields)
                        snippet = build_highlight_snippet(hay, keywords)
                    item["match_snippet"] = snippet
                result.append(item)
            return result

        tasks = search_owners("tasks", "task_id",
                              ["title", "doc_number"] + ([] if title_only else [
                                  "issuing_org", "summary", "raw_notice_text", "checklist_json", "progress_json"]),
                              "p.is_pinned DESC,p.id DESC")
        archives = search_owners("archives", "archive_id",
                                 ["title"] + ([] if title_only else ["archive_date", "category", "notes_md", "tags_json"]),
                                 "p.is_pinned DESC,p.archive_date DESC,p.id DESC")
        records = search_owners("important_records", "record_id",
                                ["title"] + ([] if title_only else ["category", "content_md", "tags_json"]),
                                "p.is_pinned DESC,p.sort_order ASC,p.id DESC")
        return tasks, docs, archives, records


def _context_rank(rows, words: List[str], title_weight: int, limit: int,
                  *, id_desc: bool) -> List[int]:
    """只保留前 K 个 (分数, ID)，不把整库正文和所有命中附件挂到内存里。"""
    best: List[Tuple[int, int]] = []
    for row in rows:
        title = (row[1] or "").lower()
        remaining = [word for word in words if word not in title]
        score = (len(words) - len(remaining)) * title_weight
        if remaining:
            hay = " ".join(str(v or "") for v in row[1:]).lower()
            score += sum(word in hay for word in remaining)
        if not score:
            continue
        item = (score, row[0])
        if len(best) < limit:
            heapq.heappush(best, item)
        elif item > best[0]:
            heapq.heapreplace(best, item)
        # 已按 ID 降序遍历且全部满分，后续不可能挤入前 K；星标优先的文件流不适用。
        if id_desc and len(best) == limit and best[0][0] == len(words) * title_weight:
            break
    return [ident for _, ident in sorted(best, reverse=True)]


def _context_search(conn: sqlite3.Connection, kws: List[str], category: str, root: Path,
                    *, with_chunk: bool):
    """与普通检索使用同一套轻量附件，保留问答的 OR、标题权重、星标及 ID 次序。"""
    if not kws:
        return [], [], [], []
    words = [kw.lower() for kw in kws]
    category_where = " WHERE category=?" if category else ""
    params = [category] if category else []

    def selected_rows(table: str, ids: List[int]):
        # 表名均来自下方固定清单。只读取入选的完整实体，再按打分顺序返回。
        by_id = {}
        for batch in _id_batches(conn, ids):
            marks = ",".join("?" for _ in batch)
            by_id.update((r["id"], r) for r in conn.execute(
                f"SELECT * FROM {table} WHERE id IN ({marks})", batch))
        return [by_id[ident] for ident in ids]

    def owners(table: str, owner: str, fields: Tuple[str, ...], weight: int, limit: int):
        rows = conn.execute(
            f"SELECT id,{','.join(fields)} FROM {table}{category_where} ORDER BY id DESC", params)
        ids = _context_rank(rows, words, weight, limit, id_desc=True)
        rows.close()
        groups = _docs_for_owners(conn, owner, ids, root, starred_first=True)
        result = []
        for row in selected_rows(table, ids):
            if owner == "task_id":
                obj = serialize_task(conn, row, include_refs=False, ws_root=root, docs_by_task=groups)
                source = " ".join(str(row[f]) for f in fields).lower()
            elif owner == "record_id":
                obj = serialize_record(conn, row, ws_root=root, docs_by_record=groups)
                source = row["content_md"] or row["title"]
            else:
                obj = serialize_archive(conn, row, ws_root=root, docs_by_archive=groups)
                source = row["notes_md"] or row["title"]
            obj["match_snippet"] = build_highlight_snippet(source, kws)
            result.append(obj)
        return result

    tasks = owners("tasks", "task_id",
                   ("title", "doc_number", "issuing_org", "summary", "raw_notice_text", "progress_json"), 2, 10)
    records = owners("important_records", "record_id", ("title", "category", "content_md", "tags_json"), 3, 8)
    archives = owners("archives", "archive_id",
                      ("title", "archive_date", "category", "notes_md", "tags_json"), 3, 8)

    # 先限定所选分类，再按原有星标/编号优先级取候选，避免别的分类耗尽 120 或 200 个名额。
    base = "SELECT id,filename,extracted_text FROM documents" + category_where
    order = " ORDER BY is_starred DESC,id DESC"
    expr = _build_fts_match_expr(kws, join_op="OR")
    ids = []
    if expr and _has_fts(conn):
        sql = base + (" AND " if category else " WHERE ") + (
            "id IN (SELECT rowid FROM documents_fts WHERE documents_fts MATCH ?)")
        try:
            ids = _context_rank(conn.execute(sql + order + " LIMIT 120", [*params, expr]),
                                words, 3, 15, id_desc=False)
        except sqlite3.OperationalError as exc:
            logger.warning("问答候选索引不可用，使用普通检索：%s", exc)
    if not ids:
        ids = _context_rank(conn.execute(base + order + " LIMIT 200", params),
                            words, 3, 15, id_desc=False)
    docs = []
    for row in selected_rows("documents", ids):
        snippet = build_highlight_snippet(row["extracted_text"] or row["filename"], kws)
        doc = serialize_doc_light(row, snippet=snippet, ws_root=root)
        if with_chunk:
            doc["extracted_text_chunk"] = (row["extracted_text"] or "")[:2000]
        docs.append(doc)
    return tasks, docs, archives, records


class IntakeWriteError(RuntimeError):
    pass


class _IntakeBatch(contextlib.ExitStack):
    """伴随 SQLite 事务回退本批文件，永远不递归删除或覆盖已有附件。"""
    committed = False
    _isolation_dir = None
    _isolation_root = None
    _isolation_identity = ""
    _isolation_count = 0

    def __exit__(self, exc_type, exc, tb):
        try:
            result = super().__exit__(exc_type, exc, tb)
        except Exception as cleanup_error:
            logger.exception("文件事务回退未完成，原件未覆盖")
            if self._isolation_dir is not None:
                _DELETE_RECOVERY_BLOCKED[self._isolation_root] = [self._isolation_dir.name]
                raise IntakeWriteError(
                    f"操作失败，原位置发生变化或无法写入，未覆盖任何文件。请先核对隔离回执 {self._isolation_dir.name}。"
                ) from cleanup_error
            raise IntakeWriteError("操作未完成，部分文件无法安全回退。请核对本地目录后再同步。") from cleanup_error
        if not self.committed and isinstance(exc, (OSError, sqlite3.Error)):
            logger.warning("已撤销文件操作：%s", exc)
            raise IntakeWriteError("本次操作未完成，已回退本次文件变动。请检查文件占用、磁盘空间和目录权限。") from exc
        return result

    def commit(self, conn):
        if self._isolation_dir is not None:
            conn.execute(
                "INSERT INTO workspace_delete_batches(id,identity,committed_at) VALUES(?,?,?)",
                (self._isolation_dir.name, self._isolation_identity, datetime.now().isoformat(timespec="seconds")),
            )
        conn.commit()
        self.committed = True
        self.pop_all()

    def recovery_result(self):
        if not self.committed or not self._isolation_count:
            return {}
        return {"recovery_id": self._isolation_dir.name,
                "recovery_rel": self._isolation_dir.relative_to(self._isolation_root).as_posix(),
                "recovery_count": self._isolation_count}

    def isolate(self, ws_root, relative_path, *, directory=False):
        """保留原件，以同盘重命名隔离。不使用 copy+delete 的跨盘回退。"""
        if get_workspace_root() != ws_root:
            raise WorkspaceUnavailable("资料库已变更，没有移动原件。")
        if ws_root in _DELETE_RECOVERY_BLOCKED:
            raise ReadmeConflict("有待人工核对的删除隔离记录，暂不移除其他原件。请核对后重启工作台。")
        source = _deletion_source(ws_root, relative_path)
        if directory and source.parent == ws_root:
            raise ReadmeConflict("不会隔离完整一级分类，请先核对资料目录。")
        try:
            original = source.lstat()
        except FileNotFoundError as e:
            raise ReadmeConflict("原件或目录已移动/不存在，请先同步或选择仅移除记录。") from e
        if _is_link_or_reparse(original) or not (stat.S_ISDIR(original.st_mode) if directory else stat.S_ISREG(original.st_mode)):
            raise ReadmeConflict("原件不是普通文件或目录，未隔离。请核对原路径。")
        mount_entries = _active_delete_mount_entries()
        if directory:
            _validate_isolation_tree(source, mount_entries=mount_entries)
        else:
            _assert_isolation_mount_boundary(source, directory=False, mount_entries=mount_entries)
        if self._isolation_dir is None:
            depot = ws_root / _DELETION_RECOVERY_DIR
            depot.mkdir(mode=0o700, exist_ok=True)
            depot_st = depot.lstat()
            if _is_link_or_reparse(depot_st) or not stat.S_ISDIR(depot_st.st_mode):
                raise ReadmeConflict("隔离目录不可用，未修改任何原件。")
            receipt = depot / uuid.uuid4().hex
            receipt.mkdir(mode=0o700)
            self._isolation_root = ws_root
            self._isolation_dir = receipt
            self._isolation_identity = _WORKSPACE_BINDING[2]
            self.callback(_clean_rolled_back_receipt, receipt)
            (receipt / "items").mkdir(mode=0o700)
        ordinal = self._isolation_count + 1
        slot = self._isolation_dir / "items" / ("%06d" % ordinal)
        slot.mkdir(mode=0o700)
        dest = slot / source.name
        # 恢复清单必须早于磁盘改名；进程意外退出后可借 SQLite 回执判定提交状态。
        record = {"workspace_identity": self._isolation_identity,
                  "original_rel": source.relative_to(ws_root).as_posix(),
                  "stored_rel": dest.relative_to(self._isolation_dir).as_posix(),
                  "device": original.st_dev, "inode": original.st_ino}
        with (self._isolation_dir / "manifest.jsonl").open("ab") as out:
            out.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        _sync_isolation_dir(slot)
        _sync_isolation_dir(slot.parent)
        _sync_isolation_dir(self._isolation_dir)
        _sync_isolation_dir(self._isolation_dir.parent)
        _sync_isolation_dir(ws_root)
        if not os.path.samestat(original, source.lstat()) or dest.exists() or dest.is_symlink():
            raise OSError("原件在隔离前变动，未覆盖")
        _assert_isolation_mount_boundary(source, directory=directory)
        source.rename(dest)
        self.callback(_restore_isolation_object, dest, source, record)
        self._isolation_count = ordinal
        _sync_isolation_dir(source.parent)
        _sync_isolation_dir(slot)

    def directory(self, folder, *, new=False):
        if not new and folder.is_dir() and not folder.is_symlink():
            return
        folder.mkdir()
        self.callback(folder.rmdir)

    def track_file(self, path, previous=None):
        self.callback(self._restore, path, _stat_key(path.lstat()), previous)

    @staticmethod
    def _restore(path, signature, previous):
        if not path.exists():
            if previous is None:
                return
            raise FileNotFoundError(path)
        if path.is_symlink() or _stat_key(path.lstat()) != signature:
            raise OSError(f"文件已被其他程序修改：{path}")
        if previous is None:
            path.unlink()
            return
        # 只还原本批刚替换的说明文件。其他附件从不覆写。
        with tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=".gw-restore-", delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                tmp.write(previous)
                tmp.close()
                shutil.copymode(path, temp)
                if _stat_key(path.lstat()) != signature:
                    raise OSError(f"说明文件已变动：{path}")
                os.replace(str(temp), str(path))
            finally:
                temp.unlink(missing_ok=True)

    def create(self, path, data):
        # 排他创建；遇到并行放入的同名文件则交回用户处理，不覆盖。
        created = None
        try:
            with path.open("xb") as stream:
                created = os.fstat(stream.fileno())
                stream.write(data)
        finally:
            # 写入或关闭时磁盘已满也必须回收半份文件；不触碰随后被替换的同名文件。
            if created is not None:
                if not os.path.samestat(created, path.lstat()):
                    raise OSError(f"附件被其他程序替换：{path}")
                self.track_file(path)

    def save(self, directory, name, data, *, task_file=None):
        # 同名同内容重试：复用原件，不截断重写，也不把它加入可回退清单。
        number, digest = 1, None
        while True:
            path = _safe_destination(directory, name, number if number > 1 else None)
            if not path.exists():
                self.create(path, data)
                return path
            if not path.is_symlink() and path.is_file() and path.stat().st_size == len(data):
                digest = digest or _bytes_content_sig(data)
                if _file_content_sig(path) == digest:
                    if task_file:
                        # 同名同内容可在两栏各留一份。同一栏重复投放复用文件。
                        conn, root, owner, role = task_file
                        prior = conn.execute("SELECT task_id,doc_role FROM documents WHERE rel_path=?",
                                             (path.relative_to(root).as_posix(),)).fetchone()
                        if prior and (prior["task_id"] != owner or prior["doc_role"] != role):
                            number += 1
                            continue
                    return path
            number += 1

    def move(self, source, target):
        if source.is_symlink():
            raise OSError("原件已替换为链接，未移动。")
        identity = source.lstat()
        _move_category_entry(source, target)
        self.callback(self._undo_move, target, source, identity)

    @staticmethod
    def _undo_move(current, original, identity):
        if current.is_symlink() or not os.path.samestat(current.lstat(), identity):
            raise OSError("移动目标已被替换，已保留现状。")
        _move_category_entry(current, original)

    def remove_empty_category(self, folder):
        """仅删除空分类及其空占位文件；失败时恢复前面已删除的目录。"""
        keep = folder / ".gitkeep"
        contents = list(folder.iterdir())
        if contents:
            if contents != [keep] or keep.is_symlink() or not keep.is_file():
                raise OSError("分类仍含有文件或子目录")
            original = keep.stat()
            if original.st_size:
                raise OSError("占位文件含有内容，不予删除")
            keep.unlink()
            self.callback(self._restore_placeholder, keep, original.st_mode)
        mode = folder.stat().st_mode & 0o777
        folder.rmdir()
        self.callback(folder.mkdir, mode)

    @staticmethod
    def _restore_placeholder(path, mode):
        with path.open("xb"):
            pass
        path.chmod(mode & 0o777)



_DELETION_RECOVERY_DIR = ".gw-delete-recovery"
_DELETE_RECOVERY_BLOCKED: Dict[Path, List[str]] = {}


def _is_link_or_reparse(result):
    return stat.S_ISLNK(result.st_mode) or bool(
        getattr(result, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _deletion_source(ws_root, relative_path):
    relative = Path(str(relative_path or ""))
    if (relative.is_absolute() or not relative.parts or ".." in relative.parts
            or relative.parts[0].startswith(".")):
        raise ReadmeConflict("原件路径异常，未移动。")
    path = ws_root / relative
    if not _is_safe_subpath(path, ws_root) or path.resolve() != path:
        raise ReadmeConflict("原件路径已变化或含目录链接，未移动。")
    # Windows junctions/mount points may not have POSIX symlink mode.
    for parent in path.parents:
        if parent == ws_root:
            break
        if _is_link_or_reparse(parent.lstat()):
            raise ReadmeConflict("原件路径含链接目录，未移动。")
    return path


_VERIFIED_OVERLAY_FSTYPES = frozenset({"overlay"})


def _parse_linux_mount_entries(raw):
    entries = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        left, separator, right = line.partition(" - ")
        fields = left.split()
        rfields = right.split()
        if not separator or len(fields) < 6 or not rfields:
            raise ValueError("invalid mountinfo")
        decoded = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
        mount = Path(decoded)
        if not mount.is_absolute():
            raise ValueError("relative mountpoint")
        entries.append((mount, rfields[0]))
    if not entries:
        raise ValueError("empty mountinfo")
    return entries


def _parse_linux_mount_points(raw):
    return [mount for mount, _fstype in _parse_linux_mount_entries(raw)]


def _active_delete_mount_entries():
    if not sys.platform.startswith("linux"):
        return ()
    try:
        return _parse_linux_mount_entries(
            Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape")
        )
    except (OSError, ValueError) as exc:
        raise ReadmeConflict("无法确认文件系统挂载边界，未隔离原件。请先核对本机挂载。") from exc


def _is_overlay_mount_path(path, mount_entries):
    """Only use the documented OverlayFS regular-file semantics."""
    parents = [(len(mount.parts), fstype) for mount, fstype in mount_entries
               if mount == path or mount in path.parents]
    deepest = max((depth for depth, _ in parents), default=-1)
    nearest = {fstype for depth, fstype in parents if depth == deepest}
    # A stacked mount with ambiguous type does not receive the relaxed check.
    return bool(nearest) and nearest <= _VERIFIED_OVERLAY_FSTYPES


def _assert_isolation_mount_boundary(source, *, directory, mount_entries=None):
    entries = _active_delete_mount_entries() if mount_entries is None else mount_entries
    if any(m == source or (directory and source in m.parents) for m, _ in entries):
        raise ReadmeConflict("原路径是挂载点或包含挂载内容，未隔离。请先核对目录。")


def _validate_isolation_tree(folder, *, mount_entries=None):
    entries = _active_delete_mount_entries() if mount_entries is None else mount_entries
    _assert_isolation_mount_boundary(folder, directory=True, mount_entries=entries)
    device = folder.lstat().st_dev
    check_leaf_device = not _is_overlay_mount_path(folder, entries)

    def stopped(exc):
        raise exc
    for current, directories, leaves in os.walk(folder, followlinks=False, onerror=stopped):
        cur_path = Path(current)
        for name in directories:
            entry = cur_path / name
            result = entry.lstat()
            if _is_link_or_reparse(result) or not stat.S_ISDIR(result.st_mode):
                raise ReadmeConflict("目录含链接或特殊文件，未隔离。请先核对目录。")
            if os.path.ismount(str(entry)) or result.st_dev != device:
                raise ReadmeConflict("目录包含其他挂载，未隔离。请先核对目录。")
        for name in leaves:
            entry = cur_path / name
            result = entry.lstat()
            if _is_link_or_reparse(result) or not stat.S_ISREG(result.st_mode):
                raise ReadmeConflict("目录含链接或特殊文件，未隔离。请先核对目录。")
            if check_leaf_device and result.st_dev != device:
                raise ReadmeConflict("目录包含其他文件系统的文件，未隔离。请先核对目录。")


def _sync_isolation_dir(path):
    if os.name == "nt":
        return
    # 普通 Windows Python 无法 fsync 目录；Linux 文件系统上尽量把目录变更落盘。
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise


def _clean_rolled_back_receipt(receipt):
    """只清理本批创建且已经空的槽，绝不递归删除保留的原件。"""
    items = receipt / "items"
    if items.exists():
        if items.is_symlink() or _is_link_or_reparse(items.lstat()):
            return
        slots = list(items.iterdir())
        if any(not re.fullmatch(r"[0-9]{6}", slot.name) or _is_link_or_reparse(slot.lstat())
               or not slot.is_dir() or any(slot.iterdir()) for slot in slots):
            return
        for slot in slots:
            slot.rmdir()
        items.rmdir()
    (receipt / "manifest.jsonl").unlink(missing_ok=True)
    receipt.rmdir()



def _verify_isolation_object(stored, original_record):
    info = stored.lstat()
    if (_is_link_or_reparse(info) or
            (info.st_dev, info.st_ino) != (original_record["device"], original_record["inode"])):
        raise OSError("隔离原件的身份已变化，保留待核对；不会将未知文件恢复到原路径。")


def _restore_isolation_object(stored, original, original_record):
    if original.exists() or original.is_symlink():
        raise FileExistsError("原路径已有新文件，保留隔离原件")
    _verify_isolation_object(stored, original_record)
    _move_category_entry(stored, original)
    _sync_isolation_dir(original.parent)
    _sync_isolation_dir(stored.parent)

def _recover_uncommitted_isolations(conn, ws_root, identity):
    """仅启动时回退没有 SQLite 提交回执的隔离；路径冲突时保留原件等待人工核对。"""
    depot = ws_root / _DELETION_RECOVERY_DIR
    if not depot.exists() and not depot.is_symlink():
        return []
    if _is_link_or_reparse(depot.lstat()) or not depot.is_dir():
        return ["invalid_recovery_directory"]
    blocked = []
    for receipt in depot.iterdir():
        if not re.fullmatch(r"[0-9a-f]{32}", receipt.name):
            continue
        if conn.execute("SELECT 1 FROM workspace_delete_batches WHERE id=?", (receipt.name,)).fetchone():
            continue
        try:
            if _is_link_or_reparse(receipt.lstat()) or not receipt.is_dir():
                continue
            manifest = receipt / "manifest.jsonl"
            if not manifest.is_file():
                # 进程可能只创建了空目录，没有动过原件。
                _clean_rolled_back_receipt(receipt)
                continue
            if _is_link_or_reparse(manifest.lstat()) or manifest.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("invalid isolation manifest")
            records = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
            moves = []
            for n, record in enumerate(records, 1):
                if record["workspace_identity"] != identity:
                    raise ValueError("recovery workspace changed")
                original = _deletion_source(ws_root, record["original_rel"])
                stored = receipt / "items" / ("%06d" % n) / original.name
                if stored.relative_to(receipt).as_posix() != record["stored_rel"] or stored.resolve() != stored:
                    raise ValueError("invalid isolation path")
                if not stored.exists() and not stored.is_symlink():
                    continue  # 日志已写，但文件还没移动或上次启动已还原。
                _verify_isolation_object(stored, record)
                moves.append((stored, original, record))
            for held, original, record in reversed(moves):
                _restore_isolation_object(held, original, record)
            _clean_rolled_back_receipt(receipt)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            blocked.append(receipt.name)
            logger.warning("保留未提交的原件隔离回执 %s，请人工核对后再同步。", receipt.name)
    return blocked


def _isolate_owned_directory(batch, conn, ws_root, body, foreign_key):
    folder = str(body["folder_rel_path"] or "")
    owner_docs = conn.execute(f"SELECT id,rel_path FROM documents WHERE {foreign_key}=?", (body["id"],)).fetchall()
    if not folder:
        if owner_docs:
            raise ReadmeConflict("资料没有可核对的所属目录。未移动任何文件，请先同步。")
        return owner_docs
    if any(not row["rel_path"].startswith(folder + "/") for row in owner_docs):
        raise ReadmeConflict("有附件不在所属目录内，未隔离。请先同步并核对资料。")
    batch.isolate(ws_root, folder, directory=True)
    return owner_docs

def _merge_scan_tags(existing, directory_parts):
    """Append distinct path labels without reordering or replacing manual/legacy tags."""
    try:
        tags = json.loads(existing)
    except (ValueError, TypeError):
        return existing
    if not isinstance(tags, list):
        return existing
    merged = tags.copy()
    used = {t.strip().casefold() for t in tags if isinstance(t, str)}
    for tag in directory_parts:
        label = tag.strip()
        key = label.casefold()
        if label and key not in used:
            merged.append(label)
            used.add(key)
    return existing if merged == tags else json.dumps(merged, ensure_ascii=False)


def _walk_historical_import(scan_root, recovery_root):
    """从上层扫描也剪掉隔离/隐藏目录，防止重新导入已撤下的文件。"""
    def admissible(entry, want_dir):
        if entry.name.startswith((".", "~$")):
            return False
        try:
            actual = entry.resolve(strict=True)
            if actual != entry or actual == recovery_root or recovery_root in actual.parents:
                return False
            info = entry.lstat()
            if _is_link_or_reparse(info):
                return False
            return stat.S_ISDIR(info.st_mode) if want_dir else stat.S_ISREG(info.st_mode)
        except (OSError, RuntimeError, ValueError):
            return False

    def failed(exc):
        logger.warning("历史公文扫描跳过不可读目录：%s", exc)

    for current, dirs, files in os.walk(scan_root, topdown=True, followlinks=False, onerror=failed):
        folder = Path(current)
        if folder == recovery_root or recovery_root in folder.parents or folder.resolve() != folder:
            dirs[:] = []
            continue
        dirs[:] = [name for name in sorted(dirs) if admissible(folder / name, True)]
        for name in sorted(files):
            candidate = folder / name
            if admissible(candidate, False):
                yield candidate


def _intake_snapshot_key(path):
    st = path.lstat()
    if _is_link_or_reparse(st) or not stat.S_ISREG(st.st_mode):
        raise ReadmeConflict("源文件或目标副本已变化，请刷新后重试。")
    return (st.st_dev, *_stat_key(st))


def _freeze_copy_doc_source(src, tmp):
    """一次稳定快照用于复制和建立索引，避免把旧全文保存成新文件的索引。"""
    expected = _intake_snapshot_key(src)
    frozen = tmp / ("document" + src.suffix.lower())
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(str(src), flags), "rb") as original, frozen.open("xb") as target:
        before = os.fstat(original.fileno())
        if (before.st_dev, *_stat_key(before)) != expected:
            raise ReadmeConflict("源文件在复制前已变化，请重新选择。")
        remaining = before.st_size
        while remaining:
            data = original.read(min(1024 * 1024, remaining))
            if not data:
                raise ReadmeConflict("源文件在复制时已变化，请重新选择。")
            target.write(data)
            digest.update(data)
            remaining -= len(data)
        after = os.fstat(original.fileno())
        if original.read(1) or (after.st_dev, *_stat_key(after)) != expected:
            raise ReadmeConflict("源文件在复制时已变化，请重新选择。")
    if _intake_snapshot_key(src) != expected:
        raise ReadmeConflict("源文件在复制时被替换，请重新选择。")
    return frozen, "sha256:" + digest.hexdigest(), expected


def _install_frozen_copy(batch, frozen, target, expected_hash):
    """排他写入，半成品和索引失败都随同一文件事务撤回。"""
    created = None
    digest = hashlib.sha256()
    with frozen.open("rb") as source:
        try:
            with target.open("xb") as out:
                created = os.fstat(out.fileno())
                for data in iter(lambda: source.read(1024 * 1024), b""):
                    out.write(data)
                    digest.update(data)
        finally:
            if created is not None:
                if not os.path.samestat(created, target.lstat()):
                    raise OSError("目标文件被其他程序替换，已保留现场。")
                batch.track_file(target)
    if "sha256:" + digest.hexdigest() != expected_hash:
        raise ReadmeConflict("已核对的副本发生变化，未保存至目标。")


def _check_batch_targets(conn, task_ids, expected):
    """Verify the exact titles and statuses shown by a new client, inside the write transaction."""
    if expected is None:  # older clients
        return
    if not isinstance(expected, list) or len(expected) != len(task_ids):
        raise IntakeError("请重新核对本次批量操作的范围。")
    for tid, item in zip(task_ids, expected):
        row = conn.execute("SELECT title, status FROM tasks WHERE id=?", (tid,)).fetchone()
        if not row or item != {"id": tid, "title": row["title"], "status": row["status"]}:
            raise ReadmeConflict("确认的事项已被修改或移除。未处理本批，请刷新并重新核对。")


def _archive_task_batch(cfg, body, task_ids):
    """Only revert the affected statuses. The journal and file changes follow the DB transaction."""
    undo = body.get("action") == "undo_archive"
    ws_root = get_workspace_root(cfg)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with DB_LOCK, db_conn() as conn, _IntakeBatch() as batch:
        conn.execute("BEGIN IMMEDIATE")
        if undo:
            previous, schedules = task_batch_undo.take(conn, str(body.get("undo_token") or ""))
            if not previous:
                raise ReadmeConflict("这批归档已撤销、超过 24 小时或其事项/关联日程已变化，不能再撤销。")
            task_ids = list(previous)
        snapshots = []
        tasks = []
        for tid in task_ids:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            if not row or (undo and row["status"] != "archived"):
                raise ReadmeConflict("事项已变化，未处理本批。请刷新并重新核对。")
            if row["folder_rel_path"]:
                folder = ws_root / row["folder_rel_path"]
                if not _is_safe_subpath(folder, ws_root) or folder.is_symlink() or not folder.is_dir():
                    raise ReadmeConflict("事项目录变动，未处理本批。请先同步本地资料。")
                if undo:
                    note = folder / _README_SPECS["tasks"][0]
                    if (not note.is_file() or note.is_symlink() or
                            _readme_pending(conn, "tasks", row, note, _readme_digest(note))):
                        raise ReadmeConflict("本地说明有变动，未撤销。请先核对并同步。")
                else:
                    row = _before_readme_edit(conn, "tasks", row, {"status": "archived"})
            if undo or row["status"] != "archived":
                tasks.append(row)
        if not undo:
            _check_batch_targets(conn, task_ids, body.get("expected_tasks"))
        for row in tasks:
            tid = row["id"]
            if not undo:
                snapshots.extend(task_batch_undo.capture(conn, row))
            status = previous[tid]["status"] if undo else "archived"
            completed_at = previous[tid]["completed_at"] if undo else now
            _, rel = _move_task_folder_to_category(
                conn, ws_root, tid, row["category"], new_status=status,
                prefix_archived=bool(cfg.get("prefix_archived_folder")), batch=batch,
                restore_rel=previous[tid]["folder_rel_path"] if undo else None,
            )
            conn.execute("UPDATE tasks SET status=?, completed_at=?, folder_rel_path=?, updated_at=? WHERE id=?",
                         (status, completed_at, rel, now, tid))
            if not undo:
                sync_schedules_on_task_status_change(conn, tid, row["status"], status)
            if write_task_readme_file(conn, tid, batch) is False:
                raise ReadmeConflict("本地说明有变动，未处理本批。请先核对并同步。")
        if undo:
            for ident, (status, flag) in schedules.items():
                result = conn.execute("UPDATE schedules SET status=?, auto_completed_by_task=?, updated_at=? "
                                      "WHERE id=? AND status='done' AND auto_completed_by_task=1 AND is_deleted=0",
                                      (status, flag, now, ident))
                if result.rowcount != 1:
                    raise ReadmeConflict("关联日程已变化，未撤销本批。请刷新并重新核对。")
        receipt = task_batch_undo.record(conn, snapshots)
        batch.commit(conn)
    return {"ok": True, "updated_count": len(tasks), "skipped_count": len(task_ids) - len(tasks), **receipt}


class IntakeError(ValueError):
    """附件或请求不完整，不能把损坏的输入当成空表单、空文件继续入库。"""
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _decode_file_item_bytes(fitem: Dict[str, Any], allow_local_path: bool = False) -> Tuple[str, bytes, str]:
    if not isinstance(fitem, dict) or not isinstance(fitem.get("filename", ""), str):
        raise IntakeError("附件格式不正确，未导入本批文件。")
    fname = sanitize_filename(fitem.get("filename") or "附件.txt")
    if isinstance(fitem.get("raw_bytes"), (bytes, bytearray)):
        raw_bytes = bytes(fitem["raw_bytes"])
    elif isinstance(fitem.get("content_base64"), str) and (fitem["content_base64"] or not fitem.get("local_source_path")):
        # 空字符串可以明确表示零字节文件；缺少字段、无效编码、丢失的本地路径则不行。
        b64_data = fitem["content_base64"]
        if b64_data.startswith("data:") and "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(b64_data, validate=True)
        except ValueError as exc:
            raise IntakeError(f"附件「{fname}」内容不完整，请重新选择文件。") from exc
    elif allow_local_path and isinstance(fitem.get("local_source_path"), str) and fitem["local_source_path"]:
        try:
            src_p = Path(fitem["local_source_path"]).expanduser().resolve()
            fname = sanitize_filename(src_p.name)
            if not src_p.is_file():
                raise FileNotFoundError()
            raw_bytes = src_p.read_bytes()
        except (OSError, RuntimeError, ValueError) as exc:
            raise IntakeError(f"无法读取本地附件「{fname}」，请检查文件是否存在。") from exc
    else:
        raise IntakeError(f"缺少附件「{fname}」的文件内容，请重新选择文件。")
    role = fitem.get("doc_role") or "incoming"
    return fname, raw_bytes, role


def _extract_bytes_in_temp(fname: str, raw_bytes: bytes) -> Tuple[str, str]:
    """在 DB_LOCK 外利用临时文件完成文本解析，避免长时间占用数据库锁"""
    suffix = Path(fname).suffix
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
        tf.write(raw_bytes)
        tmp_p = Path(tf.name)
    try:
        return extract_document_text(tmp_p)
    finally:
        tmp_p.unlink(missing_ok=True)


class DeadlineReviewRequired(ValueError):
    """候选冲突或原文日期非法时，创建物理目录和数据库记录前交回确认。"""
    def __init__(self, parsed: Dict[str, Any], source: str):
        self.parsed = dict(parsed, extracted_text=source)
        options = "、".join(x["date"] for x in parsed.get("deadline_candidates", []))
        super().__init__(" ".join(parsed.get("deadline_warnings", [])) +
                         (f" 候选：{options}。" if options else "") +
                         " 请指定 deadline（空字符串表示不设截止日期）。")


# 一次 HTTP 提交可以因超时而并发重试。不持有数据库写锁等待解析，锁数有上限。
_TASK_CREATE_LOCKS = [threading.Lock() for _ in range(64)]


def _task_receipt_result(conn: sqlite3.Connection, receipt: Tuple[str, str],
                         ws_root: Path) -> Optional[Dict[str, Any]]:
    operation_id, fingerprint = receipt
    saved = conn.execute(
        "SELECT payload_hash, task_id FROM task_create_receipts WHERE operation_id = ?",
        (operation_id,),
    ).fetchone()
    if not saved:
        return None
    if saved["payload_hash"] != fingerprint:
        raise IntakeError("此操作号已用于另一份内容，请核对原事项后再新建。", 409)
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (saved["task_id"],)).fetchone()
    if not task:
        raise IntakeError("该次提交已完成，但原事项已被删除；未重复建档。", 409)
    return serialize_task(conn, task, include_refs=False, ws_root=ws_root)


def _intake_receipt(payload: Dict[str, Any]) -> Tuple[str, str]:
    """按内容验证同一次操作的重试，数据库只存摘要。"""
    operation_id = payload["operation_id"]
    if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", operation_id):
        raise IntakeError("建档操作号无效，请刷新后重试。")
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        # multipart 附件在请求解析后是字节；其余值均来自 JSON 或表单字符串。
        default=lambda raw: {"bytes_sha256": hashlib.sha256(raw).hexdigest()},
    )
    for part in encoder.iterencode(payload):
        digest.update(part.encode("utf-8"))
    return operation_id, digest.hexdigest()


def _create_task_from_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    if "operation_id" not in payload:
        return create_task_record(payload)
    receipt = _intake_receipt(payload)
    operation_id = receipt[0]
    with _TASK_CREATE_LOCKS[hash(operation_id) % len(_TASK_CREATE_LOCKS)]:
        with DB_LOCK, db_conn() as conn:
            result = _task_receipt_result(conn, receipt, get_workspace_root())
        if result is not None:
            return result
        return create_task_record(payload, _receipt=receipt)


def _document_text_state(text):
    # The parser returns media descriptions even when no body was extracted.
    value = (text or "").strip()
    if value.startswith("[提示：") and "无法提取" in value:
        return "解析失败"
    if value.startswith(("【影像图片文件：", "【录音音频文件：", "【视频影像文件：", "[附件文件：")):
        return "仅文件名与标签"
    return "正文可搜" if value else "未提取到正文"


def _read_incoming(payload, raw_text, uploaded_files, auto_ai, cfg, categories):
    """Use the same attachment order, role filter and evidence for review and direct intake."""
    parts = [("通知正文", raw_text)] if raw_text else []
    unread = []
    applied_mems = []
    combined_text_parts = []
    if raw_text:
        combined_text_parts.append(raw_text)

    allow_local = bool(payload.get("_allow_local_path", False))
    first_filename = ""
    extracted_file_blobs: List[Tuple[str, bytes, str, str]] = []
    pre_extracted_cache: Dict[int, Tuple[str, str]] = {}
    for idx_f, fitem in enumerate(uploaded_files):
        fname, raw_bytes, role = _decode_file_item_bytes(fitem, allow_local_path=allow_local)
        fname = task_attachment_name(fname)
        sf_raw = str(fitem.get("sub_folder") or "").strip()
        sf_clean = sanitize_filename(sf_raw) if sf_raw else ""
        if not first_filename and role == "incoming":
            first_filename = fname
        extracted_file_blobs.append((fname, raw_bytes, role, sf_clean))

    # 锁外预解析所有上传文件（既供 AI 抽取，也避免在 DB_LOCK 内执行重解析）
    for idx_f, (fname, raw_bytes, role, _sf) in enumerate(extracted_file_blobs):
        if raw_bytes:
            ext_txt, ftype = _extract_bytes_in_temp(fname, raw_bytes)
            pre_extracted_cache[idx_f] = (ext_txt, ftype)
            if role == "incoming" and _document_text_state(ext_txt) == "正文可搜":
                parts.append((fname, ext_txt))
                if auto_ai:
                    combined_text_parts.append(ext_txt)
            elif role == "incoming":
                unread.append(fname)
        elif role == "incoming":
            unread.append(fname)

    full_source_text = "\n\n".join(combined_text_parts).strip()

    ai_parsed = {}
    if auto_ai and (full_source_text or first_filename):
        mem_prompt = ""
        if cfg.get("ai_api_base"):
            try:
                with db_conn() as _mc:
                    mem_prompt, _ = get_active_memory_prompt(
                        _mc, scope="task", query=(first_filename or "") + " " + full_source_text[:4000],
                        ensure_tables=False)
            except (sqlite3.Error, ValueError, TypeError) as exc:
                logger.warning("收文未载入规则：%s", exc)
        ai_parsed = parse_incoming_content(
            full_source_text,
            filename=first_filename,
            source_hint=payload.get("source_channel") or "",
            categories=categories,
            config=cfg,
            memory_prompt=mem_prompt,
        )

        for candidate in ai_parsed.get("deadline_candidates", []):
            evidence = candidate["evidence"]
            candidate["source"] = "通知与附件"
            for name, value in parts:
                position = value.find(evidence)
                if position != -1:
                    candidate["source"] = name
                    candidate["line"] = value.count("\n", 0, position) + 1
                    break
        selected = [x for x in ai_parsed.get("deadline_candidates", [])
                    if x["date"] == ai_parsed.get("deadline")]
        ai_parsed["deadline_time"] = selected[0].get("time", "") if len(selected) == 1 else ""
        ai_parsed["applied_memories"] = applied_mems
    ai_parsed["unread_files"] = unread
    return full_source_text, ai_parsed, extracted_file_blobs, pre_extracted_cache, first_filename


def create_task_record(
    payload: Dict[str, Any], *,
    _spawn: Optional[Tuple[sqlite3.Connection, contextlib.ExitStack]] = None,
    _receipt: Optional[Tuple[str, str]] = None,
) -> Dict[str, Any]:
    cfg = load_config()
    ws_root = get_workspace_root(cfg)
    categories = list_physical_categories(scope="task")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    date_prefix = datetime.now().strftime("%Y-%m-%d")

    raw_text = (payload.get("raw_notice_text") or payload.get("text") or "").strip()
    uploaded_files: List[Dict[str, Any]] = payload.get("files") or []
    auto_ai = bool(payload.get("auto_ai", True))
    reuse_doc_id = payload.get("reuse_doc_id")

    full_source_text, ai_parsed, extracted_file_blobs, pre_extracted_cache, first_filename = _read_incoming(
        payload, raw_text, uploaded_files, auto_ai, cfg, categories)
    title = sanitize_filename(payload.get("title") or ai_parsed.get("title") or first_filename or "新建工作事项")
    source_channel = payload.get("source_channel") or ai_parsed.get("source_channel") or "上级来文"
    doc_number = payload.get("doc_number") if payload.get("doc_number") is not None else ai_parsed.get("doc_number", "")
    issuing_org = payload.get("issuing_org") if payload.get("issuing_org") is not None else ai_parsed.get("issuing_org", "")
    priority = payload.get("priority") or ai_parsed.get("priority") or "普通"
    if payload.get("deadline") is None and ai_parsed.get("deadline_needs_confirmation"):
        raise DeadlineReviewRequired(ai_parsed, full_source_text)
    deadline = normalize_task_deadline(
        payload["deadline"] if payload.get("deadline") is not None else ai_parsed.get("deadline", "")
    )
    deadline_time = reports.clock(payload.get("deadline_time", ai_parsed.get("deadline_time")
                                          if "deadline" not in payload else ""), deadline)
    category = payload.get("category") or ai_parsed.get("category") or categories[0]
    summary = payload.get("summary") or ai_parsed.get("summary") or full_source_text[:160]
    status = payload.get("status") or "in_progress"
    completed_at = now_str if status == "archived" else ""

    checklist = payload.get("checklist")
    if checklist is None:
        checklist = ai_parsed.get("checklist") if isinstance(ai_parsed.get("checklist"), list) else []
    elif isinstance(checklist, list):
        norm_chk = []
        for idx, item in enumerate(checklist):
            if isinstance(item, str):
                norm_chk.append({"id": f"chk_{idx+1}", "text": item, "done": False})
            elif isinstance(item, dict):
                norm_chk.append({
                    "id": item.get("id") or f"chk_{idx+1}",
                    "text": item.get("text") or "",
                    "done": bool(item.get("done", False)),
                })
        checklist = norm_chk

    progress_logs = list(payload.get("progress_logs") or [])
    if payload.get("initial_progress"):
        progress_logs.insert(0, {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "text": str(payload["initial_progress"]).strip(),
        })

    # 目录查重创建放入 DB_LOCK 内避免 TOCTOU 竞态
    with DB_LOCK, _IntakeBatch() as batch:
        # 周期派生复用占位事务，不在中途提交；普通建档仍自行管理连接。
        with (contextlib.nullcontext(_spawn[0]) if _spawn is not None else db_conn()) as conn:
            if _receipt:
                # 跨进程也要先取得写事务，再复核回执，最后才创建工作目录。
                conn.execute("BEGIN IMMEDIATE")
                prior = _task_receipt_result(conn, _receipt, ws_root)
                if prior is not None:
                    return prior
            cat_dir = ensure_category_dir(ws_root, category, scope="task")
            folder_base_name = sanitize_filename(f"{date_prefix}_{title}")
            task_folder = cat_dir / _bounded_component(folder_base_name, dest_dir=cat_dir)
            counter = 2
            while task_folder.exists():
                task_folder = cat_dir / _bounded_component(folder_base_name, counter=counter, dest_dir=cat_dir)
                counter += 1
            batch.directory(task_folder, new=True)
            if _spawn is not None:
                _spawn[1].callback(_remove_failed_spawn_dir, task_folder)
            folder_rel_path = str(task_folder.relative_to(ws_root)).replace("\\", "/")

            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO tasks (
                    title, source_channel, doc_number, issuing_org, priority,
                    deadline, category, summary, raw_notice_text, checklist_json,
                    progress_json, status, is_pinned, is_collapsed, completed_at,
                    recurring_id, folder_rel_path, readme_mtime, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 0, ?, ?)
                """,
                (
                    title,
                    source_channel,
                    doc_number,
                    issuing_org,
                    priority,
                    deadline,
                    category,
                    summary,
                    full_source_text,
                    json.dumps(checklist, ensure_ascii=False),
                    json.dumps(progress_logs, ensure_ascii=False),
                    status,
                    1 if payload.get("is_pinned") in (True, 1, "true", "1") else 0,
                    completed_at,
                    payload.get("recurring_id"),
                    folder_rel_path,
                    now_str,
                    now_str,
                ),
            )
            task_id = int(cur.lastrowid)
            conn.execute("UPDATE tasks SET received_date=?,deadline_time=?,short_title=? WHERE id=?",
                         (date_prefix, deadline_time, str(payload.get("short_title") or "").strip()[:120], task_id))
            if _receipt:
                conn.execute(
                    "INSERT INTO task_create_receipts(operation_id, payload_hash, task_id) VALUES(?,?,?)",
                    (_receipt[0], _receipt[1], task_id),
                )

            if reuse_doc_id:
                old_doc = conn.execute("SELECT * FROM documents WHERE id = ?", (int(reuse_doc_id),)).fetchone()
                if old_doc:
                    old_abs = ws_root / old_doc["rel_path"]
                    fname = old_doc["filename"]
                    dest_path = resolve_unique_dest_path(task_folder, fname)
                    if old_abs.is_file():
                        batch.move(old_abs, dest_path)
                        st = dest_path.stat()
                        rel_file = str(dest_path.relative_to(ws_root)).replace("\\", "/")
                        csig = _file_content_sig(dest_path)
                        conn.execute(
                            """
                            UPDATE documents
                            SET task_id = ?, filename = ?, rel_path = ?, category = ?, doc_role = 'incoming',
                                sub_folder = '', content_hash = ?, mtime = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (task_id, dest_path.name, rel_file, category, csig, st.st_mtime, now_str, int(reuse_doc_id)),
                        )
                        _sync_fts_doc(conn, int(reuse_doc_id))
                        extracted_file_blobs = []

            for idx_f, (fname, raw_bytes, role, sf_clean) in enumerate(extracted_file_blobs):
                target_dir = task_folder
                if sf_clean:
                    target_dir = task_folder / sf_clean
                    batch.directory(target_dir)
                    gk = target_dir / ".gitkeep"
                    if not gk.exists():
                        batch.create(gk, b"")
                dest_path = batch.save(target_dir, fname, raw_bytes, task_file=(conn, ws_root, task_id, role))
                st = dest_path.stat()
                if idx_f in pre_extracted_cache:
                    ext_text, ftype = pre_extracted_cache[idx_f]
                else:
                    ext_text, ftype = extract_document_text(dest_path)
                csig = _bytes_content_sig(raw_bytes)
                rel_file = str(dest_path.relative_to(ws_root)).replace("\\", "/")
                d_cur = cur.execute(
                    """
                    INSERT INTO documents (
                        task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                        file_type, file_size, mtime, extracted_text,
                        tags_json, is_starred, is_pinned, created_at, updated_at, content_hash, role_locked
                    ) VALUES (?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 0, 0, ?, ?, ?, 1)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        task_id=excluded.task_id,
                        doc_role=excluded.doc_role,
                        role_locked=1,
                        sub_folder=excluded.sub_folder,
                        file_size=excluded.file_size,
                        mtime=excluded.mtime,
                        extracted_text=excluded.extracted_text,
                        content_hash=excluded.content_hash,
                        updated_at=excluded.updated_at
                    """,
                    (
                        task_id,
                        dest_path.name,
                        rel_file,
                        category,
                        role,
                        sf_clean,
                        ftype,
                        st.st_size,
                        st.st_mtime,
                        ext_text,
                        now_str,
                        now_str,
                        csig,
                    ),
                )
                _sync_fts_doc(conn, int(d_cur.lastrowid))

            write_task_readme_file(conn, task_id, batch)
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            result = serialize_task(conn, row, include_refs=False, ws_root=ws_root)
            auto_sch = None
            if not payload.get("skip_auto_schedule"):
                try:
                    auto_sch = maybe_auto_create_schedule_for_task(
                        conn, dict(result, doc_kind=ai_parsed.get("doc_kind") or payload.get("doc_kind"))
                    )
                except Exception:
                    auto_sch = None
            if _spawn is None:
                batch.commit(conn)
            else:
                batch.pop_all()  # 周期派生由外层事务负责清理。
            if ai_parsed:
                result["intake_info"] = {k:ai_parsed.get(k, []) for k in ("deadline_candidates","unread_files")}
            if auto_sch:
                result["auto_schedule"] = auto_sch
    return result


# ==================== 新增栏目一：📦 资料存档 (archives) 核心 CRUD ====================
def _set_shelf_task(conn, table, item_id, payload):
    if "linked_task_id" not in payload:
        return
    value = payload["linked_task_id"]
    try:
        task_id = int(value) if value else None
    except (ValueError, TypeError):
        raise IntakeError("请选择有效的关联事项。")
    if task_id is not None and not conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
        raise IntakeError("关联事项已移除，请刷新后重新选择", 409)
    conn.execute(f"UPDATE {table} SET linked_task_id=? WHERE id=?", (task_id, item_id))


def _create_archive_from_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    if "operation_id" not in payload:
        return create_archive_record(payload)
    receipt = _intake_receipt(payload)
    operation_id, digest = receipt
    with _TASK_CREATE_LOCKS[hash(operation_id) % len(_TASK_CREATE_LOCKS)]:
        with DB_LOCK, db_conn() as conn:
            previous = conn.execute(
                "SELECT * FROM archive_create_receipts WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if previous:
                if previous["payload_hash"] != digest:
                    raise IntakeError("此次保存的内容有变化，请先核对资料存档。", 409)
                row = conn.execute("SELECT * FROM archives WHERE id=?", (previous["archive_id"],)).fetchone()
                if not row:
                    raise IntakeError("这份资料已保存后移除，未重复存入。", 409)
                return serialize_archive(conn, row)
        return create_archive_record(payload, _receipt=receipt)


def create_archive_record(payload: Dict[str, Any], *,
                          _receipt: Optional[Tuple[str, str]] = None) -> Dict[str, Any]:
    """
    创建按次/按主题聚合的【资料存档包】（如 11.17会议记录、11.18xx事项下沉照片）
    """
    cfg = load_config()
    ws_root = get_workspace_root(cfg)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    raw_title = (payload.get("title") or "").strip()
    uploaded_files: List[Dict[str, Any]] = payload.get("files") or []
    quick = payload.get("is_quick") in (True, 1, "1", "true")
    if quick:
        notes = (payload.get("notes_md") or "").strip()
        if not (notes or uploaded_files or raw_title):
            raise ValueError("请先添加文件或输入内容")
        if not raw_title:
            raw_title = (uploaded_files[0].get("filename") if uploaded_files else notes.splitlines()[0][:64]) or "随手存"
    if not raw_title:
        if uploaded_files:
            raw_title = Path(uploaded_files[0].get("filename") or "资料").stem
        else:
            notes = (payload.get("notes_md") or payload.get("summary") or "").strip()
            raw_title = notes.splitlines()[0][:64] if notes else f"{datetime.now().strftime('%m.%d')}资料"
    title = sanitize_filename(raw_title)

    archive_date = (payload.get("archive_date") or "").strip()
    if quick and not archive_date:
        archive_date = datetime.now().strftime("%Y-%m-%d")
    if not archive_date:
        m_full = re.search(r"(\d{4})[\-\./年](\d{1,2})[\-\./月](\d{1,2})", title)
        m_short = re.match(r"^(\d{1,2})[\.\-](\d{1,2})", title)
        if m_full:
            archive_date = f"{int(m_full.group(1)):04d}-{int(m_full.group(2)):02d}-{int(m_full.group(3)):02d}"
        elif m_short:
            archive_date = f"{datetime.now().year}-{int(m_short.group(1)):02d}-{int(m_short.group(2)):02d}"
        else:
            archive_date = datetime.now().strftime("%Y-%m-%d")

    category = sanitize_filename((payload.get("category") or "").strip() or
                                 (QUICK_ARCHIVE_CATEGORY if quick else "未分类"))
    notes_md = (payload.get("notes_md") or payload.get("summary") or "").strip()
    raw_tags = payload.get("tags") or []
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in re.split(r"[\s,，、;；]+", raw_tags) if t.strip()]
    else:
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]

    # 锁外解码并提取文本与指纹（修复 CLI/MCP local_source_path 写出 0 字节空文件 Bug）
    allow_local = bool(payload.get("_allow_local_path", False))
    prepared_files = []
    for fitem in uploaded_files:
        fname, raw_bytes, _ = _decode_file_item_bytes(fitem, allow_local_path=allow_local)
        ext_text, ftype = _extract_bytes_in_temp(fname, raw_bytes) if raw_bytes else ("", "")
        prepared_files.append((fname, raw_bytes, ext_text, ftype, _bytes_content_sig(raw_bytes)))

    with DB_LOCK, _IntakeBatch() as batch:
        cat_dir = ensure_category_dir(ws_root, category, scope="archive")
        folder_base = sanitize_filename(f"{archive_date}_{title}" if quick or not re.match(r"^\d{4}-\d{2}-\d{2}", title) else title)
        bundle_dir = cat_dir / _bounded_component(folder_base, dest_dir=cat_dir)
        counter = 2
        while bundle_dir.exists():
            bundle_dir = cat_dir / _bounded_component(folder_base, counter=counter, dest_dir=cat_dir)
            counter += 1
        batch.directory(bundle_dir, new=True)
        folder_rel_path = str(bundle_dir.relative_to(ws_root)).replace("\\", "/")

        with db_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO archives (
                    title, archive_date, category, notes_md, tags_json,
                    is_pinned, folder_rel_path, readme_mtime, created_at, updated_at, is_quick
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    title,
                    archive_date,
                    category,
                    notes_md,
                    json.dumps(tags, ensure_ascii=False),
                    1 if payload.get("is_pinned") in (True, 1, "true", "1") else 0,
                    folder_rel_path,
                    now_str,
                    now_str,
                    int(quick),
                ),
            )
            archive_id = int(cur.lastrowid)
            _set_shelf_task(conn, "archives", archive_id, payload)

            for fname, raw_bytes, ext_text, ftype, csig in prepared_files:
                dest_path = batch.save(bundle_dir, fname, raw_bytes)
                st = dest_path.stat()
                if not ftype:
                    ext_text, ftype = extract_document_text(dest_path)
                rel_file = str(dest_path.relative_to(ws_root)).replace("\\", "/")
                d_cur = cur.execute(
                    """
                    INSERT INTO documents (
                        task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                        file_type, file_size, mtime, extracted_text,
                        tags_json, is_starred, is_pinned, created_at, updated_at, content_hash
                    ) VALUES (NULL, ?, NULL, ?, ?, ?, 'archive', '', ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        archive_id=excluded.archive_id,
                        file_size=excluded.file_size,
                        mtime=excluded.mtime,
                        extracted_text=excluded.extracted_text,
                        content_hash=excluded.content_hash,
                        updated_at=excluded.updated_at
                    """,
                    (
                        archive_id,
                        dest_path.name,
                        rel_file,
                        category,
                        ftype,
                        st.st_size,
                        st.st_mtime,
                        ext_text,
                        json.dumps(tags, ensure_ascii=False),
                        now_str,
                        now_str,
                        csig,
                    ),
                )
                _sync_fts_doc(conn, int(d_cur.lastrowid))

            write_archive_readme_file(conn, archive_id, batch)
            if _receipt:
                conn.execute(
                    "INSERT INTO archive_create_receipts(operation_id,archive_id,payload_hash) VALUES(?,?,?)",
                    (_receipt[0], archive_id, _receipt[1]),
                )
            batch.commit(conn)
            row = conn.execute("SELECT * FROM archives WHERE id = ?", (archive_id,)).fetchone()
            res = serialize_archive(conn, row, ws_root=ws_root)
    return res


def append_files_to_archive(archive_id: int, files_list: List[Dict[str, Any]], notes_append: str = "", allow_local_path: bool = False) -> Optional[Dict[str, Any]]:
    cfg = load_config()
    ws_root = get_workspace_root(cfg)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    prepared_files = []
    for fitem in files_list:
        fname, raw_bytes, _ = _decode_file_item_bytes(fitem, allow_local_path=allow_local_path)
        ext_text, ftype = _extract_bytes_in_temp(fname, raw_bytes) if raw_bytes else ("", "")
        prepared_files.append((fname, raw_bytes, ext_text, ftype, _bytes_content_sig(raw_bytes)))

    with DB_LOCK, _IntakeBatch() as batch:
        with db_conn() as conn:
            a_row = conn.execute("SELECT * FROM archives WHERE id = ?", (archive_id,)).fetchone()
            if not a_row:
                return None
            a_row = _before_readme_edit(conn, "archives", a_row, {})
            bundle_dir = ws_root / a_row["folder_rel_path"]
            batch.directory(bundle_dir)
            tags = json.loads(a_row["tags_json"] or "[]")

            if notes_append.strip():
                old_notes = (a_row["notes_md"] or "").strip()
                new_notes = (old_notes + "\n\n" + notes_append.strip()).strip() if old_notes else notes_append.strip()
                conn.execute("UPDATE archives SET notes_md = ?, updated_at = ? WHERE id = ?", (new_notes, now_str, archive_id))

            for fname, raw_bytes, ext_text, ftype, csig in prepared_files:
                dest_path = batch.save(bundle_dir, fname, raw_bytes)
                st = dest_path.stat()
                if not ftype:
                    ext_text, ftype = extract_document_text(dest_path)
                rel_file = str(dest_path.relative_to(ws_root)).replace("\\", "/")
                conn.execute(
                    """
                    INSERT INTO documents (
                        task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                        file_type, file_size, mtime, extracted_text,
                        tags_json, is_starred, is_pinned, created_at, updated_at, content_hash
                    ) VALUES (NULL, ?, NULL, ?, ?, ?, 'archive', '', ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        file_size=excluded.file_size,
                        mtime=excluded.mtime,
                        extracted_text=excluded.extracted_text,
                        content_hash=excluded.content_hash,
                        updated_at=excluded.updated_at
                    """,
                    (
                        archive_id,
                        dest_path.name,
                        rel_file,
                        a_row["category"],
                        ftype,
                        st.st_size,
                        st.st_mtime,
                        ext_text,
                        json.dumps(tags, ensure_ascii=False),
                        now_str,
                        now_str,
                        csig,
                    ),
                )
                r_doc = conn.execute("SELECT id FROM documents WHERE rel_path = ?", (rel_file,)).fetchone()
                if r_doc:
                    _sync_fts_doc(conn, int(r_doc["id"]))

            conn.execute("UPDATE archives SET updated_at = ? WHERE id = ?", (now_str, archive_id))
            write_archive_readme_file(conn, archive_id, batch)
            batch.commit(conn)
            u_row = conn.execute("SELECT * FROM archives WHERE id = ?", (archive_id,)).fetchone()
            res = serialize_archive(conn, u_row, ws_root=ws_root)
    return res


# ==================== 新增栏目二：📌 重要事项记录 (important_records) 核心 CRUD ====================
def upsert_important_record(payload: Dict[str, Any], record_id: Optional[int] = None) -> Dict[str, Any]:
    """
    创建或更新【重要事项记录】（如 高密汛情基本情况、地震应急预案），支持直读正文 + Word/PDF/Excel 原件挂载
    """
    cfg = load_config()
    ws_root = get_workspace_root(cfg)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    uploaded_files: List[Dict[str, Any]] = payload.get("files") or []
    raw_title = (payload.get("title") or "").strip()
    if not raw_title and uploaded_files:
        raw_title = Path(uploaded_files[0].get("filename") or "未命名重要事项").stem
    title = sanitize_filename(raw_title or "未命名重要事项")

    category = sanitize_filename((payload.get("category") or "").strip() or "未分类")
    content_md = payload.get("content_md") if payload.get("content_md") is not None else payload.get("content")
    raw_tags = payload.get("tags") or []
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in re.split(r"[\s,，、;；]+", raw_tags) if t.strip()]
    else:
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]

    allow_local = bool(payload.get("_allow_local_path", False))
    prepared_files = []
    for fitem in uploaded_files:
        fname, raw_bytes, _ = _decode_file_item_bytes(fitem, allow_local_path=allow_local)
        ext_text, ftype = _extract_bytes_in_temp(fname, raw_bytes) if raw_bytes else ("", "")
        prepared_files.append((fname, raw_bytes, ext_text, ftype, _bytes_content_sig(raw_bytes)))

    with DB_LOCK, _IntakeBatch() as batch:
        with db_conn() as conn:
            existing_row = None
            if record_id is not None:
                existing_row = conn.execute("SELECT * FROM important_records WHERE id = ?", (int(record_id),)).fetchone()
                if existing_row is None:
                    raise RecordMissingError("重要事项记录已不存在，未创建新记录")
                expected = payload.get("expected_revision")
                if expected is not None and expected != _record_revision(existing_row):
                    raise RecordConflictError("记录已在其他窗口更新。请先复制保留当前修改，再重新打开对照。")
            elif payload.get("upsert_by_title"):
                existing_row = conn.execute("SELECT * FROM important_records WHERE title = ?", (title,)).fetchone()

            if existing_row:
                existing_row = _before_readme_edit(conn, "important_records", existing_row, payload)
                rid = int(existing_row["id"])
                old_cat = existing_row["category"]
                old_title = existing_row["title"]
                old_rel = existing_row["folder_rel_path"]
                new_cat = sanitize_filename(payload.get("category") or old_cat)
                new_title = sanitize_filename(payload.get("title") or old_title)
                new_content = content_md if content_md is not None else existing_row["content_md"]
                new_tags = tags if "tags" in payload else json.loads(existing_row["tags_json"] or "[]")
                new_pinned = 1 if payload.get("is_pinned", bool(existing_row["is_pinned"])) else 0

                new_rel = old_rel
                old_abs = ws_root / old_rel
                target_cat_dir = ensure_category_dir(ws_root, new_cat, scope="record")
                new_abs = target_cat_dir / _bounded_component(new_title, dest_dir=target_cat_dir)
                changed = (old_title, old_cat) != (new_title, new_cat)
                if changed and not old_abs.is_dir():
                    raise IntakeError("资料目录不存在，请先同步本地资料", 409)
                if changed and old_abs.resolve() != new_abs.resolve():
                    counter = 2
                    while new_abs.exists() and new_abs.resolve() != old_abs.resolve():
                        new_abs = target_cat_dir / _bounded_component(new_title, counter=counter, dest_dir=target_cat_dir)
                        counter += 1
                    batch.move(old_abs, new_abs)
                    new_rel = str(new_abs.relative_to(ws_root)).replace("\\", "/")
                    for dr in conn.execute("SELECT id, rel_path FROM documents WHERE record_id = ?", (rid,)).fetchall():
                        if dr["rel_path"].startswith(old_rel + "/"):
                            u_rel = new_rel + dr["rel_path"][len(old_rel):]
                            conn.execute(
                                "UPDATE documents SET rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                                (u_rel, new_cat, now_str, dr["id"]),
                            )
                            _sync_fts_doc(conn, int(dr["id"]))

                conn.execute(
                    """
                    UPDATE important_records SET
                        title = ?, category = ?, content_md = ?, tags_json = ?,
                        is_pinned = ?, folder_rel_path = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_title,
                        new_cat,
                        new_content,
                        json.dumps(new_tags, ensure_ascii=False),
                        new_pinned,
                        new_rel,
                        now_str,
                        rid,
                    ),
                )
                rec_folder = ws_root / new_rel
                rec_category = new_cat
            else:
                cat_dir = ensure_category_dir(ws_root, category, scope="record")
                rec_folder = cat_dir / _bounded_component(title, dest_dir=cat_dir)
                counter = 2
                while rec_folder.exists():
                    rec_folder = cat_dir / _bounded_component(title, counter=counter, dest_dir=cat_dir)
                    counter += 1
                batch.directory(rec_folder, new=True)
                folder_rel_path = str(rec_folder.relative_to(ws_root)).replace("\\", "/")
                cur = conn.execute(
                    """
                    INSERT INTO important_records (
                        title, category, content_md, tags_json, primary_doc_id,
                        is_pinned, sort_order, folder_rel_path, readme_mtime, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, NULL, ?, 0, ?, 0, ?, ?)
                    """,
                    (
                        title,
                        category,
                        content_md or "",
                        json.dumps(tags, ensure_ascii=False),
                        1 if payload.get("is_pinned") in (True, 1, "true", "1") else 0,
                        folder_rel_path,
                        now_str,
                        now_str,
                    ),
                )
                rid = int(cur.lastrowid)
                rec_category = category

            first_new_doc_id = None
            if "archive_date" in payload:
                conn.execute("UPDATE important_records SET archive_date=? WHERE id=?",
                             (str(payload["archive_date"] or "").strip(), rid))
            _set_shelf_task(conn, "important_records", rid, payload)
            extracted_texts_for_empty_md = []
            for fname, raw_bytes, ext_text, ftype, csig in prepared_files:
                dest_path = batch.save(rec_folder, fname, raw_bytes)
                st = dest_path.stat()
                if not ftype:
                    ext_text, ftype = extract_document_text(dest_path)
                if ext_text and not ext_text.startswith("["):
                    extracted_texts_for_empty_md.append(ext_text)
                rel_file = str(dest_path.relative_to(ws_root)).replace("\\", "/")
                conn.execute(
                    """
                    INSERT INTO documents (
                        task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                        file_type, file_size, mtime, extracted_text,
                        tags_json, is_starred, is_pinned, created_at, updated_at, content_hash
                    ) VALUES (NULL, NULL, ?, ?, ?, ?, 'record', '', ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        file_size=excluded.file_size,
                        mtime=excluded.mtime,
                        extracted_text=excluded.extracted_text,
                        content_hash=excluded.content_hash,
                        updated_at=excluded.updated_at
                    """,
                    (
                        rid,
                        dest_path.name,
                        rel_file,
                        rec_category,
                        ftype,
                        st.st_size,
                        st.st_mtime,
                        ext_text,
                        json.dumps(tags, ensure_ascii=False),
                        now_str,
                        now_str,
                        csig,
                    ),
                )
                r_doc = conn.execute("SELECT id FROM documents WHERE rel_path = ?", (rel_file,)).fetchone()
                if r_doc:
                    did = int(r_doc["id"])
                    _sync_fts_doc(conn, did)
                    if first_new_doc_id is None:
                        first_new_doc_id = did

            # 仅当 primary_doc_id 为空时才设为首文档，不无条件覆盖
            if first_new_doc_id is not None:
                conn.execute(
                    "UPDATE important_records SET primary_doc_id = COALESCE(primary_doc_id, ?) WHERE id = ?",
                    (first_new_doc_id, rid),
                )

            curr_rec = conn.execute("SELECT content_md FROM important_records WHERE id = ?", (rid,)).fetchone()
            if curr_rec and not existing_row and not (curr_rec["content_md"] or "").strip() and extracted_texts_for_empty_md:
                conn.execute(
                    "UPDATE important_records SET content_md = ? WHERE id = ?",
                    ("\n\n".join(extracted_texts_for_empty_md)[:8000], rid),
                )

            write_record_readme_file(conn, rid, batch)
            batch.commit(conn)
            final_row = conn.execute("SELECT * FROM important_records WHERE id = ?", (rid,)).fetchone()
            res = serialize_record(conn, final_row, ws_root=ws_root,
                                   include_structured_preview=not payload.get("_light_response"))
    return res


# ==================== 周期性/常态化工作自动派生引擎 ====================
def compute_current_period_key(freq_type: str, freq_value: int, today: Optional[date] = None) -> Tuple[str, bool, str]:
    d = today or date.today()
    if freq_type == "weekly":
        iso_y, iso_w, iso_d = d.isocalendar()
        pkey = f"{iso_y}-W{iso_w:02d}"
        target_weekday = max(1, min(7, int(freq_value or 4)))
        monday = d - timedelta(days=iso_d - 1)
        target_date = monday + timedelta(days=target_weekday - 1)
        is_due = d >= target_date
        return pkey, is_due, target_date.strftime("%Y-%m-%d")
    elif freq_type == "monthly":
        pkey = f"{d.year}-{d.month:02d}"
        target_day = max(1, min(28, int(freq_value or 25)))
        target_date = date(d.year, d.month, target_day)
        is_due = d.day >= target_day
        return pkey, is_due, target_date.strftime("%Y-%m-%d")
    elif freq_type == "quarterly":
        q = (d.month - 1) // 3 + 1
        pkey = f"{d.year}-Q{q}"
        end_month = q * 3
        target_day = max(1, min(28, int(freq_value or 25)))
        target_date = date(d.year, end_month, target_day)
        is_due = d >= (target_date - timedelta(days=7))
        return pkey, is_due, target_date.strftime("%Y-%m-%d")
    else:
        interval = max(1, int(freq_value or 7))
        epoch_days = (d - date(2026, 1, 1)).days
        bucket = epoch_days // interval
        pkey = f"D{interval}-{bucket}"
        return pkey, True, d.isoformat()


def _recurring_values(body: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Tuple[str, int, int]:
    values = dict(current or {})
    values.update({k: v for k, v in body.items() if v is not None})
    freq = str(values.get("freq_type", "weekly"))
    limits = {"weekly": 7, "monthly": 28, "quarterly": 28, "custom_days": 36500}
    if freq not in limits:
        raise ValueError("无效的周期类型")
    day = str(values.get("freq_value", 4)).strip()
    offset = str(values.get("deadline_offset_days", 1)).strip()
    if not re.fullmatch(r"\d{1,5}", day) or not 1 <= int(day) <= limits[freq]:
        raise ValueError(f"触发日须为 1 至 {limits[freq]} 的整数")
    if not re.fullmatch(r"[+-]?\d{1,5}", offset) or abs(int(offset)) > 36500:
        raise ValueError("截止偏移必须为 -36500 至 36500 之间的整数天数")
    return freq, int(day), int(offset)


def _recurring_deadline(base: str, offset: Any) -> str:
    return (date.fromisoformat(base) + timedelta(days=int(offset or 0))).isoformat()


def _remove_failed_spawn_dir(folder: Path) -> None:
    """只回收本次派生独占新建的目录和生成的说明文件，不递归删除用户资料。"""
    if folder.is_symlink():
        return
    readme = folder / "00_事项要求与进展.md"
    try:
        if readme.is_file() and not readme.is_symlink():
            with readme.open("r", encoding="utf-8") as f:
                generated = f.readline().startswith("<!-- gw_task_id: ")
            if generated:
                readme.unlink()
        folder.rmdir()
    except (OSError, UnicodeError) as exc:
        logger.warning("周期派生回滚时保留了未清空的目录 %s: %s", folder, exc)


def spawn_task_from_recurring_rule(rule_id: int, force_manual: bool = False) -> Optional[Dict[str, Any]]:
    """手动仅越过触发日，不越过每规则每周期一次的限制；跨进程也使用同一 SQLite 事务。"""
    with DB_LOCK, db_conn() as conn, contextlib.ExitStack() as rollback:
        conn.execute("BEGIN IMMEDIATE")
        rule = conn.execute("SELECT * FROM recurring_rules WHERE id = ?", (rule_id,)).fetchone()
        if not rule:
            return None
        today = date.today()
        pkey, due, base = compute_current_period_key(rule["freq_type"], rule["freq_value"], today)
        if not force_manual and (not rule["enabled"] or not due):
            return None

        prior = conn.execute(
            "SELECT task_id FROM recurring_spawns WHERE rule_id = ? AND period = ?", (rule_id, pkey)
        ).fetchone()
        # 兼容旧版手动重复派生留下的“周期_MMDDHHMM”标记。只按完整周期匹配。
        if not prior and re.fullmatch(re.escape(pkey) + r"(?:_\d{8})?", rule["last_spawned_period"] or ""):
            old = conn.execute(
                "SELECT id FROM tasks WHERE recurring_id = ? AND instr(title, ?) > 0 ORDER BY id DESC LIMIT 1",
                (rule_id, pkey),
            ).fetchone()
            prior = {"task_id": old["id"] if old else None}
            conn.execute("INSERT INTO recurring_spawns(rule_id, period, task_id) VALUES (?, ?, ?)",
                         (rule_id, pkey, prior["task_id"]))
            conn.execute("UPDATE recurring_rules SET last_spawned_period = ? WHERE id = ?", (pkey, rule_id))
            conn.commit()
        if prior:
            if not force_manual:
                return None
            existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (prior["task_id"],)).fetchone()
            task = serialize_task(conn, existing, include_refs=False) if existing else {
                "id": None, "title": rule["title_template"],
            }
            return dict(task, already_spawned=True, period=pkey)

        prev_doc = conn.execute("""
            SELECT d.filename FROM documents d JOIN tasks t ON d.task_id = t.id
            WHERE t.recurring_id = ? AND d.doc_role IN ('draft', 'template')
            ORDER BY d.id DESC LIMIT 1
        """, (rule_id,)).fetchone()
        hint = (f"已由周期规则自动派生，可参考上期材料《{prev_doc['filename']}》起草本期材料"
                if prev_doc else "周期性工作自动派生")
        title = (rule["title_template"].replace("{period}", pkey)
                 .replace("{month}", f"{today.month}月").replace("{date}", today.strftime("%m-%d")))
        if pkey not in title:
            title = f"【{pkey}】{title}"

        conn.execute("INSERT INTO recurring_spawns(rule_id, period) VALUES (?, ?)", (rule_id, pkey))
        task = create_task_record({
            "title": title,
            "source_channel": rule["source_channel"] or "周期性工作",
            "issuing_org": rule["issuing_org"] or "",
            "priority": rule["priority"] or "重要",
            "deadline": _recurring_deadline(base, rule["deadline_offset_days"]),
            "category": rule["category"] or get_fallback_task_category(),
            "summary": rule["summary"] or f"周期性常态化工作（周期：{pkey}）",
            "checklist": json.loads(rule["checklist_json"] or "[]"),
            "initial_progress": hint,
            "recurring_id": rule_id,
            "auto_ai": False,
        }, _spawn=(conn, rollback))
        conn.execute("UPDATE recurring_spawns SET task_id = ? WHERE rule_id = ? AND period = ?",
                     (task["id"], rule_id, pkey))
        conn.execute("UPDATE recurring_rules SET last_spawned_period = ?, last_spawned_at = ? WHERE id = ?",
                     (pkey, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), rule_id))
        conn.commit()
        rollback.pop_all()
        return task


def check_and_spawn_all_recurring() -> int:
    with DB_LOCK:
        with db_conn() as conn:
            rules = conn.execute("SELECT id FROM recurring_rules WHERE enabled = 1").fetchall()
    spawned = 0
    for r in rules:
        if spawn_task_from_recurring_rule(r["id"], force_manual=False):
            spawned += 1
    return spawned


def _build_minimal_xlsx_bytes(sheet_name: str, rows: List[List[str]]) -> bytes:
    """零依赖生成标准 OpenXML .xlsx 文件字节流，用于初始化预置重要底数表"""
    buf = io.BytesIO()
    shared_strs: List[str] = []
    str_map: Dict[str, int] = {}

    def get_ss_idx(s: str) -> int:
        if s not in str_map:
            str_map[s] = len(shared_strs)
            shared_strs.append(s)
        return str_map[s]

    row_xmls = []
    for r_i, row in enumerate(rows, 1):
        c_xmls = []
        for c_i, val in enumerate(row):
            col_letter = chr(ord("A") + c_i)
            ref = f"{col_letter}{r_i}"
            s_val = str(val or "")
            if re.match(r"^\d+(\.\d+)?$", s_val):
                c_xmls.append(f'<c r="{ref}"><v>{s_val}</v></c>')
            else:
                idx = get_ss_idx(s_val)
                c_xmls.append(f'<c r="{ref}" t="s"><v>{idx}</v></c>')
        row_xmls.append(f'<row r="{r_i}">{"".join(c_xmls)}</row>')

    import html as _html
    ss_items = "".join(f"<si><t>{_html.escape(s)}</t></si>" for s in shared_strs)
    ss_xml = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared_strs)}" uniqueCount="{len(shared_strs)}">{ss_items}</sst>'
    ws_xml = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
    wb_xml = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="{_html.escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets></workbook>'
    wb_rels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/></Relationships>'
    root_rels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>'
    ctypes = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>'

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ctypes.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("xl/workbook.xml", wb_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", ws_xml.encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", ss_xml.encode("utf-8"))
    return buf.getvalue()


def _build_minimal_pptx_bytes(slides_content: List[Tuple[str, List[str]]]) -> bytes:
    """零依赖生成标准 OpenXML .pptx 课件文件字节流"""
    import html as _html
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        ctypes_overrides = []
        for idx, (stitle, sbullets) in enumerate(slides_content, 1):
            p_nodes = [f'<a:p><a:r><a:t>{_html.escape(stitle)}</a:t></a:r></a:p>']
            for b in sbullets:
                p_nodes.append(f'<a:p><a:r><a:t>{_html.escape(b)}</a:t></a:r></a:p>')
            slide_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                '<p:cSld><p:spTree><p:sp><p:txBody>'
                + "".join(p_nodes)
                + '</p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
            )
            zf.writestr(f"ppt/slides/slide{idx}.xml", slide_xml.encode("utf-8"))
            ctypes_overrides.append(
                f'<Override PartName="/ppt/slides/slide{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
            )
        ctypes = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            + "".join(ctypes_overrides)
            + '</Types>'
        )
        zf.writestr("[Content_Types].xml", ctypes.encode("utf-8"))
    return buf.getvalue()


def seed_demo_data_if_empty() -> None:
    """灌入示例数据。**整个进程生命周期内最多执行一次**。

    历史缺陷：本函数原先只判断「表是否为空」，导致用户删光示例后，下次启动又被重新灌回，
    表现为「删了又自己出来」。现在用 config 里的 `seed_demo_done` 做一次性闸门，
    并且 `demo_data_enabled` 默认 false，升级后的运行环境绝不会再自动生成示例。
    """
    cfg = load_config()
    if cfg.get("seed_demo_done", True):
        return
    if not cfg.get("demo_data_enabled", False):
        return

    # 先落标记，保证即便中途异常也不会无限重试
    cfg["seed_demo_done"] = True
    save_config(cfg)

    with DB_LOCK:
        with db_conn() as conn:
            rec_cnt = conn.execute("SELECT COUNT(*) FROM recurring_rules").fetchone()[0]
            if rec_cnt == 0:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                cur_wk_key, _, _ = compute_current_period_key("weekly", 4)
                cur_mo_key, _, _ = compute_current_period_key("monthly", 25)
                conn.execute(
                    """
                    INSERT INTO recurring_rules (
                        title_template, category, source_channel, issuing_org, priority,
                        freq_type, freq_value, deadline_offset_days, summary, checklist_json,
                        enabled, last_spawned_period, last_spawned_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        "报送《重点行业领域重大事故隐患排查整治周调度简表》({period})",
                        "02_省及潍坊来文",
                        "上级来文",
                        "县安委办",
                        "重要",
                        "weekly",
                        4,
                        1,
                        "每周常态化调度：汇总工贸、危化、非煤矿山等重点领域重大事故隐患排查数据并撰写300字工作亮点。",
                        json.dumps([
                            {"id": "chk_1", "text": "汇总各领域本周重大事故隐患排查数据填写周调度简表", "done": False},
                            {"id": "chk_2", "text": "撰写300字以内本周工作亮点小结报综合科", "done": False},
                        ], ensure_ascii=False),
                        cur_wk_key,
                        now_str,
                        now_str,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO recurring_rules (
                        title_template, category, source_channel, issuing_org, priority,
                        freq_type, freq_value, deadline_offset_days, summary, checklist_json,
                        enabled, last_spawned_period, last_spawned_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        "{month}全县自然灾害风险形势联合会商与月度防灾减灾工作总结",
                        "02_省及潍坊来文",
                        "上级来文",
                        "市应急管理局",
                        "重要",
                        "monthly",
                        25,
                        3,
                        "每月底常态化会商：联合气象、水利、自然资源开展下月自然灾害风险研判，并报送本月防灾减灾工作总结。",
                        json.dumps([
                            {"id": "chk_1", "text": "收集气象、水利、自然资源、森防部门下月风险研判意见", "done": False},
                            {"id": "chk_2", "text": "起草月度自然灾害风险形势会商报告与防灾减灾工作总结", "done": False},
                        ], ensure_ascii=False),
                        cur_mo_key,
                        now_str,
                        now_str,
                    ),
                )

            task_cnt = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            arch_cnt = conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0]
            imp_cnt = conn.execute("SELECT COUNT(*) FROM important_records").fetchone()[0]
            conn.commit()
    # 1. 初始化示例【📦 资料存档】归档包（若为空）
    if arch_cnt == 0:
        pptx_bytes = _build_minimal_pptx_bytes([
            ("冬春防灾减灾与应急信息报送业务培训课件", ["主讲单位：综合防灾减灾科", "时间：2026年11月17日", "参训范围：各镇街、开发区应急办业务骨干"]),
            ("第一部分：灾情初报与续报时限要求", ["1. 突发灾情发生后 1 小时内完成初报", "2. 严禁迟报、谎报、瞒报、漏报", "3. 现场照片需附带时间地点水印与经纬度底数"]),
            ("第二部分：冬春救助台账规范化管理", ["1. 严格落实“户报、村评、乡审、县定”程序", "2. 棉大衣、棉被等物资出入库账物相符率必须达到 100%"]),
        ])
        create_archive_record({
            "title": "11.17冬春防灾减灾会商暨业务培训会议记录",
            "archive_date": "2026-11-17",
            "category": "01_会议记录",
            "notes_md": (
                "### 会议核心纪要\n"
                "- **会议时间**：2026年11月17日 14:30\n"
                "- **参会范围**：局分管领导、防灾减灾科、气象局、水利局及各镇街应急办主任\n"
                "- **议定事项**：\n"
                "  1. 各镇街于 11月20日前完成辖区低温雨雪冰冻易受灾点位与独居老人温暖过冬摸底；\n"
                "  2. 现场发放《冬春防灾减灾与应急信息报送业务培训课件.pptx》，统一规范灾情直报口径；\n"
                "  3. 建立气象橙色预警直达村（社区）网格员的“叫应”抽查台账。"
            ),
            "tags": ["会议记录", "冬春防灾", "业务培训"],
            "is_pinned": True,
            "files": [
                {
                    "filename": "冬春防灾减灾与应急信息报送业务培训课件.pptx",
                    "content_base64": base64.b64encode(pptx_bytes).decode("ascii"),
                }
            ],
        })

        svg_photo_1 = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="640" height="400" viewBox="0 0 640 400">'
            '<rect width="640" height="400" fill="#1E293B"/>'
            '<rect x="24" y="24" width="592" height="352" rx="8" fill="#0F172A" stroke="#3B82F6" stroke-width="2"/>'
            '<text x="48" y="80" fill="#60A5FA" font-family="sans-serif" font-size="22" font-weight="bold">📸 下沉督导现场记录照片 (01)</text>'
            '<text x="48" y="130" fill="#F8FAFC" font-family="sans-serif" font-size="18">巡查点位：县级救灾物资储备中心二号库区</text>'
            '<text x="48" y="170" fill="#CBD5E1" font-family="sans-serif" font-size="15">核验内容：棉大衣 2,200 件、棉被 2,800 床、应急发电机组 16 台</text>'
            '<text x="48" y="210" fill="#34D399" font-family="sans-serif" font-size="15">核查结论：物资码放规范、出入库二维码台账清晰、设备点火测试正常</text>'
            '<text x="48" y="340" fill="#94A3B8" font-family="monospace" font-size="13">拍摄时间：2026-11-18 10:15 | 督导组：第一联合检查组</text>'
            '</svg>'
        ).encode("utf-8")
        create_archive_record({
            "title": "11.18救灾物资库与重点企业隐患排查下沉照片",
            "archive_date": "2026-11-18",
            "category": "03_下沉督导照片",
            "notes_md": (
                "### 现场下沉督导记录\n"
                "- **下沉时间**：2026年11月18日上午\n"
                "- **检查点位**：县级救灾物资储备中心、开发区 2 家重点工贸企业\n"
                "- **现场情况**：救灾物资库帐篷、棉被、折叠床账物相符；对工业园区消防通道及防冻保温措施进行了现场拍照取证留存。"
            ),
            "tags": ["下沉照片", "物资核查", "隐患排查"],
            "is_pinned": False,
            "files": [
                {
                    "filename": "11.18_县救灾物资储备库下沉核查现场图.svg",
                    "content_base64": base64.b64encode(svg_photo_1).decode("ascii"),
                }
            ],
        })

    # 2. 初始化示例【📌 重要事项记录】常备知识库（若为空）
    if imp_cnt == 0:
        flood_xlsx = _build_minimal_xlsx_bytes(
            "防汛水库与重点部位底数",
            [
                ["序号", "水库/河道名称", "所在镇街", "工程规模", "总库容(万m³)", "汛限水位(m)", "防汛行政责任人", "技术责任人", "24h值班电话"],
                ["1", "王吴水库", "王吴镇", "大型水库", "15800", "68.50", "张建国", "李海涛", "0536-2321001"],
                ["2", "峡山水库高密库区", "注沟社区", "重点拦蓄区", "8600", "42.10", "王志远", "刘明辉", "0536-2321002"],
                ["3", "胶河防洪重点段", "朝阳街道", "骨干河道", "设计流量850m³/s", "警戒水位28.2", "赵鹏飞", "陈卫东", "0536-2321003"],
                ["4", "北胶莱河排涝段", "柏城镇", "骨干河道", "设计流量620m³/s", "警戒水位24.8", "孙立军", "周晓峰", "0536-2321004"],
                ["5", "城区铁路桥下穿涵洞", "密水街道", "城区易涝点", "泵站排水1.2万m³/h", "积水预警25cm", "林国强", "吴建华", "0536-2321005"],
            ],
        )
        upsert_important_record({
            "title": "高密汛情基本情况",
            "category": "01_汛情与防灾底数",
            "is_pinned": True,
            "tags": ["汛情底数", "水库河道", "防汛责任人", "常备速查"],
            "content_md": (
                "# 高密汛情与防洪工程基本情况速查\n\n"
                "## 一、水系与流域总体格局\n"
                "辖区主要属胶莱河水系，境内共有骨干河道 **7 条**（胶河、北胶莱河、五龙河、墨水河、张鲁河、秀水河、白羊河），"
                "大中小型水库及重点塘坝 **32 座**（其中大型水库 1 座、中型水库 2 座、小型水库 29 座），"
                "多年平均汛期（6月1日—9月30日）降水量约 **485 毫米**，占全年降水量的 72% 以上。\n\n"
                "## 二、防汛应急响应四级阈值速查\n"
                "| 响应等级 | 启动条件核心指标 | 指挥部坐镇调度要求 | 抢险物资与队伍指令 |\n"
                "| :--- | :--- | :--- | :--- |\n"
                "| **Ⅳ级（一般）** | 24小时降雨量达 50~100mm 或发布暴雨蓝色/黄色预警 | 防办主任坐镇指挥部联合值守 | 镇街巡河员全员上岗，城区排涝泵站预抽排 |\n"
                "| **Ⅲ级（较大）** | 24小时降雨量达 100~150mm 或骨干河道超警戒水位 | 分管副指挥长坐镇，气象水利每2小时会商 | 县级综合救援队前置备勤，危旧房人员提前转移 |\n"
                "| **Ⅱ级（重大）** | 24小时降雨量超 150mm 或大型水库逼近汛限水位 | 指挥长坐镇，全县启动“关停撤转”硬措施 | 调集机械化抢险队、冲锋舟与防汛块石袋前置驻守 |\n"
                "| **Ⅰ级（特别重大）** | 遭遇超标准洪水、漫坝管涌重大险情 | 主要领导一线靠前指挥，全社会总动员 | 全力组织受威胁群众扩面转移安置，确保零伤亡 |\n\n"
                "## 三、重点抢险救援力量与物资常备底数\n"
                "- **专业及社会应急队伍**：共 **14 支、680 人**（含综合应急救援大队 120 人、水利抢险队 160 人、市政排涝队 110 人）。\n"
                "- **防汛物资储备底数**：防汛编织袋 **28 万条**、土工布 **4.5 万平方米**、救生衣 **3,600 件**、大流量移动排涝泵车 **8 台**、冲锋舟及橡皮艇 **24 艘**。\n"
                "- **附表**：下方已挂载《高密防汛重点水库与易涝点责任人底数表.xlsx》，可直接页内搜索任意镇街或水库名称。"
            ),
            "files": [
                {
                    "filename": "高密防汛重点水库与易涝点责任人底数表.xlsx",
                    "content_base64": base64.b64encode(flood_xlsx).decode("ascii"),
                }
            ],
        })

        eq_md = (
            "# 全县地震应急预案与黄金一小时处置操作指南\n\n"
            "## 一、应急响应分级与自动触发标准\n"
            "| 响应级别 | 震级与烈度触发条件 | 启动权限 | 第一时间核心动作 |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| **Ⅰ级 / Ⅱ级响应** | 辖区内发生 $M \\ge 5.0$ 级地震，或造成显著人员伤亡 | 县委、县政府主要领导 | 立即成立抗震救灾现场指挥部，断电断气排险，全员搜救 |\n"
            "| **Ⅲ级响应** | 辖区内发生 $4.0 \\le M < 5.0$ 级地震，震感强烈 | 县抗震救灾指挥部指挥长 | 15分钟内集结应急、消防、卫健、住建、交通赶赴震中 |\n"
            "| **Ⅳ级响应** | 辖区内发生 $3.0 \\le M < 4.0$ 级有感地震，或周边波及 | 县应急管理局主要负责人 | 30分钟内完成各镇街震情速报摸底，发布权威震情通报 |\n\n"
            "## 二、震后“黄金 1 小时”工作清单（按分钟推进）\n"
            "1. **震后 0~15 分钟（信息核实与响应启动）**：\n"
            "   - 值班室立即向省市地震台网核实发震时刻、震中经纬度、震级与震源深度；\n"
            "   - 通过应急广播、微信工作群、政务短信一键启动“震情零报告”叫应机制。\n"
            "2. **震后 15~30 分钟（力量集结与生命线排查）**：\n"
            "   - 消防救援大队、综合应急救援队携带生命探测仪、破拆装备出动；\n"
            "   - 供电、燃气、危化品科立即排查危化园区管网、变电站、水库大坝有无次生灾害。\n"
            "3. **震后 30~60 分钟（灾情初报与避难场所启用）**：\n"
            "   - 汇总各镇街第一轮人员伤亡、房屋倒损情况，按程序向上级报送《震情灾情初报》；\n"
            "   - 全面开放全县 **18 处** 规范化地震应急避难场所（文体公园、市民广场、各中小学操场）。"
        )
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tf_eq:
            tmp_docx = Path(tf_eq.name)
        try:
            build_gb9704_docx(
                output_path=tmp_docx,
                raw_text=eq_md,
                title="全县地震应急预案与黄金一小时处置指南",
                issuing_org="县抗震救灾指挥部办公室",
                mode="report",
            )
            eq_docx_bytes = tmp_docx.read_bytes()
        finally:
            tmp_docx.unlink(missing_ok=True)

        upsert_important_record({
            "title": "地震应急预案",
            "category": "02_突发事件应急预案",
            "is_pinned": True,
            "tags": ["地震预案", "黄金一小时", "避难场所", "响应分级"],
            "content_md": eq_md,
            "files": [
                {
                    "filename": "全县地震应急预案与黄金一小时处置指南_标准排版.docx",
                    "content_base64": base64.b64encode(eq_docx_bytes).decode("ascii"),
                }
            ],
        })

    if task_cnt > 0:
        return

    sample_incoming_text = (
        "鲁应急发〔2026〕42号\n"
        "市应急管理局关于开展冬春自然灾害风险形势会商与低温雨雪冰冻防范工作的通知\n\n"
        "各区县应急管理局：\n"
        "为扎实做好今冬明春自然灾害防范应对工作，请各区县结合辖区实际开展以下工作：\n"
        "一、请于2026年11月18日前组织气象、水利、自然资源、住建等部门完成一轮冬春自然灾害风险形势联合会商，形成会商分析报告。\n"
        "二、全面摸排救灾物资储备库点（棉大衣、棉被、应急照明设备等）库存底数，于11月20日前报送《冬春救灾物资储备摸底统计表》。\n"
        "三、严格落实24小时值班和领导带班制度，遇突发灾情第一时间通过国家自然灾害灾情管理系统报送。"
    )
    sample_draft_text = (
        "关于我县2026—2027年度冬春自然灾害风险形势会商分析与防范工作方案（初稿）\n\n"
        "一、基本态势研判\n"
        "根据县气象局、水利局、自然资源和规划局联合会商意见，预计今冬明春我县气温较常年略偏低，存在阶段性寒潮与低温雨雪冰冻天气过程，森林火险等级在12月至次年2月处于较高水平。\n\n"
        "二、重点防范措施\n"
        "（一）强化监测预警与部门联合叫应机制\n"
        "建立气象、水利、应急、交通多部门全天候灾情会商机制，遇橙色及以上预警立即启动直达基层责任人的“叫应”闭环。\n"
        "（二）扎实做好救灾物资与装备统筹保障\n"
        "已完成县级救灾物资库清点，现储备棉被2800床、棉大衣2200件、折叠床1000张、帐篷600顶，账物相符。\n"
        "（三）加强重点区域隐患排查\n"
        "针对山区道路、老旧大棚及敬老院开展防冻防风专项巡查。"
    )

    create_task_record({
        "title": "关于开展冬春自然灾害风险形势会商与低温雨雪冰冻防范工作的通知",
        "source_channel": "上级来文",
        "doc_number": "鲁应急发〔2026〕42号",
        "issuing_org": "市应急管理局",
        "priority": "紧急",
        "deadline": datetime.now().strftime("%Y-%m-%d"),
        "category": "02_省及潍坊来文",
        "raw_notice_text": sample_incoming_text,
        "auto_ai": True,
        "is_pinned": True,
        "initial_progress": "已联系气象、水利、自然资源科室收集会商意见，救灾物资储备底数正在核对。",
        "files": [
            {
                "filename": "鲁应急发2026-42号_关于开展冬春自然灾害风险形势会商的通知.txt",
                "content_base64": base64.b64encode(sample_incoming_text.encode("utf-8")).decode("ascii"),
                "doc_role": "incoming",
            },
            {
                "filename": "我县冬春自然灾害风险形势会商分析报告_初稿.md",
                "content_base64": base64.b64encode(sample_draft_text.encode("utf-8")).decode("ascii"),
                "doc_role": "draft",
            },
        ],
    })


def _reselect_record_primary_doc(conn: sqlite3.Connection, record_id: int, deleted_doc_id: int) -> None:
    """删除文档时若其为重要事项记录的 primary_doc_id，自动重选剩余首文档或置 NULL"""
    rec = conn.execute("SELECT primary_doc_id FROM important_records WHERE id = ?", (record_id,)).fetchone()
    if rec and rec["primary_doc_id"] == deleted_doc_id:
        nxt = conn.execute(
            "SELECT id FROM documents WHERE record_id = ? ORDER BY id ASC LIMIT 1",
            (record_id,),
        ).fetchone()
        conn.execute(
            "UPDATE important_records SET primary_doc_id = ? WHERE id = ?",
            (int(nxt["id"]) if nxt else None, record_id),
        )


def _remap_rel_path(old_path: str, mappings: Dict[str, str]) -> str:
    """按最长目录前缀查找；大分类合并避免为每条记录遍历所有文件。"""
    prefix = old_path
    while prefix:
        if prefix in mappings:
            return mappings[prefix] + old_path[len(prefix):]
        prefix = prefix.rpartition("/")[0]
    return old_path


def _checked_category_path(root, old_path, mappings):
    result = _remap_rel_path(old_path, mappings)
    if not old_path or old_path == result or not (root / old_path).exists():
        raise ValueError("source changed before move")
    return result


class CategoryMoveError(RuntimeError):
    pass


def _plan_category_move(source: Path, target: Path) -> List[Tuple[Path, Path]]:
    """即便文件名和字节相同，也必须为每条记录保留独立路径及 ID。"""
    if source.is_symlink() or target.is_symlink() or not source.is_dir():
        raise ValueError("invalid category")
    if not target.exists():
        return [(source, target)]
    if not target.is_dir() or source.samefile(target):
        raise ValueError("invalid category target")
    occupied = {os.path.normcase(entry.name) for entry in target.iterdir()}
    pairs = []
    for item in sorted(source.iterdir()):
        if item.is_symlink():
            raise ValueError("linked entry")
        if item.name == ".gitkeep":
            if not item.is_file() or item.stat().st_size:
                raise ValueError("nonempty placeholder")
            continue
        stem, suffix = (item.stem, item.suffix) if item.is_file() else (item.name, "")
        name, n = item.name, 2
        while os.path.normcase(name) in occupied:
            name = f"{stem}_{n}{suffix}"
            n += 1
        occupied.add(os.path.normcase(name))
        pairs.append((item, target / name))
    return pairs


def _move_category_entry(src: Path, dst: Path) -> None:
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(dst)
    if src.is_file() and os.name != "nt":
        # 不使用会静默替换并发写入文件的 POSIX rename。
        os.link(str(src), str(dst))
        try:
            src.unlink()
        except OSError:
            dst.unlink()
            raise
    else:
        src.rename(dst)


def _move_detachments(conn, mappings, new_category):
    for row in conn.execute("SELECT * FROM workspace_detached").fetchall():
        rel = _remap_rel_path(row["rel_path"], mappings)
        if rel == row["rel_path"]:
            continue
        snapshot = row["snapshot"]
        if snapshot:
            item, docs = json.loads(snapshot)
            item.update(folder_rel_path=rel, category=new_category)
            for doc in docs:
                doc.update(rel_path=_remap_rel_path(doc["rel_path"], mappings), category=new_category)
            snapshot = json.dumps([item, docs], ensure_ascii=False)
        conn.execute("UPDATE workspace_detached SET rel_path=?,snapshot=? WHERE kind=? AND owner_id=?",
                     (rel, snapshot, row["kind"], row["owner_id"]))


def _reconcile_owned_doc_rel_path(conn, ws_root, row, folder_rel):
    """Only repair a stale path inside its declared owner, with matching original bytes."""
    old_rel = str(row["rel_path"] or "")
    folder_rel = str(folder_rel or "").rstrip("/")
    folder = ws_root / folder_rel
    old_path = ws_root / old_rel
    if (not folder_rel or folder.is_symlink() or not _is_safe_subpath(folder, ws_root)
            or folder.resolve() == ws_root or not folder.is_dir()):
        raise ReadmeConflict("资料包目录不可用，请备份后核对目录。")
    if (old_rel.startswith(folder_rel + "/") and _is_safe_subpath(old_path, folder)
            and old_path.is_file() and not old_path.is_symlink()):
        return old_rel

    old_parts, owner_parts = old_rel.split("/"), folder_rel.split("/")
    signature = str(row["content_hash"] or "")
    if (len(old_parts) < 4 or len(owner_parts) != 3 or old_parts[0] != owner_parts[0]
            or any(x in ("", ".", "..") for x in old_parts) or not signature.startswith("sha256:")
            or old_path.exists() or old_path.is_symlink()):
        raise ReadmeConflict("资料包内有未能定位的附件，未更改原件。请核对备份后同步。")
    candidate = folder.joinpath(*old_parts[3:])
    rel = candidate.relative_to(ws_root).as_posix()
    if (candidate.name != row["filename"] or candidate.is_symlink() or not _is_safe_subpath(candidate, folder)
            or not candidate.is_file()
            or conn.execute("SELECT 1 FROM documents WHERE rel_path=? AND id<>?", (rel, row["id"])).fetchone()
            or _file_content_sig(candidate) != signature):
        raise ReadmeConflict("资料包内有未能核对原件的附件，未移动。请核对后刷新。")
    return rel


def _repair_library_attachment_indexes(conn, ws_root):
    """升级旧版已写坏的分类/路径；只改索引，不移动或覆盖原件。"""
    for table, fk in (("archives", "archive_id"), ("important_records", "record_id")):
        mismatches = conn.execute(f"""
            SELECT d.id,d.filename,d.rel_path,d.content_hash,p.category AS owner_category,p.folder_rel_path
              FROM documents d JOIN {table} p ON p.id=d.{fk}
             WHERE p.folder_rel_path <> '' AND
                    (d.category IS NOT p.category OR
                     substr(d.rel_path,1,length(p.folder_rel_path)+1) <> p.folder_rel_path || '/')
        """).fetchall()
        blocked = 0
        for row in mismatches:
            try:
                rel = _reconcile_owned_doc_rel_path(conn, ws_root, row, row["folder_rel_path"])
            except ReadmeConflict:
                blocked += 1
                continue
            conn.execute("UPDATE documents SET category=?,rel_path=? WHERE id=?",
                         (row["owner_category"], rel, row["id"]))
            _sync_fts_doc(conn, row["id"])
        if blocked:
            logger.warning("有 %d 条资料附件索引缺少可验证的原件，已保留未动，需核对资料库或备份。", blocked)


def _rename_library_category_rows(conn, ws_root, scope, old_name, new_name, now, mappings):
    table, fk = ("archives", "archive_id") if scope == "archive" else ("important_records", "record_id")
    owners = conn.execute(f"SELECT id,folder_rel_path FROM {table} WHERE category=?", (old_name,)).fetchall()
    for owner in owners:
        old_folder = owner["folder_rel_path"] or ""
        new_folder = _checked_category_path(ws_root, old_folder, mappings)
        docs = conn.execute(
            f"SELECT id,filename,rel_path,content_hash FROM documents WHERE {fk}=?", (owner["id"],)
        ).fetchall()
        for doc in docs:
            rel = _reconcile_owned_doc_rel_path(conn, ws_root, doc, old_folder)
            new_rel = _checked_category_path(ws_root, rel, mappings)
            conn.execute(
                "UPDATE documents SET category=?,rel_path=?,filename=?,updated_at=? WHERE id=?",
                (new_name, new_rel, Path(new_rel).name, now, doc["id"]),
            )
            _sync_fts_doc(conn, doc["id"])
        conn.execute(
            f"UPDATE {table} SET category=?,folder_rel_path=?,updated_at=? WHERE id=?",
            (new_name, new_folder, now, owner["id"]),
        )


@contextlib.contextmanager
def _multi_category_move_transaction(ws_root, moves):
    """先规划后核对关联与目标；数据库和磁盘的失败均回退全部已完成步骤。"""
    with _SYNC_RUNNING_LOCK, DB_LOCK:
        try:
            with _IntakeBatch() as batch, db_conn() as conn:
                if get_workspace_root() != ws_root:
                    raise WorkspaceUnavailable("资料库已变更，请刷新后重试。")
                planned = []
                for scope, source, target in moves:
                    if not _is_safe_subpath(source, ws_root) or not _is_safe_subpath(target, ws_root):
                        raise ValueError("category path is outside current workspace")
                    merge = target.exists()
                    pairs = _plan_category_move(source, target)
                    mappings = {a.relative_to(ws_root).as_posix(): b.relative_to(ws_root).as_posix() for a, b in pairs}
                    planned.append((scope, source, target, merge, pairs, mappings))
                conn.execute("BEGIN IMMEDIATE")
                yield conn, {sc: mp for sc, _, _, _, _, mp in planned}
                for _sc, _source, target, _merge, _pairs, mappings in planned:
                    _move_detachments(conn, mappings, target.name)
                for _sc, source, _target, merge, pairs, _mappings in planned:
                    for src, dst in pairs:
                        batch.move(src, dst)
                    if merge:
                        batch.remove_empty_category(source)
                batch.commit(conn)
        except IntakeWriteError as exc:
            raise CategoryMoveError(str(exc)) from exc
        except ValueError as exc:
            raise CategoryMoveError("分类未改名或合并。请检查同名记录和目录状态，原件已保留。") from exc


@contextlib.contextmanager
def _category_move_transaction(ws_root, source, target):
    with _multi_category_move_transaction(ws_root, [("single", source, target)]) as (conn, mappings):
        yield conn, mappings["single"]


class WorkbenchHTTPRequestHandler(BaseHTTPRequestHandler):
    server_version = f"GWWorkbench/{VERSION}"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _is_localhost(self) -> bool:
        client_ip = self.client_address[0]
        return client_ip in ("127.0.0.1", "::1", "localhost")

    def _is_valid_agent_token(self, cfg: Dict[str, Any]) -> bool:
        agent_tok = self.headers.get("X-Agent-Token", "")
        cfg_tok = str(cfg.get("agent_token") or "")
        if not agent_tok or not cfg_tok:
            return False
        # 安全红线：默认 Token 仅允许本机使用，绝不允许远程 IP 借默认 Token 绕过 IP 白名单或鉴权
        if hmac.compare_digest(cfg_tok, DEFAULT_AGENT_TOKEN) and not self._is_localhost():
            return False
        return hmac.compare_digest(agent_tok, cfg_tok)

    def _guard_ip(self) -> bool:
        """IP 白名单闸门。放行返回 True；拦截返回 False 且请求已被终止。

        位于一切业务逻辑之前，覆盖所有 HTTP 路径（页面、API、静态文件、下载）。
        - 127.0.0.1 / ::1 永远放行
        - 携带正确非默认（或本机）X-Agent-Token 的请求放行
        - 不在白名单：默认直接断开 TCP 连接，不回任何 HTTP 响应
        """
        cfg = load_config()
        client_ip = self.client_address[0]

        if self._is_valid_agent_token(cfg):
            allowed, reason = True, "Agent Token"
        else:
            allowed, reason = ip_allowed(client_ip, cfg)

        if allowed:
            return True

        record_access(client_ip, urllib.parse.urlparse(self.path).path, self.command, "block", reason)
        print(f"  ⛔ [IP拦截] {client_ip} - {self.command} {self.path[:80]} ({reason})", flush=True)

        if str(cfg.get("ip_block_mode") or "drop") == "drop":
            self.close_connection = True
            try:
                self.connection.close()
            except Exception:
                pass
            self._guard_blocked = True
            return False

        try:
            self._send_json({"error": "访问受限"}, status=403)
        except Exception:
            pass
        return False

    def _get_cookies(self) -> Dict[str, str]:
        raw_cookie = self.headers.get("Cookie", "")
        c = cookies.SimpleCookie()
        try:
            c.load(raw_cookie)
            return {k: urllib.parse.unquote(v.value) for k, v in c.items()}
        except Exception:
            return {}

    def _check_auth(self) -> Tuple[bool, bool]:
        cfg = load_config()
        if self._is_localhost() or self._is_valid_agent_token(cfg):
            return True, True

        ck = self._get_cookies()
        view_pwd = str(cfg.get("view_password") or "")
        edit_pwd = str(cfg.get("edit_password") or "")
        client_ip = self.client_address[0]

        header_view = self.headers.get("X-View-Password", "")
        header_edit = self.headers.get("X-Edit-Password", "")

        hdr_view_ok = False
        hdr_edit_ok = False
        if header_view or header_edit:
            if _check_and_prune_rate_limit(client_ip):
                record_access(client_ip, urllib.parse.urlparse(self.path).path, self.command, "denied", "请求头密码尝试过于频繁")
            else:
                any_hdr_ok = False
                any_hdr_fail = False
                if header_view:
                    if view_pwd and hmac.compare_digest(header_view, view_pwd):
                        hdr_view_ok = True
                        any_hdr_ok = True
                    elif edit_pwd and hmac.compare_digest(header_view, edit_pwd):
                        hdr_view_ok = True
                        any_hdr_ok = True
                    else:
                        any_hdr_fail = True
                if header_edit:
                    if edit_pwd and hmac.compare_digest(header_edit, edit_pwd):
                        hdr_edit_ok = True
                        any_hdr_ok = True
                    else:
                        any_hdr_fail = True
                if any_hdr_fail:
                    _record_auth_failure(client_ip)
                    record_access(client_ip, urllib.parse.urlparse(self.path).path, self.command, "badpwd", "请求头口令不正确")
                elif any_hdr_ok:
                    _clear_auth_failures(client_ip)

        can_view = (not view_pwd) or _verify_cookie_token(ck.get("wb_view_pwd", ""), "view", view_pwd, cfg) or hdr_view_ok
        can_edit = _verify_cookie_token(ck.get("wb_edit_pwd", ""), "edit", edit_pwd, cfg) or hdr_edit_ok
        if can_edit:
            can_view = True
        return can_view, can_edit

    def _send_json(
        self,
        data: Any,
        status: int = 200,
        set_cookies: Optional[Dict[str, str]] = None,
        clear_cookies: Optional[List[str]] = None,
    ) -> None:
        if getattr(self, "_guard_blocked", False):
            return
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        use_gzip = (
            len(body) >= 1024
            and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        )
        if use_gzip:
            body = gzip.compress(body, compresslevel=5)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if set_cookies:
            for k, v in set_cookies.items():
                self.send_header(
                    "Set-Cookie",
                    f"{k}={urllib.parse.quote(v)}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax",
                )
        if clear_cookies:
            for k in clear_cookies:
                self.send_header(
                    "Set-Cookie",
                    f"{k}=; Path=/; Max-Age=0; SameSite=Lax",
                )
        self.end_headers()
        self.wfile.write(body)

    def _body_size(self, limit: int) -> int:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError as exc:
            raise IntakeError("无法识别请求长度，请重试。") from exc
        if length < 0:
            raise IntakeError("请求长度无效，请重试。")
        if length > limit:
            self.close_connection = True
            raise IntakeError(f"本次提交超过 {max(1, limit // 1048576)} MB 限制（含编码），请分批提交。", 413)
        return length

    def _read_json_body(self) -> Dict[str, Any]:
        length = self._body_size(MAX_JSON_BODY_BYTES)
        if not length:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise IntakeError("提交内容未传完，请重试。")
        try:
            val = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise IntakeError("提交内容不完整或格式错误，请重试。") from exc
        if not isinstance(val, dict):
            raise IntakeError("提交格式错误，应为 JSON 对象。")
        if "files" in val and (not isinstance(val["files"], list) or
                               not all(isinstance(f, dict) and isinstance(f.get("filename", ""), str)
                                       for f in val["files"])):
            raise IntakeError("附件列表格式不正确，请重新选择文件。")
        return val

    def _is_multipart_request(self) -> bool:
        ctype = (self.headers.get("Content-Type") or "").lower()
        return ctype.startswith("multipart/form-data")

    def _parse_multipart_form_data(self) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
        """纯标准库流式安全解析 multipart/form-data（不依赖已弃用的 cgi 模块）"""
        ctype = self.headers.get("Content-Type") or ""
        m_bnd = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', ctype, flags=re.IGNORECASE)
        if not m_bnd:
            raise IntakeError("上传内容缺少分隔符，请重新上传。")
        boundary = (m_bnd.group(1) or m_bnd.group(2) or "").encode("utf-8")
        length = self._body_size(MAX_MULTIPART_BODY_BYTES)

        # 真流式分块边界扫描解析：大文件逐段切分，避免 raw_body = spooled.read() + split() 双倍驻留内存
        delim = b"--" + boundary
        delim_len = len(delim)
        fields: Dict[str, str] = {}
        files: List[Dict[str, Any]] = []

        def _consume_part_bytes(part_data: bytes) -> None:
            if part_data.startswith(b"\r\n"):
                part_data = part_data[2:]
            elif part_data.startswith(b"\n"):
                part_data = part_data[1:]
            if part_data.endswith(b"\r\n"):
                part_data = part_data[:-2]
            elif part_data.endswith(b"\n"):
                part_data = part_data[:-1]

            sep_idx = part_data.find(b"\r\n\r\n")
            sep_len = 4
            if sep_idx == -1:
                sep_idx = part_data.find(b"\n\n")
                sep_len = 2
            if sep_idx == -1:
                raise IntakeError("上传附件头部不完整，请重新上传。")

            header_bytes = part_data[:sep_idx]
            payload_bytes = part_data[sep_idx + sep_len:]
            msg = BytesParser(policy=email_default_policy).parsebytes(header_bytes + b"\r\n\r\n")
            cd = msg.get("Content-Disposition") or ""
            field_name = msg.get_param("name", header="Content-Disposition") or ""
            fname = msg.get_param("filename", header="Content-Disposition")
            if isinstance(fname, tuple):
                fname = fname[2]
            if not fname:
                m_fn_star = re.search(r"filename\*=UTF-8''([^;\r\n]+)", cd, flags=re.IGNORECASE)
                if m_fn_star:
                    fname = urllib.parse.unquote(m_fn_star.group(1).strip().strip('"'))
                else:
                    m_fn = re.search(r'filename="([^"]*)"', cd, flags=re.IGNORECASE)
                    if m_fn:
                        fname = m_fn.group(1)

            if fname:
                files.append({
                    "filename": str(fname),
                    "raw_bytes": payload_bytes,
                    "content_type": msg.get_content_type() or "application/octet-stream",
                })
            elif field_name and field_name != "files":
                fields[str(field_name)] = payload_bytes.decode("utf-8", errors="replace")
            else:
                raise IntakeError("上传内容缺少附件名称，请重新选择文件。")

        remaining = length
        buf = bytearray()
        started = finished = False
        cur_part = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                if finished:
                    continue
                buf.extend(chunk)
                while True:
                    # 只按独立行分隔，避免把文件内部碰巧同名的字节串当成分隔符。
                    idx = buf.find(b"\n" + delim) if started else buf.find(delim)
                    if idx == -1:
                        safe_len = len(buf) - delim_len - 2
                        if safe_len > 0:
                            if started:
                                cur_part.write(buf[:safe_len])
                            del buf[:safe_len]
                        break
                    if started:
                        idx += 1
                    after = idx + delim_len
                    if len(buf) < after + 2:
                        # "--" 或 CRLF 恰好跨过 64 KiB 分块，等下一块再判断。
                        break
                    suffix = buf[after:after + 2]
                    if suffix not in (b"--", b"\r\n") and not suffix.startswith(b"\n"):
                        if started:
                            cur_part.write(buf[:after])
                        del buf[:after]
                        continue
                    if started:
                        cur_part.write(buf[:idx])
                        cur_part.seek(0)
                        _consume_part_bytes(cur_part.read())
                        cur_part.close()
                        cur_part = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
                    del buf[:after]
                    started = True
                    if suffix == b"--":
                        finished = True
                        break
            if remaining or not finished:
                raise IntakeError("上传未完成，未保存本批附件，请重新上传。")
        finally:
            try:
                cur_part.close()
            except Exception:
                pass

        return fields, files

    def _serve_static_with_etag(self, file_path: Path, content_type: str) -> None:
        st = file_path.stat()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm and (inm == etag or etag in [x.strip() for x in inm.split(",")]):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        content = file_path.read_bytes()
        compressible = any(
            content_type.startswith(p)
            for p in ("text/", "application/javascript", "application/json", "image/svg+xml")
        )
        use_gzip = (
            compressible
            and len(content) >= 1024
            and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        )
        if use_gzip:
            content = gzip.compress(content, compresslevel=5)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _run_workspace_api(self, handler, path: str, *args) -> None:
        try:
            if not path.startswith("/api/auth/") and path not in (
                "/api/bootstrap", "/api/settings", "/api/state-hash", "/api/access-log", "/api/demo/status"
            ):
                get_workspace_root()
            handler(path, *args)
        except IntakeWriteError as e:
            self._send_json({"error": str(e), "code": "intake_write_failed"}, status=409)
        except IntakeError as e:
            self._send_json({"error": str(e), "code": "intake_error"}, status=e.status)
        except WorkspaceUnavailable as e:
            self._send_json({"error": str(e), "code": "workspace_offline"}, status=409)
        except ReadmeConflict as e:
            self._send_json({"error": str(e), "code": "readme_conflict"}, status=409)
        except CategoryMoveError as e:
            self._send_json({"error": str(e), "code": "category_move_conflict"}, status=409)

    def _staging_action_snapshot(self, body, ws_root):
        tok = _staging_token(body.get("session_token"))
        ws_id = _workspace_id(ws_root)
        if not tok or body.get("workspace_id") != ws_id:
            self._send_json({"error": "暂存会话或工作区已变化，请重新核对"}, status=409)
            return None
        with _STAGING_LOCK:
            _prune_staging_sessions(time.time())
            entry = _STAGING_SESSIONS.get((tok, ws_id))
        if not entry or entry.get("closed"):
            self._send_json({"error": "暂存会话已关闭或尚未同步"}, status=409)
            return None
        snapshot = _staging_snapshot(tok, ws_id, ws_root, entry)
        if type(body.get("revision")) is not int or snapshot["revision"] != body["revision"] or snapshot["keys"] != body.get("keys"):
            self._send_json({"error": "暂存清单或排序已变化，请重新核对"}, status=409)
            return None
        return snapshot

    def _send_staging_zip(self, doc_ids: List[int], ws_root: Path) -> None:
        items, missing = _resolve_staging_items([{"kind": "doc", "doc_id": n} for n in doc_ids], ws_root)
        if missing:
            self._send_json({"ok": False, "error": f"存在 {len(missing)} 份失效或已移动文件，已阻止打包以防漏件",
                             "missing": missing}, status=400)
            return
        # Reuse the bounded-memory spool and chunked response used by other exports.
        entries = [(Path(it["abs_path"]), (Path(it["filename"]).name,)) for it in items]
        zip_name = f"暂存处打包_{datetime.now().strftime('%Y%m%d_%H%M')}.zip"
        self._send_zip_export(entries, zip_name)

    def _send_zip_export(self, entries, download_name: str) -> None:
        if not entries:
            self._send_json({"error": "没有可下载的文件。"}, status=409)
            return
        names = ZipNames(sanitize_filename)
        with tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024) as spooled:
            try:
                with zipfile.ZipFile(spooled, "w", zipfile.ZIP_DEFLATED) as archive:
                    for file_path, components in entries:
                        if file_path.is_symlink() or not file_path.is_file():
                            raise OSError("打包中的原件已移动或不可读")
                        archive.write(file_path, arcname=names.member(components))
            except OSError:
                self._send_json({"error": "打包失败，可能有文件被移动或正在占用。请刷新列表后重试。"}, status=409)
                return
            length = spooled.tell()
            spooled.seek(0)
            encoded_name = urllib.parse.quote(download_name, safe="")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(length))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded_name}")
            self.end_headers()
            self._copy_download_bytes(spooled, length)

    def _copy_download_bytes(self, stream, length: int) -> None:
        try:
            while length:
                chunk = stream.read(min(length, 65536))
                if not chunk:
                    self.close_connection = True
                    return
                self.wfile.write(chunk)
                length -= len(chunk)
        except OSError:
            # 断线/取消下载后不能重发头部，原文件也不受影响。
            self.close_connection = True

    def _send_media(self, file_path: Path, type_name: str, filename: str) -> None:
        try:
            stream = file_path.open("rb")
        except OSError:
            self.send_error(404, "Media Unavailable")
            return
        with stream:
            file_size = os.fstat(stream.fileno()).st_size
            # 未发布强校验器时不能确认 If-Range 仍匹配，保守回完整文件。
            range_header = "" if self.headers.get("If-Range") else self.headers.get("Range")
            try:
                span = byte_range(range_header, file_size)
            except RangeNotSatisfiable:
                self.send_response(416)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if span is not None:
                start, end = span
                try:
                    stream.seek(start)
                except OSError:
                    self.send_error(409, "Media Unavailable")
                    return
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            else:
                length = file_size
                self.send_response(200)
            self.send_header("Content-Type", type_name)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if type_name == "image/svg+xml":
                self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; style-src 'unsafe-inline'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{urllib.parse.quote(filename, safe='')}")
            self.end_headers()
            self._copy_download_bytes(stream, length)

    def _digest_response(self, result, etag: str, plain_text: bool = False) -> None:
        status = 304 if result is None else 200
        self.send_response(status)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "private, no-cache")
        self.send_header("Vary", "Cookie, X-View-Password, X-Edit-Password, X-Agent-Token")
        if result is None:
            self.end_headers()
            return
        if plain_text:
            body = (result.get("text") or "").encode("utf-8")
            content_type = "text/plain; charset=utf-8"
        else:
            body = json.dumps({**result, "etag": etag}, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            self.close_connection = True

    def _conditional_digest(self, qs, can_edit: bool, kind: str, build) -> None:
        # 同一个读快照生成校验码和摘要；使用提交修订号而不是秒级 updated_at。
        today = date.today()
        with db_conn() as conn:
            conn.execute("BEGIN")
            revision = conn.execute("SELECT generation,revision FROM workbench_state WHERE id=1").fetchone()
            key = [kind, list(revision), today.isoformat(), can_edit, qs]
            etag = 'W/"' + hashlib.sha256(json.dumps(key, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:24] + '"'
            candidates = {re.sub(r"^W/", "", item.strip())
                          for item in (self.headers.get("If-None-Match") or "").split(",")}
            result = None if "*" in candidates or etag[2:] in candidates else build(conn, today, etag)
        plain = (qs.get("format") or ["json"])[0].lower() in ("text", "plain", "md")
        self._digest_response(result, etag, plain)

    def do_GET(self) -> None:
        if not self._guard_ip():
            return
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        qs = urllib.parse.parse_qs(parsed_url.query)

        if path == gw_runtime.READY_PATH and self._is_localhost():
            state = getattr(self.server, "gw_state", {})
            self._send_json(state, status=200 if state.get("phase") == "ready" else 503)
            return

        if path.startswith("/api/"):
            self._run_workspace_api(self.handle_api_get, path, qs)
            return

        if path == "/" or path == "/index.html":
            index_file = STATIC_DIR / "index.html"
            if index_file.exists():
                self._serve_static_with_etag(index_file, "text/html; charset=utf-8")
                return

        rel_static = path.lstrip("/")
        target_static = (STATIC_DIR / rel_static).resolve()
        if _is_safe_subpath(target_static, STATIC_DIR) and target_static.is_file():
            ctype, _ = mimetypes.guess_type(str(target_static))
            self._serve_static_with_etag(target_static, ctype or "application/octet-stream")
            return

        self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        if not self._guard_ip():
            return
        parsed_url = urllib.parse.urlparse(self.path)
        if parsed_url.path.startswith("/api/"):
            try:
                self._run_workspace_api(self.handle_api_post, parsed_url.path)
            except text_editor.EditError as exc:
                self._send_json({"error": str(exc)}, status=exc.status)
        else:
            self.send_error(404, "Not Found")

    def do_PUT(self) -> None:
        if not self._guard_ip():
            return
        parsed_url = urllib.parse.urlparse(self.path)
        if parsed_url.path.startswith("/api/"):
            self._run_workspace_api(self.handle_api_put, parsed_url.path)
        else:
            self.send_error(404, "Not Found")

    def do_DELETE(self) -> None:
        if not self._guard_ip():
            return
        parsed_url = urllib.parse.urlparse(self.path)
        if parsed_url.path.startswith("/api/"):
            self._run_workspace_api(self.handle_api_delete, parsed_url.path)
        else:
            self.send_error(404, "Not Found")

    # ---------------- API GET ----------------
    def handle_api_get(self, path: str, qs: Dict[str, List[str]]) -> None:
        can_view, can_edit = self._check_auth()
        cfg = load_config()

        if path == "/api/auth/status":
            _lan_ip = get_lan_ip()
            self._send_json({
                "version": VERSION,
                "can_view": can_view,
                "can_edit": can_edit,
                "is_localhost": self._is_localhost(),
                "lan_url": f"http://{_lan_ip}:{cfg.get('port', 8090)}",
            })
            return

        if path == "/api/demo/status":
            if not can_view:
                self._send_json({"error": "需要登录"}, status=401)
                return
            sig = _demo_signatures()
            with DB_LOCK:
                with db_conn() as conn:
                    remain = {
                        "recurring": sum(
                            conn.execute("SELECT COUNT(*) FROM recurring_rules WHERE title_template = ?", (t,)).fetchone()[0]
                            for t in sig["recurring_titles"]
                        ),
                        "records": sum(
                            conn.execute("SELECT COUNT(*) FROM important_records WHERE title = ?", (t,)).fetchone()[0]
                            for t in sig["record_titles"]
                        ),
                        "archives": sum(
                            conn.execute("SELECT COUNT(*) FROM archives WHERE title = ?", (t,)).fetchone()[0]
                            for t in sig["archive_titles"]
                        ),
                        "tasks": sum(
                            conn.execute("SELECT COUNT(*) FROM tasks WHERE doc_number = ?", (n,)).fetchone()[0]
                            for n in sig["task_doc_numbers"]
                        ),
                    }
            self._send_json({
                "ok": True,
                "remain": remain,
                "total": sum(remain.values()),
                "seed_demo_done": bool(cfg.get("seed_demo_done", True)),
                "demo_data_enabled": bool(cfg.get("demo_data_enabled", False)),
            })
            return

        if path == "/api/access-log":
            if not self._is_localhost():
                self._send_json({"error": "仅本机可查看访问记录"}, status=403)
                return
            try:
                limit = int((qs.get("limit") or ["100"])[0])
            except Exception:
                limit = 100
            rows = get_access_log(limit)
            summary = {"allow": 0, "block": 0, "badpwd": 0, "denied": 0}
            for r in rows:
                summary[r["result"]] = summary.get(r["result"], 0) + 1
            self._send_json({
                "ok": True,
                "items": rows,
                "summary": summary,
                "whitelist_effective": str(cfg.get("ip_whitelist") or "").strip(),
                "my_ip": self.client_address[0],
            })
            return

        if not can_view:
            self._send_json({"error": "需要输入局域网访问密码", "need_login": True}, status=401)
            return

        if path == "/api/staging/capabilities":
            self._send_json({"ok": True, **_staging_capabilities(self._is_localhost())})
            return

        if path == "/api/local/staging":
            if not self._is_localhost():
                self._send_json({"error": "原生暂存桥接仅限本机访问"}, status=403)
                return
            req_tok = _staging_token((qs.get("session") or [""])[0])
            ws_id = (qs.get("workspace_id") or [""])[0]
            if not req_tok or not ws_id:
                self._send_json({"error": "必须提供有效的会话和工作区标识"}, status=400)
                return
            ws_root = get_workspace_root(cfg)
            if ws_id != _workspace_id(ws_root):
                self._send_json({"ok": False, "closed": True, "workspace_mismatch": True,
                                 "session_token": req_tok, "workspace_id": ws_id,
                                 "error": "工作区已切换，旧的暂存窗口不再可用"}, status=409)
                return
            with _STAGING_LOCK:
                now = time.time()
                _prune_staging_sessions(now)
                entry = _STAGING_SESSIONS.get((req_tok, ws_id), {})
                if entry and not entry.get("closed"):
                    # A busy reader keeps its own basket alive, without incrementing the CAS revision.
                    entry = dict(entry, ts=now)
                    _STAGING_SESSIONS[(req_tok, ws_id)] = entry
            self._send_json(_staging_snapshot(req_tok, ws_id, ws_root, entry))
            return

        staged_zip = re.fullmatch(r"/api/staging/zip/download/([0-9a-f]{32})", path)
        if staged_zip:
            ws_root = get_workspace_root(cfg)
            ws_id = _workspace_id(ws_root)
            with _STAGING_LOCK:
                _prune_staging_zip_tickets(time.time())
                ticket = _STAGING_ZIP_TICKETS.get(staged_zip[1])
                if ticket and ticket["workspace_id"] == ws_id and ticket["client_ip"] == self.client_address[0]:
                    _STAGING_ZIP_TICKETS.pop(staged_zip[1], None)
                else:
                    ticket = None
            if ticket is None:
                self._send_json({"error": "下载凭据失效，请回暂存处重新打包"}, status=409)
                return
            self._send_staging_zip(ticket["doc_ids"], ws_root)
            return

        m_prev_pdf = re.match(r"^/api/local/print/preview-pdf/([a-zA-Z0-9_-]+)$", path)
        if m_prev_pdf:
            if not self._is_localhost():
                self._send_json({"error": "打印预览仅限本机访问"}, status=403)
                return
            ptok = m_prev_pdf.group(1)
            try:
                ent = _print_preview(ptok, _workspace_id(get_workspace_root(cfg)))
                data = Path(ent["pdf_path"]).read_bytes()
                if "sha256:" + hashlib.sha256(data).hexdigest() != ent["pdf_sha256"]:
                    raise _PrintBlocked("preview_mismatch", "原稿 PDF 内容已变化，请重新生成。")
            except _PrintBlocked as exc:
                self._send_json(exc.payload, status=exc.status)
                return
            except OSError:
                self._send_json({"error": "无法读取预览稿，请重新生成。"}, status=404)
                return
            self.send_response(200)
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", "inline")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            with _STAGING_LOCK:
                ent["viewed"] = True
            return

        if path == "/api/local/printers":
            if not self._is_localhost():
                self._send_json({"error": "批量打印仅限本机访问"}, status=403)
                return
            self._send_json(_list_cups_printers())
            return

        if path == "/api/state-hash":
            with db_conn() as conn:
                conn.execute("BEGIN")
                revision = _state_revision(conn, cfg, can_edit)
                counts = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                          for table in ("tasks", "documents", "archives", "important_records")}
                counts["schedules"] = conn.execute(
                    "SELECT COUNT(*) FROM schedules WHERE is_deleted=0").fetchone()[0]
            self._send_json({"hash": revision, "counts": counts})
            return

        if path == "/api/bootstrap":
            if not workspace_is_available():
                local = self._is_localhost()
                self._send_json({
                    "workspace_error": "资料库未连接。写入和同步已暂停，原有记录不会被清空。",
                    "workspace_root": str(cfg.get("workspace_root") or "") if local else "",
                    "is_localhost": local,
                })
                return
            # v3.4.1 性能优化：WAL 读并发不抢写锁；默认只下发关联附件与置顶文件，4000+ 历史公文库改走 /api/docs 服务端分页
            include_all_docs = (qs.get("include_all_docs") or [""])[0] == "1"
            compact = not include_all_docs and (qs.get("compact") or [""])[0] == "1"
            file_index = None
            with _SYNC_STATE_LOCK:
                sync_stats = dict(_LAST_SYNC_STATS)
            categories = list_physical_categories(scope="task")
            archive_categories = list_physical_categories(scope="archive")
            record_categories = list_physical_categories(scope="record")
            ws_root = get_workspace_root(cfg)

            with db_conn() as conn:
                conn.execute("BEGIN")
                revision = _state_revision(conn, cfg, can_edit, (categories, archive_categories, record_categories))
                search_mode = "fts5" if _has_fts(conn) else "literal"
                if compact:
                    tasks, file_index = _workbench_index(conn)
                    # 存档与重要事项的附件同样只传一份；媒体及标签由资料卡片使用。
                    doc_rows = conn.execute(
                        "SELECT id,task_id,archive_id,record_id,filename,rel_path,category,doc_role,"
                        "sub_folder,file_type,file_size,mtime,tags_json,is_starred,is_pinned,created_at,updated_at "
                        "FROM documents WHERE (task_id IS NULL AND is_pinned=1) "
                        "OR archive_id IS NOT NULL OR record_id IS NOT NULL ORDER BY is_starred DESC,id DESC")
                elif include_all_docs:
                    doc_rows = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents ORDER BY is_starred DESC, id DESC").fetchall()
                else:
                    doc_rows = conn.execute(
                        f"SELECT {DOC_LIGHT_COLS} FROM documents "
                        "WHERE task_id IS NOT NULL OR archive_id IS NOT NULL OR record_id IS NOT NULL OR is_pinned = 1 "
                        "ORDER BY is_starred DESC, id DESC"
                    ).fetchall()
                docs = [serialize_doc_light(r, ws_root=ws_root) for r in doc_rows]
                docs_total = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
                cat_cnt_rows = conn.execute("SELECT category, COUNT(*) AS cnt FROM documents GROUP BY category").fetchall()
                docs_category_counts = {str(cr["category"] or ""): int(cr["cnt"]) for cr in cat_cnt_rows}
                docs_by_task: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
                docs_by_archive: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
                docs_by_record: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
                if not compact:
                    for _d in docs:
                        if _d.get("task_id"):
                            docs_by_task[int(_d["task_id"])].append(_d)
                        if _d.get("archive_id"):
                            docs_by_archive[int(_d["archive_id"])].append(_d)
                        if _d.get("record_id"):
                            docs_by_record[int(_d["record_id"])].append(_d)

                    rows = conn.execute("SELECT * FROM tasks ORDER BY is_pinned DESC, id DESC").fetchall()
                    tasks = [
                        serialize_task(conn, r, include_refs=False, preloaded_docs=docs, ws_root=ws_root, docs_by_task=docs_by_task)
                        for r in rows
                    ]

                def task_sort_key(t: Dict[str, Any]):
                    status_order = {"in_progress": 0, "pending": 1, "archived": 2}.get(t["status"], 1)
                    pinned_order = 0 if t["is_pinned"] else 1
                    if t["status"] == "archived":
                        comp_ts = t.get("completed_at") or t.get("updated_at") or ""
                        return (status_order, pinned_order, 0, -int(t["id"]), comp_ts)
                    days_left = t["deadline_info"]["days_left"]
                    prio_order = {"紧急": 0, "重要": 1, "普通": 2}.get(t.get("priority", "普通"), 2)
                    return (status_order, pinned_order, days_left, prio_order, -int(t["id"]))

                tasks.sort(key=task_sort_key)

                arch_fields = ("id,title,archive_date,category,tags_json,is_pinned,folder_rel_path,is_quick,"
                               "linked_task_id,linked_record_id,created_at,updated_at,substr(notes_md,1,120) AS excerpt"
                               if compact else "*")
                arch_rows = conn.execute(f"SELECT {arch_fields} FROM archives ORDER BY is_pinned DESC, archive_date DESC, id DESC").fetchall()
                archives = [serialize_archive(conn, ar, preloaded_docs=docs, ws_root=ws_root, docs_by_archive=docs_by_archive) for ar in arch_rows]

                rec_fields = ("id,title,category,tags_json,primary_doc_id,is_pinned,sort_order,folder_rel_path,"
                              "created_at,updated_at,archive_date,linked_task_id,substr(content_md,1,120) AS excerpt"
                              if compact else "*")
                imp_rows = conn.execute(f"SELECT {rec_fields} FROM important_records ORDER BY is_pinned DESC, sort_order ASC, id DESC").fetchall()
                important_records = [serialize_record(conn, ir, preloaded_docs=docs, ws_root=ws_root, include_structured_preview=False, docs_by_record=docs_by_record) for ir in imp_rows]

                rec_rows = conn.execute("SELECT * FROM recurring_rules ORDER BY id ASC").fetchall()
                recurring_rules = []
                for rr in rec_rows:
                    r_dict = dict(rr)
                    r_dict["checklist"] = json.loads(r_dict.pop("checklist_json", "[]") or "[]")
                    r_dict["enabled"] = bool(r_dict.get("enabled", 1))
                    pkey, is_due, next_dl = compute_current_period_key(r_dict["freq_type"], r_dict["freq_value"])
                    r_dict["current_period"] = pkey
                    r_dict["next_deadline"] = _recurring_deadline(next_dl, r_dict.get("deadline_offset_days"))
                    r_dict["periods"] = reports.next_periods(r_dict, compute_current_period_key, date.today())
                    for period in r_dict["periods"]:
                        spawned = conn.execute("SELECT task_id FROM recurring_spawns WHERE rule_id=? AND period=?",
                                               (rr["id"], period["period"])).fetchone()
                        period["task_id"] = spawned["task_id"] if spawned else None
                        period["created"] = bool(spawned or period["period"] == rr["last_spawned_period"])
                    recurring_rules.append(r_dict)

                # 不在读事务中调用 executescript 初始化项，否则会切断同一份快照。
                _mconn = conn
                mem_summary = {
                    "revision": get_memory_revision(conn),
                    "pending_count": conn.execute(
                        "SELECT COUNT(*) FROM agent_memories WHERE review_status='pending_review'").fetchone()[0],
                }
                rh_profiles = get_redhead_profiles(_mconn, ensure_tables=False)
                schedules_list = schedule_overview(_mconn, include_private=can_edit)
            lan_ip_cached = get_lan_ip()
            is_local = self._is_localhost()
            self._send_json({
                "version": VERSION,
                "state_hash": revision,
                "quick_archive_supported": True,
                "task_file_index": file_index,
                "task_page_size": _TASK_PAGE_SIZE,
                "search_mode": search_mode,
                "can_view": can_view,
                "can_edit": can_edit,
                "is_localhost": is_local,
                "lan_url": f"http://{lan_ip_cached}:{cfg.get('port', 8090)}",
                "workspace_root": str(ws_root) if can_edit else "",
                "workspace_id": _workspace_id(ws_root),
                "default_org_name": cfg.get("default_org_name", "县应急管理局"),
                "lan_notice": cfg.get("lan_notice", ""),
                "ai_configured": bool(cfg.get("ai_api_base")),
                "ai_model": cfg.get("ai_model", "deepseek-chat") if can_edit else "",
                "ai_api_base": cfg.get("ai_api_base", "") if can_edit else "",
                "xkl_gw_cli": cfg.get("xkl_gw_cli", "") if is_local else "",
                "agent_token": cfg.get("agent_token", "") if is_local else "",
                "agent_script": str(BASE_DIR / "wb.py") if is_local else "",
                "prefix_archived_folder": bool(cfg.get("prefix_archived_folder", False)),
                "ip_whitelist": cfg.get("ip_whitelist", "") if can_edit else "",
                "my_lan_ip": lan_ip_cached,
                "categories": categories,
                "default_categories": {"task": [], "archive": [], "record": []},
                "legacy_shelf_categories": DEFAULT_ARCHIVE_CATEGORIES + DEFAULT_RECORD_CATEGORIES,
                "archive_categories": archive_categories,
                "record_categories": record_categories,
                "tasks": tasks,
                "documents": docs,
                "documents_total": docs_total,
                "documents_category_counts": docs_category_counts,
                "archives": archives,
                "important_records": important_records,
                "recurring_rules": recurring_rules,
                "schedules": schedules_list,
                "memory_revision": mem_summary.get("revision", 1),
                "memory_pending_count": mem_summary.get("pending_count", 0),
                "redhead_profiles": rh_profiles,
                "sync_stats": sync_stats,
            })
            return

        if path == "/api/tasks":
            if qs.get("view") == ["agent"]:
                try:
                    with db_conn() as conn:
                        conn.execute("BEGIN")
                        result = agent_task_page(conn, (qs.get("status") or [""])[0],
                                                 (qs.get("category") or [""])[0],
                                                 (qs.get("page") or ["1"])[0], (qs.get("limit") or ["15"])[0])
                    self._send_json(result)
                except ValueError:
                    self._send_json({"error": "页码和条数需为正整数"}, status=400)
                return
            if (qs.get("view") or [""])[0] == "workbench":
                raw_ids = (qs.get("ids") or [""])[0].split(",")
                if (len(raw_ids) > _TASK_PAGE_SIZE or
                        any(not re.fullmatch(r"[1-9][0-9]{0,17}", v) for v in raw_ids)):
                    self._send_json({"error": f"请一次指定 1 至 {_TASK_PAGE_SIZE} 个有效事项编号"}, status=400)
                    return
                ids = list(dict.fromkeys(int(v) for v in raw_ids))
                with db_conn() as conn:
                    conn.execute("BEGIN")
                    rows = _workbench_details(conn, ids, get_workspace_root(cfg))
                self._send_json({"tasks": rows})
                return
            status_filter = (qs.get("status") or [""])[0]
            cat_filter = (qs.get("category") or [""])[0]
            ws_root = get_workspace_root(cfg)
            with DB_LOCK:
                with db_conn() as conn:
                    doc_rows = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents ORDER BY is_starred DESC, id DESC").fetchall()
                    docs = [serialize_doc_light(r, ws_root=ws_root) for r in doc_rows]
                    docs_by_task: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
                    for _d in docs:
                        if _d.get("task_id"):
                            docs_by_task[int(_d["task_id"])].append(_d)
                    rows = conn.execute("SELECT * FROM tasks ORDER BY is_pinned DESC, id DESC").fetchall()
                    tasks = [
                        serialize_task(conn, r, include_refs=False, preloaded_docs=docs, ws_root=ws_root, docs_by_task=docs_by_task)
                        for r in rows
                        if (not status_filter or r["status"] == status_filter)
                        and (not cat_filter or r["category"] == cat_filter)
                    ]
            self._send_json({"tasks": tasks})
            return

        m_task_refs = re.match(r"^/api/tasks/(\d+)/references$", path)
        if m_task_refs:
            task_id = int(m_task_refs.group(1))
            query = (qs.get("q") or [""])[0].strip()
            if len(query) > 256:
                self._send_json({"error": "查找旧稿的关键词请控制在 256 字以内"}, status=400)
                return
            # 与全库检索一样，在同一读快照中筛选、打分，不占用应用写锁。
            with db_conn() as conn:
                conn.execute("BEGIN")
                t_row = conn.execute("SELECT id,title,summary,category FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not t_row:
                    self._send_json({"error": "事项不存在"}, status=404)
                    return
                refs = _task_references(conn, t_row, query)
            self._send_json({"ok": True, "task_id": task_id, "reference_docs": refs})
            return

        m_task_detail = re.match(r"^/api/tasks/(\d+)$", path)
        if m_task_detail:
            task_id = int(m_task_detail.group(1))
            ws_root = get_workspace_root(cfg)
            with DB_LOCK:
                with db_conn() as conn:
                    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if not row:
                        self._send_json({"error": "事项不存在"}, status=404)
                        return
                    t_obj = serialize_task(conn, row, include_refs=False, ws_root=ws_root)
            self._send_json({"ok": True, "task": t_obj})
            return

        if path == "/api/archives":
            cat_filter = (qs.get("category") or [""])[0]
            q_filter = (qs.get("q") or [""])[0].strip().lower()
            ws_root = get_workspace_root(cfg)
            with db_conn() as conn:
                conn.execute("BEGIN")
                doc_rows = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE archive_id IS NOT NULL ORDER BY id ASC").fetchall()
                docs = [serialize_doc_light(r, ws_root=ws_root) for r in doc_rows]
                docs_by_archive: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
                for _d in docs:
                    if _d.get("archive_id"):
                        docs_by_archive[int(_d["archive_id"])].append(_d)
                rows = conn.execute("SELECT * FROM archives ORDER BY is_pinned DESC, archive_date DESC, id DESC").fetchall()
                archives = []
                for r in rows:
                    if cat_filter and r["category"] != cat_filter:
                        continue
                    a_obj = serialize_archive(conn, r, preloaded_docs=docs, ws_root=ws_root, docs_by_archive=docs_by_archive)
                    if q_filter:
                        hay = f"{a_obj['title']} {a_obj['archive_date']} {a_obj['category']} {a_obj['notes_md']} {' '.join(a_obj['tags'])} {' '.join(f['filename'] for f in a_obj['files'])}".lower()
                        if q_filter not in hay:
                            continue
                    archives.append(a_obj)
            self._send_json({"ok": True, "archives": archives, "categories": list_physical_categories(scope="archive")})
            return

        m_arch_detail = re.match(r"^/api/archives/(\d+)$", path)
        if m_arch_detail:
            aid = int(m_arch_detail.group(1))
            ws_root = get_workspace_root(cfg)
            with db_conn() as conn:
                conn.execute("BEGIN")
                row = conn.execute("SELECT * FROM archives WHERE id = ?", (aid,)).fetchone()
                if not row:
                    self._send_json({"error": "资料存档包不存在"}, status=404)
                    return
                a_obj = serialize_archive(conn, row, ws_root=ws_root)
            self._send_json({"ok": True, "archive": a_obj})
            return

        if path == "/api/records" and qs.get("ids_only") == ["1"]:
            term = (qs.get("q") or [""])[0].strip().lower()
            try:
                before = int((qs.get("before") or ["0"])[0])
            except ValueError:
                self._send_json({"error": "记录页码无效"}, status=400)
                return
            with db_conn() as conn:
                ids = [r[0] for r in conn.execute(
                    "SELECT id FROM important_records WHERE (?=0 OR id<?) "
                    "AND instr(lower(content_md),?)>0 ORDER BY id DESC LIMIT 201", (before, before, term))]
            self._send_json({"ids": ids[:200], "next": ids[199] if len(ids) > 200 else None})
            return
        if path == "/api/records":
            cat_filter = (qs.get("category") or [""])[0]
            q_filter = (qs.get("q") or [""])[0].strip().lower()
            ws_root = get_workspace_root(cfg)
            with db_conn() as conn:
                conn.execute("BEGIN")
                doc_rows = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE record_id IS NOT NULL ORDER BY id ASC").fetchall()
                docs = [serialize_doc_light(r, ws_root=ws_root) for r in doc_rows]
                docs_by_record: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
                for _d in docs:
                    if _d.get("record_id"):
                        docs_by_record[int(_d["record_id"])].append(_d)
                rows = conn.execute("SELECT * FROM important_records ORDER BY is_pinned DESC, sort_order ASC, id DESC").fetchall()
                records = []
                for r in rows:
                    if cat_filter and r["category"] != cat_filter:
                        continue
                    r_obj = serialize_record(conn, r, preloaded_docs=docs, ws_root=ws_root, include_structured_preview=False, docs_by_record=docs_by_record)
                    if q_filter:
                        hay = f"{r_obj['title']} {r_obj['category']} {r_obj['content_md']} {' '.join(r_obj['tags'])} {' '.join(f['filename'] for f in r_obj['files'])}".lower()
                        if q_filter not in hay:
                            continue
                    records.append(r_obj)
            self._send_json({"ok": True, "important_records": records, "categories": list_physical_categories(scope="record")})
            return

        m_rec_detail = re.match(r"^/api/records/(\d+)$", path)
        if m_rec_detail:
            rid = int(m_rec_detail.group(1))
            ws_root = get_workspace_root(cfg)
            with db_conn() as conn:
                conn.execute("BEGIN")
                row = conn.execute("SELECT * FROM important_records WHERE id = ?", (rid,)).fetchone()
                if not row:
                    self._send_json({"error": "重要事项记录不存在"}, status=404)
                    return
                r_obj = serialize_record(conn, row, ws_root=ws_root,
                                         include_structured_preview=qs.get("light") != ["1"])
            self._send_json({"ok": True, "record": r_obj})
            return

        if path == "/api/docs":
            cat_filter = (qs.get("category") or [""])[0]
            role_filter = (qs.get("doc_role") or [""])[0]
            starred_only = (qs.get("starred") or [""])[0] == "1"
            q_filter = (qs.get("q") or [""])[0].strip()
            page_raw = (qs.get("page") or [""])[0].strip()
            page_size_raw = (qs.get("page_size") or ["30"])[0].strip()
            ws_root = get_workspace_root(cfg)

            where_clauses = ["1=1"]
            params: List[Any] = []
            if cat_filter:
                where_clauses.append("category = ?")
                params.append(cat_filter)
            if role_filter == "starred" or starred_only:
                where_clauses.append("is_starred = 1")
            elif role_filter == "reported":
                # Old Kylin SQLite builds may have no JSON1 extension.
                where_clauses.append("is_reported(task_id,id,content_hash)=1")
            elif role_filter == "shelf":
                where_clauses.append("(archive_id IS NOT NULL OR record_id IS NOT NULL OR doc_role IN ('archive','record'))")
            elif role_filter:
                where_clauses.append("doc_role = ?")
                params.append(role_filter)
            if q_filter:
                for kw in [k for k in re.split(r"\s+", q_filter) if k]:
                    where_clauses.append("""(filename LIKE ? OR tags_json LIKE ? OR category LIKE ?
                        OR task_id IN (SELECT id FROM tasks WHERE title LIKE ? OR doc_number LIKE ? OR issuing_org LIKE ?)
                        OR archive_id IN (SELECT id FROM archives WHERE title LIKE ?)
                        OR record_id IN (SELECT id FROM important_records WHERE title LIKE ?))""")
                    params.extend([f"%{kw}%"] * 8)
            where_sql = " AND ".join(where_clauses)

            with db_conn() as conn:
                if role_filter == "reported":
                    reported = {(row["id"], r["id"], r["content_hash"]) for row in conn.execute(
                        "SELECT id,followup_json FROM tasks WHERE followup_json<>''")
                        for r in reports.followup(dict(row))["receipts"] if not r.get("voided")}
                    conn.create_function("is_reported", 3, lambda tid, did, sig: int((tid, did, sig) in reported))
                total_all = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
                cat_cnt_rows = conn.execute("SELECT category, COUNT(*) AS cnt FROM documents GROUP BY category").fetchall()
                category_counts = {str(cr["category"] or ""): int(cr["cnt"]) for cr in cat_cnt_rows}
                total_filtered = int(conn.execute(f"SELECT COUNT(*) FROM documents WHERE {where_sql}", params).fetchone()[0])

                if page_raw:
                    try:
                        page_num = max(1, int(page_raw))
                    except ValueError:
                        page_num = 1
                    try:
                        page_size = max(1, min(200, int(page_size_raw)))
                    except ValueError:
                        page_size = 30
                    total_pages = max(1, (total_filtered + page_size - 1) // page_size)
                    if page_num > total_pages:
                        page_num = total_pages
                    offset = (page_num - 1) * page_size
                    rows = conn.execute(
                        f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE {where_sql} ORDER BY is_starred DESC, id DESC LIMIT ? OFFSET ?",
                        params + [page_size, offset],
                    ).fetchall()
                    docs = [serialize_doc_light(r, ws_root=ws_root) for r in rows]
                    for d in docs:
                        preview = (d["content_preview"] or "").strip()
                        d["text_state"] = _document_text_state(preview)
                    for owner, table in (("task_id", "tasks"), ("record_id", "important_records"), ("archive_id", "archives")):
                        ids = list({d[owner] for d in docs if d.get(owner)})
                        if not ids:
                            continue
                        fields = "id,title,followup_json" if table == "tasks" else "id,title"
                        lookup = {r["id"]:dict(r) for r in conn.execute(
                            f"SELECT {fields} FROM {table} WHERE id IN (" + ",".join("?" for _ in ids) + ")", ids)}
                        for d in docs:
                            parent = lookup.get(d.get(owner))
                            if parent:
                                d["owner_title"] = parent["title"]
                                if table == "tasks":
                                    versions = [r["content_hash"] for r in reports.followup(parent)["receipts"]
                                                if r["id"] == d["id"] and not r.get("voided")]
                                    d["reported"] = bool(d["content_hash"] and d["content_hash"] in versions)
                                    d["reported_previous"] = bool(versions and not d["reported"])
                    self._send_json({
                        "documents": docs,
                        "total": total_filtered,
                        "total_all": total_all,
                        "page": page_num,
                        "page_size": page_size,
                        "total_pages": total_pages,
                        "category_counts": category_counts,
                    })
                else:
                    rows = conn.execute(
                        f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE {where_sql} ORDER BY is_starred DESC, id DESC",
                        params,
                    ).fetchall()
                    docs = [serialize_doc_light(r, ws_root=ws_root) for r in rows]
                    self._send_json({
                        "documents": docs,
                        "total": total_filtered,
                        "total_all": total_all,
                        "category_counts": category_counts,
                    })
            return

        if path == "/api/recurring":
            with DB_LOCK:
                with db_conn() as conn:
                    rec_rows = conn.execute("SELECT * FROM recurring_rules ORDER BY id ASC").fetchall()
                    rules = []
                    for rr in rec_rows:
                        d = dict(rr)
                        d["checklist"] = json.loads(d.pop("checklist_json", "[]") or "[]")
                        d["enabled"] = bool(d.get("enabled", 1))
                        rules.append(d)
            self._send_json({"recurring_rules": rules})
            return

        m_prev = re.match(r"^/api/docs/(\d+)/(preview|edit-source)$", path)
        if m_prev:
            doc_id = int(m_prev.group(1))
            for_edit = m_prev.group(2) == "edit-source"
            if for_edit and not can_edit:
                self._send_json({"error": "需要编辑权限"}, status=403)
                return
            ws_root = get_workspace_root(cfg)
            with DB_LOCK:
                with db_conn() as conn:
                    row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if not row:
                self._send_json({"error": "文件不存在"}, status=404)
                return
            file_path = ws_root / row["rel_path"]
            if not _is_safe_subpath(file_path, ws_root):
                self._send_json({"error": "非法路径"}, status=403)
                return
            d = serialize_doc_light(row, ws_root=ws_root)
            d["is_editable_text"] = False
            if for_edit or (can_edit and file_path.suffix.lower() in text_editor.TEXT_EXTENSIONS):
                try:
                    source = text_editor.read(file_path)
                except text_editor.EditError as exc:
                    if for_edit:
                        self._send_json({"error": str(exc)}, status=exc.status)
                        return
                    d["edit_block_reason"] = str(exc)
                else:
                    if for_edit:
                        self._send_json({"id": doc_id, "content": source.content,
                                         **source.metadata(ws_root, doc_id)})
                        return
                    d["is_editable_text"] = True
            d["extracted_text"] = row["extracted_text"] or ""
            d["structured_preview"] = extract_structured_preview(file_path, doc_id=doc_id)
            self._send_json({"document": d})
            return

        m_media = re.match(r"^/api/media/(\d+)$", path)
        if m_media:
            doc_id = int(m_media.group(1))
            with DB_LOCK:
                with db_conn() as conn:
                    row = conn.execute("SELECT filename, rel_path FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if not row:
                self.send_error(404, "Media Not Found")
                return
            ws_root = get_workspace_root(cfg)
            file_path = ws_root / row["rel_path"]
            if not _is_safe_subpath(file_path, ws_root) or not file_path.is_file():
                self.send_error(404, "Physical File Not Found")
                return

            ctype, _ = mimetypes.guess_type(str(file_path))
            if not ctype:
                ext = file_path.suffix.lower()
                ctype = {
                    ".mp3": "audio/mpeg",
                    ".m4a": "audio/mp4",
                    ".wav": "audio/wav",
                    ".ogg": "audio/ogg",
                    ".aac": "audio/aac",
                    ".flac": "audio/flac",
                    ".mp4": "video/mp4",
                    ".webm": "video/webm",
                    ".pdf": "application/pdf",
                    ".svg": "image/svg+xml",
                    ".webp": "image/webp",
                }.get(ext, "application/octet-stream")

            self._send_media(file_path, ctype, row["filename"])
            return

        m_dl = re.match(r"^/api/docs/(\d+)/download$", path)
        if m_dl:
            doc_id = int(m_dl.group(1))
            with DB_LOCK:
                with db_conn() as conn:
                    row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if not row:
                self.send_error(404, "File Not Found")
                return
            ws_root = get_workspace_root(cfg)
            file_path = ws_root / row["rel_path"]
            if not _is_safe_subpath(file_path, ws_root) or not file_path.is_file():
                self.send_error(404, "Physical File Not Found")
                return
            fsize = file_path.stat().st_size
            ctype, _ = mimetypes.guess_type(str(file_path))
            encoded_name = urllib.parse.quote(row["filename"])
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(fsize))
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{encoded_name}\"; filename*=UTF-8''{encoded_name}",
            )
            self.end_headers()
            with open(file_path, "rb") as f:
                while True:
                    buf_blk = f.read(65536)
                    if not buf_blk:
                        break
                    self.wfile.write(buf_blk)
            return

        if path == "/api/docs/batch-zip":
            ids_raw = (qs.get("ids") or [""])[0]
            fields = [x.strip() for x in ids_raw.split(",") if x.strip()]
            if not fields or any(not re.fullmatch(r"[0-9]{1,19}", x) or int(x) > 9223372036854775807 for x in fields):
                self._send_json({"error": "请选择有效的文件后重试。"}, status=400)
                return
            doc_ids = list(dict.fromkeys(map(int, fields)))
            ws_root = get_workspace_root(cfg)
            by_id = {}
            with db_conn() as conn:
                for batch in _id_batches(conn, doc_ids):
                    placeholders = ",".join("?" * len(batch))
                    rows = conn.execute(
                        f"SELECT id, filename, rel_path, category FROM documents WHERE id IN ({placeholders})", batch
                    )
                    by_id.update((r["id"], r) for r in rows)
            entries = []
            for doc_id in doc_ids:
                row = by_id.get(doc_id)
                fp = ws_root / row["rel_path"] if row else None
                if fp is None or fp.is_symlink() or not _is_safe_subpath(fp, ws_root) or not fp.is_file():
                    self._send_json({"error": "部分所选文件已移动、删除或不可读取；未生成不完整的压缩包。请刷新后重试。"}, status=409)
                    return
                entries.append((fp, (row["category"] or "未分类", row["filename"])))
            self._send_zip_export(entries, f"公文与材料批量打包_{datetime.now().strftime('%Y%m%d_%H%M')}.zip")
            return

        m_folder_zip = re.match(r"^/api/(tasks|archives|records)/(\d+)/zip$", path)
        if m_folder_zip:
            table, item_id = m_folder_zip.groups()
            if table == "records":
                table = "important_records"
            with db_conn() as conn:
                row = conn.execute(f"SELECT title, folder_rel_path FROM {table} WHERE id=?", (int(item_id),)).fetchone()
            if not row:
                self.send_error(404, "Folder Not Found")
                return
            ws_root = get_workspace_root(cfg)
            folder_path = ws_root / row["folder_rel_path"]
            if not row["folder_rel_path"] or folder_path.is_symlink() or not _is_safe_subpath(folder_path, ws_root):
                self.send_error(403, "Forbidden Path")
                return
            if not folder_path.is_dir():
                self._send_json({"error": "原资料目录不可用，请先恢复资料目录连接。"}, status=409)
                return
            entries = []
            try:
                def onerror(error):
                    raise error
                for parent, dirs, files in os.walk(folder_path, onerror=onerror, followlinks=False):
                    dirs[:] = sorted(n for n in dirs if not (Path(parent) / n).is_symlink())
                    for name in sorted(files):
                        if name == ".gitkeep" or name.startswith(("~$", ".gw-text-")):
                            continue
                        f = Path(parent) / name
                        if not f.is_symlink() and f.is_file() and _is_safe_subpath(f, folder_path):
                            entries.append((f, f.relative_to(folder_path).parts))
            except OSError:
                self._send_json({"error": "无法完整读取资料目录，请检查权限后重试。"}, status=409)
                return
            # GET 下载只打包实际原件；不生成、不改写说明，不更新数据库。
            suffix = "全套公文与材料" if table == "tasks" else "资料存档包"
            self._send_zip_export(entries, f"{row['title']}_{suffix}.zip")
            return

        if path == "/api/agent/context":
            if not can_edit:
                self._send_json({"error": "需要编辑权限才能读取 Agent 上下文"}, status=403)
                return
            try:
                with db_conn() as conn:
                    conn.execute("BEGIN")
                    result = workbench_agent.context(
                        conn, (qs.get("target") or [""])[0], (qs.get("scene") or ["read"])[0],
                        (qs.get("query") or [""])[0], (qs.get("since_key") or [""])[0])
                self._send_json(result)
            except (ValueError, LookupError) as err:
                self._send_json({"error": str(err)}, status=404 if isinstance(err, LookupError) else 400)
            return

        if path == "/api/lookup":
            with db_conn() as conn:
                conn.execute("BEGIN")
                try:
                    hits = workbench_lookup.lookup(conn, (qs.get("q") or [""])[0],
                                                   (qs.get("scope") or ["shelf"])[0])
                except ValueError as e:
                    self._send_json({"error": str(e)}, status=400)
                    return
            self._send_json({"ok": True, "hits": hits})
            return

        if path == "/api/search":
            q = (qs.get("q") or [""])[0]
            scope = (qs.get("scope") or ["full"])[0]
            cat = (qs.get("category") or [""])[0]
            role = (qs.get("doc_role") or [""])[0]
            try:
                limit_val = int((qs.get("limit") or ["200"])[0])
            except Exception:
                limit_val = 200
            compact = (qs.get("compact") or [""])[0] == "1"
            tasks, docs, archives, records = execute_search(
                q, scope=scope, category=cat, doc_role=role, limit=limit_val, compact=compact)
            with db_conn() as _sconn:
                matched_schedules = list_schedules(
                    _sconn,
                    query=q,
                    title_only=(scope == "title"),
                    include_private=can_edit,
                    limit=min(limit_val, 80),
                )
            self._send_json({
                "query": q,
                "scope": scope,
                "tasks": tasks,
                "documents": docs,
                "archives": archives,
                "important_records": records,
                "schedules": matched_schedules,
            })
            return

        if path == "/api/export/ledger":
            fmt = (qs.get("format") or ["csv"])[0].lower()
            status_filter = (qs.get("status") or [""])[0]
            cat_filter = (qs.get("category") or [""])[0]
            ws_root = get_workspace_root(cfg)
            with db_conn() as conn:
                conn.execute("BEGIN")
                doc_rows = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents ORDER BY id ASC").fetchall()
                docs = [serialize_doc_light(r, ws_root=ws_root) for r in doc_rows]
                docs_by_task: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
                for _d in docs:
                    if _d.get("task_id"):
                        docs_by_task[int(_d["task_id"])].append(_d)
                rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC").fetchall()
                tasks = [
                    serialize_task(conn, r, include_refs=False, preloaded_docs=docs, ws_root=ws_root, docs_by_task=docs_by_task)
                    for r in rows
                    if (not status_filter or r["status"] == status_filter)
                    and (not cat_filter or r["category"] == cat_filter)
                ]

            status_cn = {"pending": "待办", "in_progress": "进行中", "archived": "已完成(归档)"}
            if fmt == "md":
                lines = [
                    f"# 办文与工作台账汇总（导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}）",
                    "",
                    "| 序号 | 状态 | 来源渠道 | 发文字号/单位 | 事项名称 | 截止日期 | 核心工作要求 | 最新进展 | 产出材料清单 |",
                    "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
                ]
                def _md_cell(val: Any, max_len: int = 0) -> str:
                    s = re.sub(r"\s+", " ", str(val or "")).replace("|", "｜").strip()
                    return s[:max_len] if (max_len and len(s) > max_len) else s

                for i, t in enumerate(tasks, 1):
                    latest_prog = t["progress_logs"][0]["text"] if t["progress_logs"] else "暂无"
                    draft_names = "、".join(d["filename"] for d in t["drafted_files"]) or "无"
                    org_num = " ".join(x for x in [t.get("issuing_org"), t.get("doc_number")] if x) or "-"
                    lines.append(
                        f"| {i} | {_md_cell(status_cn.get(t['status'], t['status']))} | {_md_cell(t['source_channel'])} | "
                        f"{_md_cell(org_num)} | {_md_cell(t['title'])} | {_md_cell((t.get('deadline') or '常态') + ' ' + (t.get('deadline_time') or ''))} | "
                        f"{_md_cell(t.get('summary') or '', 60)} | {_md_cell(latest_prog, 80)} | {_md_cell(draft_names)} |"
                    )
                md_bytes = ("\n".join(lines) + "\n").encode("utf-8")
                fname = urllib.parse.quote(f"办文与工作台账_{datetime.now().strftime('%Y%m%d')}.md")
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(md_bytes)))
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{fname}")
                self.end_headers()
                self.wfile.write(md_bytes)
                return
            else:
                out = io.StringIO()
                writer = csv.writer(out)
                writer.writerow([
                    "序号", "状态", "所属分类", "来源渠道", "来文单位", "发文字号",
                    "事项名称", "优先级", "截止日期", "办结归档时间", "核心要求摘要", "待办清单完成情况",
                    "进展记录", "来文原件", "我撰写的材料", "本地文件夹路径", "创建时间",
                    "收文日期", "截止时刻", "待收单位", "有效报送回执",
                ])
                for i, t in enumerate(tasks, 1):
                    chk_str = "；".join(
                        f"[{'√' if c.get('done') else ' '}] {c.get('text', '')}"
                        for c in t["checklist"]
                    )
                    prog_str = "；".join(
                        f"({p.get('time', '')}) {p.get('text', '')}"
                        for p in t["progress_logs"]
                    )
                    inc_str = "、".join(d["filename"] for d in t["incoming_files"])
                    drf_str = "、".join(d["filename"] for d in t["drafted_files"])
                    writer.writerow([
                        i,
                        status_cn.get(t["status"], t["status"]),
                        t.get("category", ""),
                        t.get("source_channel", ""),
                        t.get("issuing_org", ""),
                        t.get("doc_number", ""),
                        t.get("title", ""),
                        t.get("priority", ""),
                        t.get("deadline", ""),
                        t.get("completed_at", ""),
                        t.get("summary", ""),
                        chk_str,
                        prog_str,
                        inc_str,
                        drf_str,
                        t.get("folder_rel_path", ""),
                        t.get("created_at", ""),
                        t.get("received_date", ""),
                        t.get("deadline_time", ""),
                        "、".join(u["name"] for u in t["tracking"]["units"] if not u["received"]),
                        "；".join(r["date"] + " " + r["filename"] + " " + r["note"]
                                 for r in t["tracking"]["receipts"] if not r.get("voided")),
                    ])
                csv_bytes = out.getvalue().encode("utf-8-sig")
                fname = urllib.parse.quote(f"办文与工作台账_{datetime.now().strftime('%Y%m%d')}.csv")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8-sig")
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{fname}")
                self.end_headers()
                self.wfile.write(csv_bytes)
                return

        # v3.3.5: 移动端低成本待办摘要导出（零扫盘、严格只读、强 ETag 304 缓存）
        if path in ("/api/tasks/digest", "/api/export/mobile-digest"):
            def take(k, default):
                return (qs.get(k) or [default])[0]
            def bounded(k, default):
                raw = take(k, "")
                return int(raw) if re.fullmatch(r"[0-9]{1,6}", raw) else default
            self._conditional_digest(qs, can_edit, "tasks", lambda conn, today, tag: build_tasks_digest(
                conn, preset=take("preset", "all"), ids=take("ids", ""), category=take("category", ""),
                due=take("due", ""), status=take("status", "active"), priority=take("priority", ""),
                query=take("query", ""), template=take("template", "mobile"), limit=bounded("limit", 15),
                max_chars=bounded("max_chars", 1500), today=today, cache_tag=tag,
                include_done_today=take("include_done_today", "0") in ("1", "true", "yes"),
            ))
            return

        if path == "/api/schedules/digest":
            rng = (qs.get("range") or ["upcoming"])[0]
            inc_weak = (qs.get("include_weak") or ["1"])[0] not in ("0", "false", "no")
            raw = (qs.get("max_chars") or ["1500"])[0]
            max_chars = int(raw) if re.fullmatch(r"[0-9]{1,6}", raw) else 1500
            self._conditional_digest(qs, can_edit, "schedules", lambda conn, today, tag: build_schedule_digest(
                conn, range_mode=rng, include_weak=inc_weak, include_private=can_edit, max_chars=max_chars, today=today, cache_tag=tag,
            ))
            return

        sch_detail = re.fullmatch(r"/api/schedules/(\d+)", path)
        if sch_detail:
            with DB_LOCK, db_conn() as conn:
                item = get_schedule(conn, int(sch_detail.group(1)))
            if not item or item["is_deleted"] or (item["is_private"] and not can_edit):
                self._send_json({"error": "日程不存在或不可见"}, status=404)
                return
            self._send_json({"ok": True, "schedule": item})
            return

        if path == "/api/schedules":
            tid_raw = (qs.get("task_id") or [""])[0]
            tid_val = int(tid_raw) if str(tid_raw).isdigit() else None
            inc_weak = (qs.get("include_weak") or ["1"])[0] not in ("0", "false", "no")
            inc_del = can_edit and ((qs.get("include_deleted") or ["0"])[0] in ("1", "true", "yes"))
            page_info = {}
            try:
                with DB_LOCK, db_conn() as conn:
                    if (qs.get("overview") or [""])[0] == "1":
                        items = schedule_overview(conn, include_private=can_edit)
                    else:
                        items = list_schedules(
                            conn,
                            start=(qs.get("start") or [""])[0],
                            end=(qs.get("end") or [""])[0],
                            status=(qs.get("status") or [""])[0],
                            category=(qs.get("category") or [""])[0],
                            task_id=tid_val,
                            include_weak=inc_weak,
                            include_private=can_edit,
                            include_deleted=inc_del,
                            query=(qs.get("q") or [""])[0],
                            limit=int((qs.get("limit") or ["500"])[0]),
                            offset=int((qs.get("offset") or ["0"])[0]),
                            page_info=page_info,
                        )
            except (ValueError, OverflowError) as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            self._send_json({"ok": True, "schedules": items, "count": len(items), **page_info})
            return

        # 记忆含个人联系方式及内部规则，与页面保持相同的访问权限。
        if (path == "/api/memories" or path.startswith("/api/memories/")) and not can_edit:
            self._send_json({"error": "需要编辑权限才能查看记忆与规则"}, status=403)
            return

        if path == "/api/memories":
            with DB_LOCK:
                with db_conn() as conn:
                    res = list_memories(
                        conn,
                        kind=(qs.get("kind") or [""])[0],
                        scope=(qs.get("scope") or [""])[0],
                        enabled_only=(qs.get("enabled_only") or ["0"])[0] in ("1", "true"),
                        include_pending=(qs.get("include_pending") or ["1"])[0] not in ("0", "false"),
                        query=(qs.get("query") or [""])[0],
                    )
            self._send_json(res)
            return

        if path == "/api/memories/brief":
            def param(name, default=""):
                return (qs.get(name) or [default])[0]

            preview = param("preview") == "1"
            try:
                with (contextlib.nullcontext() if preview else DB_LOCK), db_conn() as conn:
                    conn.execute("BEGIN" if preview else "BEGIN IMMEDIATE")
                    res = build_memory_brief(
                        conn, scene=param("scene"), query=param("query"),
                        since_rev=param("since_rev"), since_key=param("since_key"),
                        max_items=int(param("max_items", "8")), max_chars=int(param("max_chars", "800")),
                        ensure_tables=False, record_hits=not preview)
                    conn.commit()
            except ValueError as err:
                self._send_json({"error": str(err)}, status=400)
                return
            if param("compact") == "1":
                res.pop("memories", None)
            fmt = (qs.get("format") or ["json"])[0].lower()
            if fmt in ("text", "plain"):
                raw = (res.get("text") or "").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._send_json(res)
            return

        if path == "/api/memories/search":
            tk_raw = (qs.get("top_k") or ["5"])[0]
            with DB_LOCK:
                with db_conn() as conn:
                    res = search_memories(
                        conn,
                        query=(qs.get("query") or [""])[0],
                        kind=(qs.get("kind") or [""])[0],
                        scope=(qs.get("scope") or [""])[0],
                        top_k=int(tk_raw) if str(tk_raw).isdigit() else 5,
                    )
            self._send_json(res)
            return

        if path == "/api/memories/redheads":
            with DB_LOCK:
                with db_conn() as conn:
                    profiles = get_redhead_profiles(conn)
            self._send_json({"ok": True, "redhead_profiles": profiles})
            return

        self._send_json({"error": f"未知接口: {path}"}, status=404)

    # ---------------- API POST ----------------
    def handle_api_post(self, path: str) -> None:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(getattr(self, "path", "")).query)
        cfg = load_config()
        if path not in ("/api/auth/login", "/api/auth/unlock-edit", "/api/auth/lock-edit"):
            _pre_view, _pre_edit = self._check_auth()
            if not _pre_view:
                self._send_json({"error": "未登录"}, status=401)
                return
        if self._is_multipart_request():
            mp_fields, mp_files = self._parse_multipart_form_data()
            body: Dict[str, Any] = dict(mp_fields)
            body["files"] = mp_files
        else:
            body = self._read_json_body()

        if path == "/api/auth/login":
            pwd = str(body.get("password") or "").strip()
            cookies_to_set = {}
            client_ip = self.client_address[0]
            if _check_and_prune_rate_limit(client_ip) and not self._is_localhost():
                self._send_json({"ok": False, "error": "密码错误次数过多，请 5 分钟后再试"}, status=429)
                return
            edit_pwd_cfg = str(cfg.get("edit_password") or "")
            view_pwd_cfg = str(cfg.get("view_password") or "")
            if edit_pwd_cfg and hmac.compare_digest(pwd, edit_pwd_cfg):
                _clear_auth_failures(client_ip)
                cookies_to_set["wb_view_pwd"] = _cookie_sign_token("view", view_pwd_cfg, cfg)
                cookies_to_set["wb_edit_pwd"] = _cookie_sign_token("edit", edit_pwd_cfg, cfg)
                record_access(client_ip, path, "POST", "allow", "编辑口令登录成功")
                self._send_json({"ok": True, "can_view": True, "can_edit": True}, set_cookies=cookies_to_set)
                return
            elif view_pwd_cfg and hmac.compare_digest(pwd, view_pwd_cfg):
                _clear_auth_failures(client_ip)
                cookies_to_set["wb_view_pwd"] = _cookie_sign_token("view", pwd, cfg)
                record_access(client_ip, path, "POST", "allow", "访问密码登录成功")
                self._send_json({"ok": True, "can_view": True, "can_edit": False}, set_cookies=cookies_to_set)
                return
            else:
                _record_auth_failure(client_ip)
                record_access(client_ip, path, "POST", "badpwd", "访问密码不正确")
                self._send_json({"ok": False, "error": "访问密码不正确"}, status=403)
                return

        if path == "/api/auth/unlock-edit":
            client_ip = self.client_address[0]
            if _check_and_prune_rate_limit(client_ip) and not self._is_localhost():
                self._send_json({"ok": False, "error": "口令错误次数过多，请 5 分钟后再试"}, status=429)
                return
            pwd = str(body.get("password") or "").strip()
            edit_pwd_cfg = str(cfg.get("edit_password") or "")
            if self._is_localhost() or (edit_pwd_cfg and hmac.compare_digest(pwd, edit_pwd_cfg)):
                _clear_auth_failures(client_ip)
                self._send_json(
                    {"ok": True, "can_edit": True},
                    set_cookies={"wb_edit_pwd": _cookie_sign_token("edit", edit_pwd_cfg, cfg)},
                )
            else:
                _record_auth_failure(client_ip)
                record_access(client_ip, path, "POST", "badpwd", "主理人编辑口令不正确")
                self._send_json({"ok": False, "error": "主理人编辑口令不正确"}, status=403)
            return

        if path == "/api/auth/lock-edit":
            self._send_json({"ok": True, "can_edit": False}, clear_cookies=["wb_edit_pwd"])
            return

        can_view, can_edit = self._check_auth()
        if not can_view:
            self._send_json({"error": "未登录"}, status=401)
            return

        if path in ("/api/ai/search", "/api/agent/context-search"):
            query = str(body.get("query") or "").strip()
            category = str(body.get("category") or "").strip()
            kws = extract_search_keywords(query)
            ws_root = get_workspace_root(cfg)
            with db_conn() as conn:
                # 同一 WAL 快照完成候选、关联材料与规则只读查询；生成答案前关闭快照。
                conn.execute("BEGIN")
                top_tasks, top_docs, top_archives, top_records = _context_search(
                    conn, kws, category, ws_root, with_chunk=path == "/api/agent/context-search")
                try:
                    mem_prompt, _ = get_active_memory_prompt(
                        conn, scope="search", query=query, ensure_tables=False) if can_edit else ("", [])
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    logger.warning("问答读取常驻规则失败：%s", exc)
                    mem_prompt = ""
            ai_res = synthesize_ai_search_answer(
                query, kws, top_tasks, top_docs,
                matched_archives=top_archives,
                matched_records=top_records,
                config=cfg,
                memory_prompt=mem_prompt,
            )
            self._send_json({
                "query": query,
                "keywords": kws,
                "answer": ai_res["answer"],
                "engine": ai_res["engine"],
                "tasks": top_tasks,
                "documents": top_docs,
                "archives": top_archives,
                "important_records": top_records,
            })
            return

        if path in ("/api/staging/zip", "/api/staging/zip/prepare"):
            ws_root = get_workspace_root(cfg)
            ws_id = _workspace_id(ws_root)
            doc_ids = _staging_doc_ids(body.get("doc_ids"))
            if doc_ids is None:
                self._send_json({"error": "请选择 1–200 个有效且不重复的库内文件"}, status=400)
                return
            preparing = path.endswith("/prepare")
            if (preparing or "workspace_id" in body) and body.get("workspace_id") != ws_id:
                self._send_json({"error": "工作区已变化，请重新选择文件"}, status=409)
                return
            if not preparing:
                self._send_staging_zip(doc_ids, ws_root)
                return
            if body.get("session_token"):
                if not self._is_localhost():
                    self._send_json({"error": "局域网访问只能打包库内文件"}, status=403)
                    return
                snapshot = self._staging_action_snapshot(body, ws_root)
                if snapshot is None:
                    return
                if snapshot["doc_ids"] != doc_ids:
                    self._send_json({"error": "库内文件或排序已变化，请重新核对打包清单"}, status=409)
                    return
                count_external = sum(key.startswith("ext:") for key in snapshot["keys"])
                if count_external and body.get("exclude_external") is not True:
                    self._send_json({"error": "当前包含本机外部文件，需先确认本次仅打包库内文件",
                                     "exclude_external_count": count_external}, status=409)
                    return
            specs = [{"kind": "doc", "doc_id": n} for n in doc_ids]
            _, missing = _resolve_staging_items(specs, ws_root)
            if missing:
                self._send_json({"error": f"存在 {len(missing)} 份失效或已移动文件，已阻止打包以防漏件",
                                 "missing": missing}, status=400)
                return
            with _STAGING_LOCK:
                now = time.time()
                _prune_staging_zip_tickets(now)
                if len(_STAGING_ZIP_TICKETS) >= 256:
                    _STAGING_ZIP_TICKETS.pop(next(iter(_STAGING_ZIP_TICKETS)))
                ticket = uuid.uuid4().hex
                _STAGING_ZIP_TICKETS[ticket] = {"doc_ids": doc_ids, "workspace_id": ws_id,
                                                "client_ip": self.client_address[0], "expires": now + 120}
            self._send_json({"ok": True, "download_url": "/api/staging/zip/download/" + ticket})
            return

        if not can_edit:
            self._send_json({"error": "当前为【浏览与下载模式】，请点击右上角开启【主理人编辑模式】后再修改"}, status=403)
            return

        restore_kept = re.match(r"^/api/(archives|records)/(\d+)/restore-kept$", path)
        if restore_kept:
            kind = "archives" if restore_kept.group(1) == "archives" else "important_records"
            try:
                with DB_LOCK, db_conn() as conn:
                    _restore_kept_bundle(conn, kind, int(restore_kept.group(2)))
                    conn.commit()
            except (ValueError, sqlite3.IntegrityError) as e:
                message = str(e) if isinstance(e, ValueError) else "原编号或目录已被占用，未替换任何记录。"
                self._send_json({"error": message}, status=409)
                return
            sync_filesystem(force=True)
            self._send_json({"ok": True})
            return

        if path == "/api/sync":
            stats = sync_filesystem(force=True)
            if stats.get("recovery_pending"):
                raise ReadmeConflict("存在需要核对的删除隔离回执，已暂停同步以保留记录。请在本机核对后重启工作台。")
            if stats.get("workspace_offline"):
                raise WorkspaceUnavailable("同步期间资料库已断开，未清理原有记录。")
            spawned = check_and_spawn_all_recurring()
            stats["spawned_recurring"] = spawned
            self._send_json({"ok": True, "stats": stats})
            return

        if path == "/api/local/open":
            if not self._is_localhost():
                self._send_json({"error": "仅限在工作台主机（127.0.0.1）上直接调起本机 WPS 或文件管理器，局域网同事请使用【下载】或【在线预览】"}, status=403)
                return
            origin = self.headers.get("Origin")
            if (origin and origin != "http://" + (self.headers.get("Host") or "")) or self.headers.get("Sec-Fetch-Site") == "cross-site":
                self._send_json({"ok": False, "error": "仅工作台同源页面或本机原生窗口可发起打开"}, status=403)
                return
            ws_root = get_workspace_root(cfg)
            binding = _WORKSPACE_BINDING
            target_type = body.get("type") or "file"
            if target_type not in ("file", "folder"):
                self._send_json({"ok": False, "error": "无法识别打开方式"}, status=400)
                return
            rel_path = str(body.get("rel_path") or "").strip()
            staging_key = body.get("staging_key", "")
            if not isinstance(staging_key, str) or (staging_key and (
                not staging_key.startswith("ext:") or len(staging_key) > 4100 or rel_path or "doc_id" in body
            )):
                self._send_json({"ok": False, "error": "请使用一种有效的文件引用"}, status=400)
                return
            if "doc_id" in body:
                raw_id = body.get("doc_id")
                if target_type != "file" or isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
                    self._send_json({"ok": False, "error": "无效的文件编号"}, status=400)
                    return
                text_id = str(raw_id)
                if not re.fullmatch(r"[1-9][0-9]{0,18}", text_id) or int(text_id) > (1 << 63) - 1:
                    self._send_json({"ok": False, "error": "无效的文件编号"}, status=400)
                    return
                with db_conn() as conn:
                    row = conn.execute("SELECT rel_path FROM documents WHERE id = ?", (int(text_id),)).fetchone()
                rel_path = str(row["rel_path"] or "") if row else ""
                if not rel_path:
                    self._send_json({"ok": False, "error": "文件不存在或已移动，请刷新后重试"}, status=404)
                    return
            skey = None
            entry = None
            identity = ()
            if staging_key:
                req_tok = _staging_token(body.get("session_token"))
                ws_id = _workspace_id(ws_root)
                revision = body.get("expected_revision")
                if not req_tok or body.get("workspace_id") != ws_id or type(revision) is not int or revision < 1:
                    self._send_json({"ok": False, "error": "暂存会话、工作区或版本无效，请刷新暂存处"}, status=409)
                    return
                skey = (req_tok, ws_id)
                with _STAGING_LOCK:
                    _prune_staging_sessions(time.time())
                    entry = _STAGING_SESSIONS.get(skey)
                    specs = list(entry.get("specs") or []) if entry else []
                if not entry or entry.get("closed"):
                    self._send_json({"ok": False, "error": "暂存会话已关闭，未打开原件"}, status=410)
                    return
                if entry.get("revision") != revision:
                    self._send_json({"ok": False, "error": "暂存清单已更新，请刷新核对后再试"}, status=409)
                    return
                matched = next((sp for sp in specs if sp.get("kind") == "external" and _staging_key(sp) == staging_key), None)
                if not matched:
                    self._send_json({"ok": False, "error": "该本机外部文件不在当前暂存清单中"}, status=404)
                    return
                target_abs = Path(matched["abs_path"])
                if not _is_visible_local_open_path(target_abs):
                    self._send_json({"ok": False, "error": "不能从暂存处直接访问工作台内部目录"}, status=404)
                    return
                try:
                    identity = _external_open_identity(target_abs)
                    if identity != matched.get("open_identity"):
                        raise OSError("recorded identity changed")
                except (OSError, ValueError, RuntimeError):
                    self._send_json({"ok": False, "error": "外部原件已修改、替换或移走，请移出后重新拖入"}, status=409)
                    return
            else:
                if target_type == "file" and not rel_path:
                    self._send_json({"ok": False, "error": "没有可打开的文件，请先刷新列表"}, status=400)
                    return
                try:
                    target_abs = (ws_root / rel_path).resolve()
                    valid = _is_safe_subpath(target_abs, ws_root) and _is_visible_local_open_path(target_abs, ws_root) and (
                        target_abs.is_file() if target_type == "file" else
                        (target_abs.is_dir() or target_abs.is_file())
                    )
                except (OSError, ValueError, RuntimeError):
                    valid = False
                if not valid:
                    self._send_json({"ok": False, "error": "本地文件或目录不存在、已移动或不在可打开的资料范围内"}, status=404)
                    return
            if target_type == "file" and target_abs.suffix.lower() not in (
                _EXTERNAL_PREVIEW_EXTS if skey else _LIBRARY_OPEN_EXTS
            ):
                self._send_json({"ok": False, "error": "此文件类型不会交给系统直接打开，请定位所在目录后手动处理",
                                 "can_reveal": True}, status=415)
                return

            preview_claim = None
            launch_path = target_abs
            if skey and target_type == "file":
                try:
                    launch_path, preview_claim = _prepare_external_open_copy(target_abs, identity)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc), "can_reveal": True}, status=422)
                    return
                except (OSError, RuntimeError):
                    self._send_json({"ok": False, "error": "外部原件已改动或不可读取，请核对后重新暂存"}, status=409)
                    return

            def _spawn_detached(cmd: List[str]) -> None:
                kw: Dict[str, Any] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "close_fds": True,
                }
                if os.name != "nt":
                    kw["start_new_session"] = True
                proc = subprocess.Popen(cmd, **kw)
                threading.Thread(target=proc.wait, daemon=True, name="local-open-reaper").start()

            def _launch_local() -> str:
                if sys.platform == "win32" or os.name == "nt":
                    if target_type == "folder":
                        cmd = (["explorer", "/select,", str(target_abs)] if skey or target_abs.is_file()
                               else ["explorer", str(target_abs)])
                        _spawn_detached(cmd)
                        return "explorer"
                    os.startfile(str(launch_path))  # type: ignore[attr-defined]
                    return "startfile"
                if sys.platform == "darwin":
                    _spawn_detached((["open", "-R"] if target_type == "folder" and target_abs.is_file() else ["open"])
                                    + [str(launch_path)])
                    return "open"
                if target_type == "folder":
                    folder = target_abs.parent if skey or target_abs.is_file() else target_abs
                    managers = ["peony", "caja", "dde-file-manager", "nautilus"]
                    for fm in managers if skey else managers + ["xdg-open"]:
                        if shutil.which(fm):
                            _spawn_detached([fm, str(folder)])
                            return fm
                    return ""
                ext = launch_path.suffix.lower()
                candidates = ["wps", "xdg-open"]
                if ext in (".xlsx", ".xls", ".csv", ".et", ".ods"):
                    candidates = ["et", "wps", "xdg-open"]
                elif ext in (".pptx", ".ppt", ".dps", ".odp"):
                    candidates = ["wpp", "wps", "xdg-open"]
                elif ext in _LOCAL_RASTER_EXTS or ext in AUDIO_EXTS or ext in VIDEO_EXTS or ext in (".pdf", ".ofd"):
                    candidates = ["xdg-open", "wps"]
                for app in candidates:
                    if shutil.which(app):
                        _spawn_detached([app, str(launch_path)])
                        return app
                return ""

            launched_cmd = ""
            launch_error = None
            try:
                # Revalidate immediately before launching. The external viewer gets
                # the bounded copy, so subsequent path replacement cannot change what it opens.
                guard = _STAGING_LOCK if skey else contextlib.nullcontext()
                with guard:
                    if binding != _WORKSPACE_BINDING or get_workspace_root() != ws_root:
                        raise _LocalOpenChanged("工作区已切换，未打开文件")
                    if skey:
                        current_entry = _STAGING_SESSIONS.get(skey)
                        # A same-revision heartbeat renews the lease without changing membership.
                        if (not current_entry or current_entry.get("closed") or current_entry.get("revision") != revision
                                or matched not in (current_entry.get("specs") or [])):
                            raise _LocalOpenChanged("暂存清单已更新或关闭，未打开文件")
                        try:
                            if _external_open_identity(target_abs) != identity:
                                raise OSError("source changed")
                        except (OSError, ValueError, RuntimeError):
                            raise _LocalOpenChanged("外部原件已修改、替换或移走，请重新暂存") from None
                    if preview_claim is not None:
                        try:
                            if _local_open_stat_key(_external_preview_node(launch_path)) != preview_claim.fingerprint:
                                raise OSError("preview snapshot changed")
                        except OSError:
                            raise _LocalOpenChanged("临时预览副本已变化，未打开；请重试") from None
                    launched_cmd = _launch_local()
            except (_LocalOpenChanged, WorkspaceUnavailable) as e:
                launch_error = (409, str(e))
            except Exception as e:
                launch_error = (500, f"调起本地应用异常: {e}")
            finally:
                if preview_claim is not None:
                    _finish_external_preview(launch_path, preview_claim, bool(launched_cmd))

            if launch_error:
                self._send_json({"ok": False, "error": launch_error[1]}, status=launch_error[0])
                return
            self._send_json({
                "ok": True,
                "launched": bool(launched_cmd),
                "preview_copy": bool(preview_claim and launched_cmd),
                "expires_in_seconds": _EXTERNAL_PREVIEW_SECONDS if preview_claim and launched_cmd else None,
                "command": launched_cmd or "未检测到桌面图形启动器，可手动在文件管理器中定位",
                "abs_path": str(target_abs),
            })
            return

        if path == "/api/local/staging/sync":
            if not self._is_localhost():
                self._send_json({"error": "原生暂存同步仅限本机访问"}, status=403)
                return
            tok = _staging_token(body.get("session_token"))
            ws_id = body.get("workspace_id")
            if not tok or not isinstance(ws_id, str) or len(ws_id) > 64 or not ws_id:
                self._send_json({"error": "必须提供有效的会话和工作区标识"}, status=400)
                return
            ws_root = get_workspace_root(cfg)
            closed = body.get("closed") is True
            if ws_id != _workspace_id(ws_root) and not closed:
                self._send_json({"ok": False, "closed": True, "workspace_mismatch": True,
                                 "session_token": tok, "workspace_id": ws_id, "error": "工作区已切换"}, status=409)
                return
            # 浏览器仅可在工作台同源提交。外部绝对路径只能由本机原生窗口加入。
            origin = self.headers.get("Origin")
            fetch_site = self.headers.get("Sec-Fetch-Site")
            if (origin and origin != "http://" + (self.headers.get("Host") or "")) or fetch_site == "cross-site":
                self._send_json({"error": "仅工作台同源页面或本机原生窗口可同步暂存"}, status=403)
                return
            expected = body.get("expected_revision", 0)
            mid = _staging_token(body.get("mutation_id")) if "mutation_id" in body else ""
            if not closed and (type(expected) is not int or expected < 0 or ("mutation_id" in body and not mid)):
                self._send_json({"error": "暂存修订号或操作标识无效"}, status=400)
                return
            req_sig = ""
            ops = []
            missing = None
            problem = ""
            fresh_physical = None
            if not closed:
                req_sig = hashlib.sha256(json.dumps({k: v for k, v in body.items() if k != "expected_revision"},
                                                    sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()
                ops, missing, problem = _staging_mutation(body, ws_root, not origin and not fetch_site)
                add_kinds = {op[1]["kind"] for op in (ops or []) if op[0] == "add"}
                if add_kinds:
                    with _STAGING_LOCK:
                        prior = _STAGING_SESSIONS.get((tok, ws_id), {})
                        prior_specs = list(prior.get("specs") or []) if prior.get("revision", 0) == expected else []
                    if any(any(x["kind"] != kind for kind in add_kinds) for x in prior_specs):
                        resolved, _ = _resolve_staging_items(prior_specs, ws_root, allow_external=True)
                        fresh_physical = {x["key"]: os.path.normcase(x["abs_path"]) for x in resolved}
            now_ts = time.time()
            skey = (tok, ws_id)
            status, message = 200, ""
            mutation_ids = {}
            with _STAGING_LOCK:
                _prune_staging_sessions(now_ts)
                prev = _STAGING_SESSIONS.get(skey, {})
                rev = int(prev.get("revision") or 0)
                if closed and prev.get("closed"):
                    entry = prev
                elif closed:
                    entry = {"specs": [], "revision": rev + 1, "clear_revision": rev + 1,
                             "closed": True, "ts": now_ts, "mutation_ids": {}}
                    if prev or len(_STAGING_SESSIONS) < _STAGING_MAX_SESSIONS:
                        _STAGING_SESSIONS[skey] = entry
                elif prev.get("closed"):
                    entry = prev
                    status, message = 410, "该窗口的暂存会话已关闭，未接受迟到请求"
                elif mid and mid in (prev.get("mutation_ids") or {}):
                    entry = prev
                    if prev["mutation_ids"][mid] != req_sig:
                        status, message = 400, "同一操作标识不能用于不同的暂存操作"
                elif not prev and expected > 0:
                    entry = {"closed": True}
                    status, message = 410, "服务端的暂存会话已过期或重启，请刷新工作台"
                elif expected != rev:
                    entry = prev
                    status, message = 409, "暂存清单已被另一端更新，请重新核对当前清单"
                elif problem:
                    entry = prev
                    status, message = 422, problem
                elif not prev and len(_STAGING_SESSIONS) >= _STAGING_MAX_SESSIONS:
                    entry = prev
                    status, message = 429, "暂存会话已满，请关闭不再使用的窗口后重试"
                else:
                    source = prev.get("specs") or []
                    if fresh_physical is not None:
                        source = [dict(x, physical_path=fresh_physical.get(_staging_key(x))) for x in source]
                    next_specs, cleared = _apply_staging_operations(source, ops)
                    if len(next_specs) > _STAGING_MAX_ITEMS:
                        entry = prev
                        status, message = 422, f"暂存处最多可放 {_STAGING_MAX_ITEMS} 份文件，请先移出部分文件"
                    else:
                        mutation_ids = dict(prev.get("mutation_ids") or {})
                        if mid:
                            mutation_ids[mid] = req_sig
                            if len(mutation_ids) > 128:
                                mutation_ids.pop(next(iter(mutation_ids)))
                        new_revision = rev + 1
                        entry = {"specs": next_specs, "revision": new_revision,
                                 "clear_revision": new_revision if cleared else int(prev.get("clear_revision") or 0),
                                 "closed": False, "ts": now_ts, "mutation_ids": mutation_ids}
                        _STAGING_SESSIONS[skey] = entry
            snap = _staging_snapshot(tok, ws_id, ws_root, entry)
            if status != 200:
                snap.update(ok=False, error=message, conflict=status == 409)
                if status == 422 and missing:
                    snap["rejected"] = missing
            self._send_json(snap, status=status)
            return

        if path == "/api/local/resolve-paths":
            if not self._is_localhost():
                self._send_json({"error": "仅限本机桌面窗口调用"}, status=403)
                return
            ws_root = get_workspace_root(cfg)
            raw_ids = body.get("doc_ids") if isinstance(body, dict) else []
            items, missing = _resolve_staging_items([{"kind": "doc", "doc_id": x} for x in (raw_ids or [])], ws_root)
            self._send_json({"ok": True, "paths": [x["abs_path"] for x in items], "missing": missing})
            return

        if path == "/api/local/tray/ready":
            if not self._is_localhost():
                self._send_json({"error": "仅限本机调用"}, status=403)
                return
            tok = _staging_token(body.get("session_token"))
            ws_id = body.get("workspace_id")
            if not tok or ws_id != _workspace_id(get_workspace_root(cfg)):
                self._send_json({"ok": False, "error": "原生窗口关联的暂存会话已变化"}, status=409)
                return
            status = _TRAY_LAUNCHER.acknowledge(
                (tok, ws_id), body.get("launch_id"), body.get("pid"), body.get("toolkit"),
            )
            payload = {"ok": True} if status == 200 else {"ok": False, "error": "未找到对应的本次原生启动"}
            self._send_json(payload, status=status)
            return

        if path == "/api/local/tray/launch":
            if not self._is_localhost():
                self._send_json({"error": "原生悬浮窗仅限工作台本机使用"}, status=403)
                return
            tok = _staging_token(body.get("session_token"))
            ws_id = body.get("workspace_id")
            if not tok or ws_id != _workspace_id(get_workspace_root(cfg)):
                self._send_json({"ok": False, "ready": False, "error": "暂存会话或工作区无效，请刷新工作台"}, status=400)
                return
            if not _staging_capabilities(True)["native_tray"]:
                self._send_json({"ok": False, "ready": False,
                                 "error": "当前没有可用的 Linux 图形桌面，暂存仍可在网页使用并下载 ZIP"}, status=400)
                return
            port = self.server.server_address[1] if hasattr(self.server, "server_address") else int(cfg.get("port") or 8090)
            skey = (tok, ws_id)

            def still_open():
                with _STAGING_LOCK:
                    return not _STAGING_SESSIONS.get(skey, {}).get("closed")

            status, result = _TRAY_LAUNCHER.launch(
                skey, [sys.executable, str(BASE_DIR / "gw_tray.py"), "--port", str(port),
                       "--session", tok, "--workspace", ws_id], still_open,
            )
            self._send_json(result, status=status)
            return

        if path == "/api/local/clipboard-files":
            if not self._is_localhost():
                self._send_json({"error": "系统剪贴板仅限本机访问"}, status=403)
                return
            caps = _staging_capabilities(True)
            if not caps["clipboard_files"]:
                self._send_json({"error": "当前桌面不支持文件剪贴板，可下载 ZIP 或使用已连接的原生拖放"}, status=400)
                return
            ws_root = get_workspace_root(cfg)
            snap = self._staging_action_snapshot(body, ws_root)
            if snap is None:
                return
            if snap["missing"] or not snap["items"]:
                self._send_json({"error": "暂存处为空，或有失效文件；未复制不完整清单",
                                 "missing": snap["missing"]}, status=409)
                return
            uris = [Path(it["abs_path"]).as_uri() for it in snap["items"]]
            copied = False
            commands = []
            if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
                commands.append((["wl-copy", "--type", "text/uri-list"], ("\r\n".join(uris) + "\r\n").encode("utf-8")))
            if os.environ.get("DISPLAY") and shutil.which("xclip"):
                commands.append((["xclip", "-selection", "clipboard", "-t", "x-special/gnome-copied-files"],
                                 ("copy\n" + "\n".join(uris)).encode("utf-8")))
            for cmd, data in commands:
                try:
                    proc = subprocess.run(cmd, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
                    if proc.returncode == 0:
                        copied = True
                        break
                except (OSError, subprocess.SubprocessError):
                    continue
            self._send_json({
                "ok": copied, "copied": len(uris) if copied else 0,
                "message": f"已复制 {len(uris)} 个文件，可在支持文件粘贴的软件中使用" if copied else "写入文件剪贴板失败，请用原生拖放或下载 ZIP",
            }, status=200 if copied else 503)
            return

        if path in ("/api/local/print/preflight", "/api/local/print/convert-preview",
                    "/api/local/print", "/api/local/print/status"):
            if not self._is_localhost():
                self._send_json({"error": "打印和作业回执仅限工作台本机访问。"}, status=403)
                return
            try:
                payload = _print_api(path, body, get_workspace_root(cfg))
            except _PrintBlocked as exc:
                self._send_json(exc.payload, status=exc.status)
                return
            except (OSError, sqlite3.Error, subprocess.SubprocessError):
                self._send_json({"ok": False, "error": "读取文件、转换或保存回执失败。若已提交，请查批次回执和系统队列，勿重复打印。"}, status=503)
                return
            self._send_json(payload)
            return

        if path == "/api/docs/save-text":
            ws_root = get_workspace_root(cfg)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            doc_id = body.get("doc_id")
            task_id = body.get("task_id")
            content = body.get("content")
            if body.get("workspace") is not None and body["workspace"] != str(ws_root):
                raise text_editor.EditError("工作区已切换，请先备份当前草稿。", 409)
            if doc_id is not None and (type(doc_id) is not int or doc_id <= 0):
                raise text_editor.EditError("文档编号无效。", 400)
            if not doc_id:
                if body.get("expected_revision") is not None:
                    raise text_editor.EditError("缺少原文档编号。", 400)
                source = text_editor.new_source(content)
                content_sig = _bytes_content_sig(source.raw)
            filename = sanitize_filename(body.get("filename") or "新建材料草稿.md")
            if Path(filename).suffix.lower() not in text_editor.TEXT_EXTENSIONS:
                filename += ".md"
            draft_type = "CSV表格(.csv)" if filename.lower().endswith(".csv") else "文本/Markdown"
            raw_sf = str(body.get("sub_folder") or "").strip()
            sub_folder_clean = sanitize_filename(raw_sf) if raw_sf else ""

            with DB_LOCK:
                with db_conn() as conn:
                    # 串行化使用同一工作台数据库的写进程；原文件仍需单独校验。
                    conn.execute("BEGIN IMMEDIATE")
                    if doc_id:
                        d_row = conn.execute("SELECT * FROM documents WHERE id = ?", (int(doc_id),)).fetchone()
                        if not d_row:
                            self._send_json({"error": "文档不存在"}, status=404)
                            return
                        dest_path = ws_root / d_row["rel_path"]
                        if not _is_safe_subpath(dest_path, ws_root):
                            self._send_json({"error": "非法路径"}, status=403)
                            return
                        source = text_editor.replace(
                            dest_path, content, body.get("expected_revision"), ws_root, doc_id,
                            DATA_DIR / "text-history",
                        )
                        content = source.content
                        content_sig = _bytes_content_sig(source.raw)
                        st = dest_path.stat()
                        conn.execute(
                            "UPDATE documents SET file_size = ?, mtime = ?, extracted_text = ?, content_hash = ?, updated_at = ? WHERE id = ?",
                            (st.st_size, st.st_mtime, content, content_sig, now_str, int(doc_id)),
                        )
                        _sync_fts_doc(conn, int(doc_id))
                        u_task = None
                        if d_row["task_id"]:
                            write_task_readme_file(conn, d_row["task_id"])
                            u_task = serialize_task(conn, conn.execute("SELECT * FROM tasks WHERE id = ?", (d_row["task_id"],)).fetchone(), include_refs=False, ws_root=ws_root)
                        conn.commit()
                        u_row = conn.execute("SELECT * FROM documents WHERE id = ?", (int(doc_id),)).fetchone()
                        res_doc = serialize_doc_light(u_row, ws_root=ws_root)
                        res_doc["extracted_text"] = content
                        self._send_json({"ok": True, "document": res_doc, "task": u_task,
                                         **source.metadata(ws_root, doc_id)})
                        return
                    elif task_id:
                        t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
                        if not t_row:
                            self._send_json({"error": "关联事项不存在"}, status=404)
                            return
                        task_folder = ws_root / t_row["folder_rel_path"]
                        target_dir = (task_folder / sub_folder_clean) if sub_folder_clean else task_folder
                        if not _is_safe_subpath(task_folder, ws_root) or not _is_safe_subpath(target_dir, task_folder):
                            self._send_json({"error": "非法子文件夹名称"}, status=400)
                            return
                        target_dir.mkdir(parents=True, exist_ok=True)
                        if sub_folder_clean:
                            gk = target_dir / ".gitkeep"
                            if not gk.exists():
                                try:
                                    gk.write_text("", encoding="utf-8")
                                except Exception:
                                    pass
                        dest_path = resolve_unique_dest_path(target_dir, task_attachment_name(filename))
                        text_editor.create(dest_path, source.raw)
                        st = dest_path.stat()
                        rel_file = str(dest_path.relative_to(ws_root)).replace("\\", "/")
                        conn.execute(
                            """
                            INSERT INTO documents (
                                task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                                file_type, file_size, mtime, extracted_text,
                                tags_json, is_starred, is_pinned, created_at, updated_at, content_hash
                            ) VALUES (?, NULL, NULL, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, '[]', 0, 0, ?, ?, ?)
                            ON CONFLICT(rel_path) DO UPDATE SET
                                file_type=excluded.file_type,
                                file_size=excluded.file_size,
                                mtime=excluded.mtime,
                                extracted_text=excluded.extracted_text,
                                content_hash=excluded.content_hash,
                                updated_at=excluded.updated_at
                            """,
                            (int(task_id), dest_path.name, rel_file, t_row["category"], sub_folder_clean, draft_type, st.st_size, st.st_mtime, content, now_str, now_str, content_sig),
                        )
                        new_doc_id = int(conn.execute("SELECT id FROM documents WHERE rel_path = ?", (rel_file,)).fetchone()["id"])
                        _sync_fts_doc(conn, new_doc_id)
                        write_task_readme_file(conn, int(task_id))
                        conn.commit()
                        u_task = serialize_task(conn, conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone(), include_refs=False, ws_root=ws_root)
                        u_doc = serialize_doc_light(conn.execute("SELECT * FROM documents WHERE id = ?", (new_doc_id,)).fetchone(), ws_root=ws_root)
                        u_doc["extracted_text"] = content
                        self._send_json({"ok": True, "document": u_doc, "task": u_task,
                                         **source.metadata(ws_root, new_doc_id)})
                        return
                    else:
                        cat = sanitize_filename(body.get("category") or get_fallback_task_category())
                        if not _is_safe_subpath(ws_root / cat, ws_root):
                            raise text_editor.EditError("非法目录", 403)
                        cat_dir = ensure_category_dir(ws_root, cat, scope="task")
                        dest_path = resolve_unique_dest_path(cat_dir, filename)
                        text_editor.create(dest_path, source.raw)
                        st = dest_path.stat()
                        rel_file = str(dest_path.relative_to(ws_root)).replace("\\", "/")
                        conn.execute(
                            """
                            INSERT INTO documents (
                                task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                                file_type, file_size, mtime, extracted_text,
                                tags_json, is_starred, is_pinned, created_at, updated_at, content_hash
                            ) VALUES (NULL, NULL, NULL, ?, ?, ?, 'draft', '', ?, ?, ?, ?, '[]', 0, 0, ?, ?, ?)
                            ON CONFLICT(rel_path) DO UPDATE SET
                                file_type=excluded.file_type,
                                file_size=excluded.file_size,
                                mtime=excluded.mtime,
                                extracted_text=excluded.extracted_text,
                                content_hash=excluded.content_hash,
                                updated_at=excluded.updated_at
                            """,
                            (dest_path.name, rel_file, cat, draft_type, st.st_size, st.st_mtime, content, now_str, now_str, content_sig),
                        )
                        new_doc_id = int(conn.execute("SELECT id FROM documents WHERE rel_path = ?", (rel_file,)).fetchone()["id"])
                        _sync_fts_doc(conn, new_doc_id)
                        conn.commit()
                        u_doc = serialize_doc_light(conn.execute("SELECT * FROM documents WHERE id = ?", (new_doc_id,)).fetchone(), ws_root=ws_root)
                        u_doc["extracted_text"] = content
                        self._send_json({"ok": True, "document": u_doc,
                                         **source.metadata(ws_root, new_doc_id)})
                        return

        m_fmt = re.match(r"^/api/docs/(\d+)/format-gw$", path)
        if m_fmt:
            doc_id = int(m_fmt.group(1))
            mode = body.get("mode") or "report"
            custom_doc_num = str(body.get("doc_number") or "").strip()
            custom_org = str(body.get("issuing_org") or "").strip()
            redhead_key = str(body.get("redhead_key") or "").strip()
            redhead_profile = None
            ws_root = get_workspace_root(cfg)
            default_org = cfg.get("default_org_name") or "县应急管理局"
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            with DB_LOCK:
                with db_conn() as conn:
                    d_row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
                    if not d_row:
                        self._send_json({"error": "原文档不存在"}, status=404)
                        return
                    d_dict = dict(d_row)
                    t_row = conn.execute("SELECT doc_number FROM tasks WHERE id = ?", (d_dict["task_id"],)).fetchone() if d_dict["task_id"] else None
                    t_doc_num = (t_row["doc_number"] or "") if t_row else ""
                    if mode == "redhead" and redhead_key:
                        for _rh in get_redhead_profiles(conn):
                            if _rh["mem_key"] == redhead_key or str(_rh["id"]) == redhead_key or _rh["title"] == redhead_key:
                                redhead_profile = _rh
                                break

            src_abs = ws_root / d_dict["rel_path"]
            if not _is_safe_subpath(src_abs, ws_root):
                raise text_editor.EditError("非法路径", 403)
            expected = body.get("expected_revision")
            if src_abs.suffix.lower() in text_editor.TEXT_EXTENSIONS:
                source = text_editor.read(src_abs, for_export=True)
                if expected is not None and text_editor.revision(source.raw, ws_root, doc_id) != expected:
                    raise text_editor.EditError("原件版本已改变，取消导出，请重新核对原件。", 409)
                raw_text = source.content
            elif expected is not None:
                raise text_editor.EditError("原件类型已改变，取消导出。", 409)
            else:
                raw_text = d_dict["extracted_text"] or ""
            stem = re.sub(r"^(\[材料\]_|\[来文\]_|【材料】_|【来文】_)+", "", Path(d_dict["filename"]).stem)
            out_name = sanitize_filename(f"{stem}_国标排版.docx")

            doc_num = custom_doc_num if mode == "redhead" else ""
            if mode == "redhead" and not doc_num:
                doc_num = t_doc_num
            org_name = custom_org or default_org

            # 消耗较长的排版不占用数据库锁；只发布已完整生成的文件。
            with tempfile.TemporaryDirectory(prefix=".gw-format-", dir=str(src_abs.parent)) as tmp:
                staged_docx = Path(tmp) / "draft.docx"
                build_gb9704_docx(
                    output_path=staged_docx,
                    raw_text=raw_text,
                    title=stem,
                    doc_number=doc_num,
                    issuing_org=org_name,
                    mode=mode,
                    xkl_gw_cli=cfg.get("xkl_gw_cli", ""),
                    redhead_profile=redhead_profile,
                )
                if expected is not None:
                    latest = text_editor.read(src_abs, for_export=True)
                    if text_editor.revision(latest.raw, ws_root, doc_id) != expected:
                        raise text_editor.EditError("排版期间原件有变化，已取消导出。", 409)
                out_abs = resolve_unique_dest_path(src_abs.parent, out_name)
                text_editor.publish_new(staged_docx, out_abs)
            st = out_abs.stat()
            ext_text, ftype = extract_document_text(out_abs)
            csig = _file_content_sig(out_abs)
            rel_file = str(out_abs.relative_to(ws_root)).replace("\\", "/")
            sf_val = d_dict.get("sub_folder") or ""

            with DB_LOCK:
                with db_conn() as conn:
                    conn.execute(
                        """
                        INSERT INTO documents (
                            task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                            file_type, file_size, mtime, extracted_text,
                            tags_json, is_starred, is_pinned, created_at, updated_at, content_hash
                        ) VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                        ON CONFLICT(rel_path) DO UPDATE SET
                            file_size=excluded.file_size,
                            mtime=excluded.mtime,
                            extracted_text=excluded.extracted_text,
                            content_hash=excluded.content_hash,
                            updated_at=excluded.updated_at
                        """,
                        (
                            d_dict["task_id"],
                            d_dict["archive_id"],
                            d_dict["record_id"],
                            out_abs.name,
                            rel_file,
                            d_dict["category"],
                            sf_val,
                            ftype,
                            st.st_size,
                            st.st_mtime,
                            ext_text,
                            json.dumps(["国标公文", "GB/T9704"], ensure_ascii=False),
                            now_str,
                            now_str,
                            csig,
                        ),
                    )
                    row_new = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE rel_path = ?", (rel_file,)).fetchone()
                    if row_new:
                        _sync_fts_doc(conn, row_new["id"])
                    if d_dict["task_id"]:
                        write_task_readme_file(conn, d_dict["task_id"])
                    conn.commit()
                    res_doc = serialize_doc_light(row_new, ws_root=ws_root)
                    res_task = (
                        serialize_task(conn, conn.execute("SELECT * FROM tasks WHERE id = ?", (d_dict["task_id"],)).fetchone(), include_refs=False, ws_root=ws_root)
                        if d_dict["task_id"]
                        else None
                    )

            self._send_json({"ok": True, "document": res_doc, "task": res_task})
            return

        if path == "/api/ai/parse":
            files = body.get("files") or []
            if not files and body.get("filename"):
                files = [{"filename": body["filename"], "content_base64": body.get("content_base64", "")}]
            text, parsed, _, _, _ = _read_incoming(
                {"source_channel": body.get("source_channel")}, str(body.get("text") or "").strip(),
                files, True, cfg, list_physical_categories(scope="task"))
            parsed["extracted_text"] = text
            self._send_json({"ok": True, "parsed": parsed})
            return

        if path == "/api/tasks":
            body["_allow_local_path"] = self._is_localhost()
            try:
                created = _create_task_from_request(body)
            except DeadlineReviewRequired as exc:
                if body.get("review_before_create") is True:
                    self._send_json({"ok": True, "requires_confirmation": True, "parsed": exc.parsed})
                else:
                    self._send_json({"error": str(exc), "requires_confirmation": True,
                                     "deadline_candidates": exc.parsed["deadline_candidates"]}, status=400)
                return
            except IntakeError:
                raise
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            self._send_json({"ok": True, "task": created})
            return

        if path == "/api/archives":
            body["_allow_local_path"] = self._is_localhost()
            created_arch = _create_archive_from_request(body)
            self._send_json({"ok": True, "archive": created_arch, "archive_categories": list_physical_categories(scope="archive")})
            return

        m_afiles = re.match(r"^/api/archives/(\d+)/files$", path)
        if m_afiles:
            aid = int(m_afiles.group(1))
            updated_arch = append_files_to_archive(
                aid,
                files_list=body.get("files") or [],
                notes_append=str(body.get("notes_append") or ""),
                allow_local_path=self._is_localhost(),
            )
            if not updated_arch:
                self._send_json({"error": "资料存档包不存在"}, status=404)
                return
            self._send_json({"ok": True, "archive": updated_arch})
            return

        if path == "/api/records":
            body["_allow_local_path"] = self._is_localhost()
            created_rec = upsert_important_record(body)
            self._send_json({"ok": True, "record": created_rec, "record_categories": list_physical_categories(scope="record")})
            return

        m_rfiles = re.match(r"^/api/records/(\d+)/files$", path)
        if m_rfiles:
            rid = int(m_rfiles.group(1))
            try:
                updated_rec = upsert_important_record({"files": body.get("files") or [],
                    "_allow_local_path": self._is_localhost(), "_light_response": qs.get("light") == ["1"]}, record_id=rid)
            except RecordMissingError as err:
                self._send_json({"error": str(err)}, status=404)
                return
            self._send_json({"ok": True, "record": updated_rec})
            return

        # v3.3.0: 创建任务「我写的材料」单层子文件夹
        m_tfolders = re.match(r"^/api/tasks/(\d+)/folders$", path)
        if m_tfolders:
            task_id = int(m_tfolders.group(1))
            raw_name = str(body.get("name") or "").strip()
            if not raw_name or raw_name.startswith("."):
                self._send_json({"error": "子文件夹名称不能为空或以点号开头"}, status=400)
                return
            safe_name = sanitize_filename(raw_name)
            ws_root = get_workspace_root(cfg)
            with DB_LOCK:
                with db_conn() as conn:
                    t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if not t_row:
                        self._send_json({"error": "事项不存在"}, status=404)
                        return
                    task_folder = ws_root / t_row["folder_rel_path"]
                    sub_dir = task_folder / safe_name
                    if not _is_safe_subpath(sub_dir, task_folder):
                        self._send_json({"error": "非法子文件夹路径"}, status=400)
                        return
                    sub_dir.mkdir(parents=True, exist_ok=True)
                    _invalidate_subfolder_cache(t_row["folder_rel_path"] or "")
                    gk = sub_dir / ".gitkeep"
                    if not gk.exists():
                        try:
                            gk.write_text("", encoding="utf-8")
                        except Exception:
                            pass
                    res_task = serialize_task(conn, t_row, include_refs=False, ws_root=ws_root)
            self._send_json({"ok": True, "folder": safe_name, "task": res_task})
            return

        # v3.3.0: 一键复制旧稿/范文到当前待办
        m_tcopy = re.match(r"^/api/tasks/(\d+)/copy-doc$", path)
        if m_tcopy:
            task_id = int(m_tcopy.group(1))
            raw_id = body.get("source_doc_id")
            if not re.fullmatch(r"[0-9]{1,19}", str(raw_id or "")):
                raise IntakeError("请指定有效的源文件。", 400)
            src_id = int(raw_id)
            if not 0 < src_id <= 9223372036854775807:
                raise IntakeError("请指定有效的源文件。", 400)
            raw_folder = str(body.get("sub_folder") or "").strip()
            sub_folder = sanitize_filename(raw_folder) if raw_folder else ""
            target_role = str(body.get("role") or body.get("doc_role") or "draft").strip() or "draft"
            ws_root = get_workspace_root(cfg)
            with db_conn() as conn:
                src_row = conn.execute("SELECT rel_path,filename FROM documents WHERE id=?", (src_id,)).fetchone()
                if src_row is None:
                    raise IntakeError("源文档不存在。", 404)
                if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
                    raise IntakeError("目标事项不存在。", 404)
            src_abs = ws_root / src_row["rel_path"]
            if not _is_safe_subpath(src_abs, ws_root) or src_abs.resolve() != src_abs or not src_abs.is_file():
                raise IntakeError("源物理文件不存在或已变更。", 404)

            try:
                with tempfile.TemporaryDirectory(prefix="gw_copy_doc_") as temp:
                    frozen, digest, expected = _freeze_copy_doc_source(src_abs, Path(temp))
                    # 快照是原件这一版本的唯一来源；在锁外解析，避免阻塞同步和其他写入。
                    extracted_text, file_type = extract_document_text(frozen)
                    # 某些媒体没有可提取正文，解析器用文件名构造标签；别把内部临时名暴露为索引。
                    for prefix in ("【矢量图片文件：", "【影像图片文件：", "【录音音频文件：", "【视频影像文件："):
                        if file_type.startswith(("现场照片/图片", "录音音频", "视频影像")) and extracted_text.startswith(prefix + frozen.stem):
                            extracted_text = prefix + src_abs.stem + extracted_text[len(prefix + frozen.stem):]
                            break
                    if file_type.startswith("附件(") and extracted_text == f"[附件文件：{frozen.name}]":
                        extracted_text = f"[附件文件：{src_abs.name}]"
                    snapshot_size = frozen.stat().st_size
                    with _SYNC_RUNNING_LOCK, DB_LOCK, _IntakeBatch() as batch, db_conn() as conn:
                        if get_workspace_root() != ws_root:
                            raise WorkspaceUnavailable("资料库已切换，未复制。")
                        conn.execute("BEGIN IMMEDIATE")
                        current = conn.execute(
                            "SELECT rel_path,filename,tags_json FROM documents WHERE id=?", (src_id,)
                        ).fetchone()
                        task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                        if current is None or current["rel_path"] != src_row["rel_path"] or current["filename"] != src_row["filename"]:
                            raise ReadmeConflict("源文件记录已变化，请刷新后重新选择。")
                        if _intake_snapshot_key(src_abs) != expected:
                            raise ReadmeConflict("源文件有新保存，未复制旧稿。请重新发起复制。")
                        if task is None or not task["folder_rel_path"]:
                            raise ReadmeConflict("目标事项或目录已变化，请刷新后重试。")
                        task_folder = ws_root / task["folder_rel_path"]
                        dest_dir = task_folder / sub_folder if sub_folder else task_folder
                        if (task_folder == ws_root or not _is_safe_subpath(task_folder, ws_root)
                                or task_folder.resolve() != task_folder or not task_folder.is_dir()
                                or dest_dir.is_symlink() or dest_dir.resolve() != dest_dir
                                or not _is_safe_subpath(dest_dir, task_folder)):
                            raise ReadmeConflict("目标目录已移走或是链接，未复制。")
                        batch.directory(dest_dir)
                        if sub_folder:
                            placeholder = dest_dir / ".gitkeep"
                            if not placeholder.exists() and not placeholder.is_symlink():
                                batch.create(placeholder, b"")
                        name = task_attachment_name(current["filename"])
                        number = 1
                        prior = None
                        while True:
                            dest = _safe_destination(dest_dir, name, number if number > 1 else None)
                            rel = dest.relative_to(ws_root).as_posix()
                            record = conn.execute(
                                "SELECT id,task_id,doc_role,extracted_text,content_hash,file_type FROM documents WHERE rel_path=?",
                                (rel,),
                            ).fetchone()
                            if not dest.exists() and not dest.is_symlink() and record is None:
                                break
                            if (record is not None and record["task_id"] == task_id and record["doc_role"] == target_role
                                    and not dest.is_symlink() and dest.is_file()):
                                dest_stat = dest.lstat()
                                if not _is_link_or_reparse(dest_stat) and dest_stat.st_size == snapshot_size:
                                    prior_key = (dest_stat.st_dev, *_stat_key(dest_stat))
                                    if _file_content_sig(dest) == digest and _intake_snapshot_key(dest) == prior_key:
                                        prior = record
                                        break
                            number += 1
                        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        if prior is None:
                            _install_frozen_copy(batch, frozen, dest, digest)
                            st = dest.stat()
                            cur = conn.execute(
                                "INSERT INTO documents(task_id,category,filename,rel_path,doc_role,sub_folder,"
                                "file_type,file_size,mtime,extracted_text,tags_json,is_starred,is_pinned,created_at,updated_at,content_hash) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?,0,0,?,?,?)",
                                (task_id, task["category"], dest.name, rel, target_role, sub_folder,
                                 file_type, st.st_size, st.st_mtime, extracted_text, current["tags_json"] or "[]", now, now, digest),
                            )
                            new_id = cur.lastrowid
                            _sync_fts_doc(conn, new_id)
                            write_task_readme_file(conn, task_id, batch)
                        else:
                            new_id = prior["id"]
                            if (prior["extracted_text"], prior["file_type"], prior["content_hash"]) != (extracted_text, file_type, digest):
                                conn.execute(
                                    "UPDATE documents SET extracted_text=?,file_type=?,content_hash=?,file_size=?,mtime=?,updated_at=? WHERE id=?",
                                    (extracted_text, file_type, digest, dest_stat.st_size, dest_stat.st_mtime, now, new_id),
                                )
                                _sync_fts_doc(conn, new_id)
                            if _intake_snapshot_key(dest) != prior_key:
                                raise ReadmeConflict("目标副本刚被修改，没有覆盖原件。请刷新后重试。")
                        saved = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE id=?", (new_id,)).fetchone()
                        result = {"ok": True, "already_present": prior is not None,
                                  "document": serialize_doc_light(saved, ws_root=ws_root),
                                  "task": serialize_task(conn, task, include_refs=False, ws_root=ws_root)}
                        batch.commit(conn)
                self._send_json(result)
            except OSError as exc:
                raise IntakeWriteError("未复制文件。请检查源文件是否刚被移动、暂存空间或目标目录权限。") from exc
            return

        m_tfiles = re.match(r"^/api/tasks/(\d+)/files$", path)
        if m_tfiles:
            task_id = int(m_tfiles.group(1))
            files_list = body.get("files") or []
            doc_role_req = str(body.get("doc_role") or "").strip()
            raw_sf = str(body.get("sub_folder") or "").strip()
            sub_folder_clean = sanitize_filename(raw_sf) if raw_sf else ""
            ws_root = get_workspace_root(cfg)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            allow_loc = self._is_localhost()

            # 锁外解码与提取文本/指纹
            prepared = []
            for fitem in files_list:
                fname, raw_bytes, f_role = _decode_file_item_bytes(fitem, allow_local_path=allow_loc)
                fname = task_attachment_name(fname)
                item_sf_raw = str(fitem.get("sub_folder") or "").strip()
                item_sf = sanitize_filename(item_sf_raw) if item_sf_raw else sub_folder_clean
                role = fitem.get("doc_role") or doc_role_req or ("draft" if item_sf else "draft")
                ext_txt, ftype = _extract_bytes_in_temp(fname, raw_bytes) if raw_bytes else ("", "")
                csig = _bytes_content_sig(raw_bytes)
                prepared.append((fname, raw_bytes, role, item_sf, ext_txt, ftype, csig))

            with DB_LOCK, _IntakeBatch() as batch:
                with db_conn() as conn:
                    t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if not t_row:
                        self._send_json({"error": "事项不存在"}, status=404)
                        return
                    task_folder = ws_root / t_row["folder_rel_path"]
                    batch.directory(task_folder)
                    for fname, raw_bytes, role, item_sf, ext_txt, ftype, csig in prepared:
                        target_dir = (task_folder / item_sf) if item_sf else task_folder
                        if not _is_safe_subpath(target_dir, task_folder):
                            self._send_json({"error": "非法子文件夹名称"}, status=400)
                            return
                        batch.directory(target_dir)
                        if item_sf:
                            gk = target_dir / ".gitkeep"
                            if not gk.exists():
                                batch.create(gk, b"")
                        dest = batch.save(target_dir, fname, raw_bytes, task_file=(conn, ws_root, task_id, role))
                        st = dest.stat()
                        if not ftype:
                            ext_txt, ftype = extract_document_text(dest)
                        rel_file = str(dest.relative_to(ws_root)).replace("\\", "/")
                        conn.execute(
                            """
                            INSERT INTO documents (
                                task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                                file_type, file_size, mtime, extracted_text,
                                tags_json, is_starred, is_pinned, created_at, updated_at, content_hash, role_locked
                            ) VALUES (?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 0, 0, ?, ?, ?, 1)
                            ON CONFLICT(rel_path) DO UPDATE SET
                                doc_role=excluded.doc_role,
                                role_locked=1,
                                sub_folder=excluded.sub_folder,
                                file_size=excluded.file_size,
                                mtime=excluded.mtime,
                                extracted_text=excluded.extracted_text,
                                content_hash=excluded.content_hash,
                                updated_at=excluded.updated_at
                            """,
                            (
                                task_id,
                                dest.name,
                                rel_file,
                                t_row["category"],
                                role,
                                item_sf,
                                ftype,
                                st.st_size,
                                st.st_mtime,
                                ext_txt,
                                now_str,
                                now_str,
                                csig,
                            ),
                        )
                        r_doc = conn.execute("SELECT id FROM documents WHERE rel_path = ?", (rel_file,)).fetchone()
                        if r_doc:
                            _sync_fts_doc(conn, r_doc["id"])
                    write_task_readme_file(conn, task_id, batch)
                    batch.commit(conn)
                    updated_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    res_task = serialize_task(conn, updated_row, include_refs=False, ws_root=ws_root)
            self._send_json({"ok": True, "task": res_task})
            return

        if path == "/api/docs/upload":
            category = sanitize_filename(body.get("category") or get_fallback_task_category())
            doc_role = body.get("doc_role") or "draft"
            tags = body.get("tags") or []
            files_list = body.get("files") or []
            if not files_list:
                raise IntakeError("请选择至少一个文件。")
            ws_root = get_workspace_root(cfg)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            prepared = []
            for fitem in files_list:
                fname, raw_bytes, _ = _decode_file_item_bytes(fitem)
                ext_txt, ftype = _extract_bytes_in_temp(fname, raw_bytes) if raw_bytes else ("", "")
                prepared.append((fname, raw_bytes, ext_txt, ftype, _bytes_content_sig(raw_bytes)))

            added_docs = []
            with DB_LOCK, _IntakeBatch() as batch:
                cat_dir = ensure_category_dir(ws_root, category, scope="task")
                with db_conn() as conn:
                    for fname, raw_bytes, ext_txt, ftype, csig in prepared:
                        dest = batch.save(cat_dir, fname, raw_bytes)
                        st = dest.stat()
                        if not ftype:
                            ext_txt, ftype = extract_document_text(dest)
                        rel_file = str(dest.relative_to(ws_root)).replace("\\", "/")
                        conn.execute(
                            """
                            INSERT INTO documents (
                                task_id, archive_id, record_id, filename, rel_path, category, doc_role, sub_folder,
                                file_type, file_size, mtime, extracted_text,
                                tags_json, is_starred, is_pinned, created_at, updated_at, content_hash
                            ) VALUES (NULL, NULL, NULL, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                            ON CONFLICT(rel_path) DO UPDATE SET
                                doc_role=excluded.doc_role,
                                file_size=excluded.file_size,
                                mtime=excluded.mtime,
                                extracted_text=excluded.extracted_text,
                                content_hash=excluded.content_hash,
                                updated_at=excluded.updated_at
                            """,
                            (
                                dest.name,
                                rel_file,
                                category,
                                doc_role,
                                ftype,
                                st.st_size,
                                st.st_mtime,
                                ext_txt,
                                json.dumps(tags, ensure_ascii=False),
                                1 if body.get("is_starred") else 0,
                                now_str,
                                now_str,
                                csig,
                            ),
                        )
                        row = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE rel_path = ?", (rel_file,)).fetchone()
                        if row:
                            _sync_fts_doc(conn, row["id"])
                            added_docs.append(serialize_doc_light(row, ws_root=ws_root))
                    batch.commit(conn)
            self._send_json({"ok": True, "documents": added_docs})
            return

        if path == "/api/tasks/batch":
            action = str(body.get("action") or "").strip()
            raw_ids = body.get("task_ids") or body.get("ids") or []
            if not isinstance(raw_ids, list) or any(not str(x).isascii() or not str(x).isdigit() or
                                                    len(str(x)) > 18 for x in raw_ids):
                self._send_json({"error": "请重新选择事项"}, status=400)
                return
            task_ids = list(dict.fromkeys(int(x) for x in raw_ids))
            if not task_ids and action != "undo_archive":
                self._send_json({"error": "请选择至少一条待办事项"}, status=400)
                return
            if action in ("archive", "undo_archive"):
                try:
                    result = _archive_task_batch(cfg, body, task_ids)
                except IntakeWriteError as exc:
                    raise ReadmeConflict("批量操作未完成，请核对本地目录和写入权限后再试。") from exc
                self._send_json(result)
                return
            if action == "collapse_page":
                if len(task_ids) > _TASK_PAGE_SIZE or not isinstance(body.get("is_collapsed"), bool):
                    self._send_json({"error": "请指定当前页事项和折叠状态"}, status=400)
                    return
                ids = list(dict.fromkeys(task_ids))
                with DB_LOCK, db_conn() as conn:
                    # 仅保存视图偏好，不触发业务改名、更新时间、日程联动或重写说明。
                    rows = conn.executemany("UPDATE tasks SET is_collapsed=? WHERE id=?",
                                            [(int(body["is_collapsed"]), tid) for tid in ids])
                    if rows.rowcount != len(ids):
                        conn.rollback()
                        self._send_json({"error": "事项已变化，请刷新后重试"}, status=409)
                        return
                    conn.commit()
                self._send_json({"ok": True, "updated": len(ids)})
                return
            ws_root = get_workspace_root(cfg)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            updated = 0
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    _check_batch_targets(conn, task_ids, body.get("expected_tasks"))
                    for tid in task_ids:
                        t = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
                        if not t:
                            continue
                        if action in ("reopen", "move_category", "set_priority"):
                            t = _before_readme_edit(conn, "tasks", t, {})
                        if action == "reopen":
                            new_cat, new_rel = _move_task_folder_to_category(
                                conn, ws_root, tid, t["category"], new_status="in_progress",
                                prefix_archived=bool(cfg.get("prefix_archived_folder")), batch=batch,
                            )
                            conn.execute(
                                "UPDATE tasks SET status='in_progress', completed_at='', folder_rel_path=?, updated_at=? WHERE id=?",
                                (new_rel, now_str, tid),
                            )
                            sync_schedules_on_task_status_change(conn, tid, t["status"], "in_progress")
                            write_task_readme_file(conn, tid, batch)
                            updated += 1
                        elif action == "move_category":
                            target_cat = sanitize_filename(str(body.get("category") or "").strip())
                            if target_cat and target_cat not in RESERVED_TOP_DIRS:
                                new_cat, new_rel = _move_task_folder_to_category(
                                    conn, ws_root, tid, target_cat,
                                    prefix_archived=bool(cfg.get("prefix_archived_folder")), batch=batch,
                                )
                                conn.execute(
                                    "UPDATE tasks SET category=?, folder_rel_path=?, updated_at=? WHERE id=?",
                                    (new_cat, new_rel, now_str, tid),
                                )
                                write_task_readme_file(conn, tid, batch)
                                updated += 1
                        elif action == "pin":
                            conn.execute("UPDATE tasks SET is_pinned = 1, updated_at = ? WHERE id = ?", (now_str, tid))
                            updated += 1
                        elif action == "unpin":
                            conn.execute("UPDATE tasks SET is_pinned = 0, updated_at = ? WHERE id = ?", (now_str, tid))
                            updated += 1
                        elif action == "set_priority":
                            prio = str(body.get("priority") or "").strip()
                            if prio in ("普通", "重要", "紧急"):
                                conn.execute("UPDATE tasks SET priority = ?, updated_at = ? WHERE id = ?", (prio, now_str, tid))
                                write_task_readme_file(conn, tid, batch)
                                updated += 1
                        elif action == "delete":
                            if body.get("delete_disk") is True:
                                for d_r in _isolate_owned_directory(batch, conn, ws_root, t, "task_id"):
                                    _delete_fts_doc(conn, d_r["id"])
                                conn.execute("DELETE FROM documents WHERE task_id = ?", (tid,))
                            else:
                                # 仅移除事项时，保留本地说明及所有原件。
                                conn.execute("UPDATE documents SET task_id = NULL, sub_folder = '' WHERE task_id = ?", (tid,))
                            cleanup_schedules_on_task_delete(conn, tid)
                            conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
                            updated += 1
                    batch.commit(conn)
            self._send_json({"ok": True, "updated_count": updated, **batch.recovery_result()})
            return

        if path == "/api/docs/batch":
            doc_ids = [int(x) for x in (body.get("doc_ids") or body.get("ids") or []) if str(x).isdigit()]
            action = str(body.get("action") or "").strip()
            ws_root = get_workspace_root(cfg)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if not doc_ids:
                self._send_json({"error": "请先勾选至少一份文件"}, status=400)
                return

            updated_count = 0
            affected_task_ids = set()
            affected_archive_ids = set()
            affected_record_ids = set()
            skipped_library: List[str] = []
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库已变更，未开始批量操作。")
                    conn.execute("BEGIN IMMEDIATE")
                    for did in doc_ids:
                        row = conn.execute("SELECT * FROM documents WHERE id = ?", (did,)).fetchone()
                        if not row:
                            continue
                        if action == "move_category":
                            if row["archive_id"] is not None or row["record_id"] is not None:
                                skipped_library.append(str(row["filename"] or did))
                                continue
                            target_cat = sanitize_filename(body.get("category") or row["category"])
                            if target_cat != row["category"]:
                                if row["task_id"] is not None:
                                    new_cat_val, new_rel_folder = _move_task_folder_to_category(
                                        conn, ws_root, int(row["task_id"]), target_cat,
                                        prefix_archived=bool(cfg.get("prefix_archived_folder")), batch=batch,
                                    )
                                    conn.execute(
                                        "UPDATE tasks SET category = ?, folder_rel_path = ?, updated_at = ? WHERE id = ?",
                                        (new_cat_val, new_rel_folder, now_str, int(row["task_id"])),
                                    )
                                    affected_task_ids.add(int(row["task_id"]))
                                else:
                                    old_abs = ws_root / row["rel_path"]
                                    if not old_abs.is_file() or old_abs.is_symlink() or not _is_safe_subpath(old_abs, ws_root):
                                        raise ReadmeConflict("有文件已移走或不可用，未处理整批。请刷新后重试。")
                                    target_dir = ensure_category_dir(ws_root, target_cat, scope="task", batch=batch)
                                    new_abs = resolve_unique_dest_path(target_dir, row["filename"])
                                    batch.move(old_abs, new_abs)
                                    new_rel = new_abs.relative_to(ws_root).as_posix()
                                    conn.execute(
                                        "UPDATE documents SET category = ?, rel_path = ?, filename = ?, updated_at = ? WHERE id = ?",
                                        (target_cat, new_rel, Path(new_rel).name, now_str, did),
                                    )
                                    _sync_fts_doc(conn, did)
                                updated_count += 1
                        elif action == "move_to_folder":
                            if row["task_id"] is None:
                                continue
                            t_row = conn.execute("SELECT folder_rel_path FROM tasks WHERE id = ?", (int(row["task_id"]),)).fetchone()
                            if not t_row or not t_row["folder_rel_path"]:
                                continue
                            raw_sf = str(body.get("sub_folder") or "").strip()
                            target_sf = sanitize_filename(raw_sf) if raw_sf else ""
                            task_folder = ws_root / t_row["folder_rel_path"]
                            target_dir = (task_folder / target_sf) if target_sf else task_folder
                            if (task_folder.is_symlink() or not _is_safe_subpath(task_folder, ws_root)
                                    or not task_folder.is_dir() or target_dir.is_symlink()
                                    or not _is_safe_subpath(target_dir, task_folder)):
                                raise ReadmeConflict("事项目录已变化，请刷新核对。")
                            batch.directory(target_dir)
                            if target_sf:
                                gk = target_dir / ".gitkeep"
                                if not gk.exists() and not gk.is_symlink():
                                    batch.create(gk, b"")
                            old_abs = ws_root / row["rel_path"]
                            if not old_abs.is_file() or old_abs.is_symlink() or not _is_safe_subpath(old_abs, task_folder):
                                raise ReadmeConflict("有文件已移走或不可用，未处理整批。")
                            new_rel = row["rel_path"]
                            new_fname = row["filename"]
                            if old_abs.parent.resolve() != target_dir.resolve():
                                dest_abs = resolve_unique_dest_path(target_dir, row["filename"])
                                batch.move(old_abs, dest_abs)
                                new_fname = dest_abs.name
                                new_rel = dest_abs.relative_to(ws_root).as_posix()
                            new_role = "draft" if target_sf else row["doc_role"]
                            conn.execute(
                                "UPDATE documents SET filename = ?, rel_path = ?, sub_folder = ?, doc_role = ?, updated_at = ? WHERE id = ?",
                                (new_fname, new_rel, target_sf, new_role, now_str, did),
                            )
                            _sync_fts_doc(conn, did)
                            affected_task_ids.add(int(row["task_id"]))
                            updated_count += 1
                        elif action == "add_tags":
                            new_tags_in = [str(t).strip() for t in (body.get("tags") or []) if str(t).strip()]
                            curr_tags = json.loads(row["tags_json"] or "[]")
                            for nt in new_tags_in:
                                if nt not in curr_tags:
                                    curr_tags.append(nt)
                            conn.execute(
                                "UPDATE documents SET tags_json = ?, updated_at = ? WHERE id = ?",
                                (json.dumps(curr_tags, ensure_ascii=False), now_str, did),
                            )
                            _sync_fts_doc(conn, did)
                            updated_count += 1
                        elif action == "remove_tags":
                            rem_set = {str(t).strip() for t in (body.get("tags") or []) if str(t).strip()}
                            curr_tags = json.loads(row["tags_json"] or "[]")
                            new_tags = [t for t in curr_tags if t not in rem_set]
                            conn.execute(
                                "UPDATE documents SET tags_json = ?, updated_at = ? WHERE id = ?",
                                (json.dumps(new_tags, ensure_ascii=False), now_str, did),
                            )
                            _sync_fts_doc(conn, did)
                            updated_count += 1
                        elif action == "star":
                            val = 1 if body.get("value", True) else 0
                            conn.execute("UPDATE documents SET is_starred = ?, updated_at = ? WHERE id = ?", (val, now_str, did))
                            updated_count += 1
                        elif action in ("change_role", "set_role"):
                            new_role = body.get("doc_role") or body.get("role") or "draft"
                            conn.execute(
                                "UPDATE documents SET doc_role = ?, role_locked = 1, updated_at = ? WHERE id = ?",
                                (new_role, now_str, did),
                            )
                            if row["task_id"]:
                                affected_task_ids.add(int(row["task_id"]))
                            updated_count += 1
                        elif action == "delete":
                            if body.get("delete_disk") is True:
                                batch.isolate(ws_root, row["rel_path"])
                            else:
                                _detach_from_sync(conn, "documents", row)
                            conn.execute("DELETE FROM documents WHERE id = ?", (did,))
                            _delete_fts_doc(conn, did)
                            if row["task_id"]:
                                affected_task_ids.add(int(row["task_id"]))
                            if row["archive_id"]:
                                affected_archive_ids.add(int(row["archive_id"]))
                            if row["record_id"]:
                                _reselect_record_primary_doc(conn, int(row["record_id"]), did)
                                affected_record_ids.add(int(row["record_id"]))
                            updated_count += 1

                    for tid_a in affected_task_ids:
                        write_task_readme_file(conn, tid_a, batch)
                    for aid_a in affected_archive_ids:
                        write_archive_readme_file(conn, aid_a, batch)
                    for rid_a in affected_record_ids:
                        write_record_readme_file(conn, rid_a, batch)
                    batch.commit(conn)
            if skipped_library and updated_count == 0:
                self._send_json({
                    "ok": False,
                    "error": "资料库附件不可直接搬移到业务分类，请回资料库移动整个资料包，或使用暂存/复制功能",
                    "skipped_library": skipped_library,
                }, status=400)
                return
            self._send_json({"ok": True, "updated_count": updated_count, "skipped_library": skipped_library,
                             **batch.recovery_result()})
            return

        if path == "/api/docs/scan-local-dir":
            if not self._is_localhost():
                self._send_json({"error": "安全限制：仅允许本机操作本地目录扫描"}, status=403)
                return
            src_dir_str = str(body.get("source_dir") or "").strip()
            target_cat = sanitize_filename(body.get("category") or get_fallback_task_category())
            smart_auto_cat = bool(body.get("smart_auto_category", False))
            if not src_dir_str:
                self._send_json({"error": "请输入本机文件夹路径"}, status=400)
                return
            src_dir = Path(src_dir_str).expanduser().resolve()
            if not src_dir.exists() or not src_dir.is_dir():
                self._send_json({"error": f"本机目录不存在: {src_dir}"}, status=400)
                return

            ws_root = get_workspace_root(cfg)
            depot = ws_root / _DELETION_RECOVERY_DIR
            if src_dir == depot or depot in src_dir.parents:
                raise IntakeError("隔离区不作为工作台导入来源。请先在本机核对原件及清单。", 409)
            avail_cats = list_physical_categories(scope="task")
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            allowed_exts = {".docx", ".doc", ".wps", ".ofd", ".pdf", ".txt", ".md", ".xlsx", ".xls", ".csv", ".pptx", ".ppt", ".et", ".dps"}

            # 锁外扫描与提取文本（跳过符号链接防逃逸/死循环）
            scanned_items = []
            for f in _walk_historical_import(src_dir, depot):
                if f.suffix.lower() not in allowed_exts:
                    continue
                try:
                    raw_bytes = f.read_bytes()
                    ext_txt, ftype = _extract_bytes_in_temp(f.name, raw_bytes) if raw_bytes else ("", "")
                    csig = _bytes_content_sig(raw_bytes)
                    rel_parts = list(f.relative_to(src_dir).parts[:-1])
                    sub_tags = [pt for pt in rel_parts if pt and not pt.startswith(".")]
                    chosen_cat = match_best_category(f"{f.name} {ext_txt[:400]}", avail_cats) if smart_auto_cat else target_cat
                    scanned_items.append((f, raw_bytes, ext_txt, ftype, csig, sub_tags, chosen_cat))
                except Exception as e:
                    logger.warning("scan-local-dir failed on %s: %s", f, e)

            imported_count = matched_count = 0
            with _SYNC_RUNNING_LOCK, DB_LOCK, _IntakeBatch() as batch, db_conn() as conn:
                if get_workspace_root() != ws_root:
                    raise WorkspaceUnavailable("资料库已切换，历史公文尚未导入。")
                conn.execute("BEGIN IMMEDIATE")
                for f, raw_bytes, ext_txt, ftype, csig, sub_tags, chosen_cat in scanned_items:
                    directory = ensure_category_dir(ws_root, chosen_cat, scope="task", batch=batch)
                    # Same-name same-content hits reuse the indexed original; don't copy over it.
                    target_f = batch.save(directory, f.name, raw_bytes)
                    rel_file = target_f.relative_to(ws_root).as_posix()
                    old = conn.execute("SELECT id,tags_json,extracted_text,content_hash,file_type,file_size,mtime "
                                       "FROM documents WHERE rel_path=?", (rel_file,)).fetchone()
                    st = target_f.stat()
                    if old is not None:
                        updated_tags = _merge_scan_tags(old["tags_json"], sub_tags)
                        if (old["tags_json"], old["extracted_text"], old["content_hash"], old["file_type"],
                                old["file_size"], old["mtime"]) != (updated_tags, ext_txt, csig, ftype, st.st_size, st.st_mtime):
                            conn.execute("UPDATE documents SET tags_json=?,extracted_text=?,content_hash=?,file_type=?,"
                                         "file_size=?,mtime=?,updated_at=? WHERE id=?",
                                         (updated_tags, ext_txt, csig, ftype, st.st_size, st.st_mtime, now_str, old["id"]))
                            _sync_fts_doc(conn, old["id"])
                        matched_count += 1
                        continue
                    role = infer_doc_role(target_f.name, ext_txt[:300], in_task_folder=False, cat_name=chosen_cat)
                    cur = conn.execute(
                        "INSERT INTO documents(filename,rel_path,category,doc_role,file_type,file_size,mtime,extracted_text,"
                        "tags_json,is_starred,created_at,updated_at,content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (target_f.name, rel_file, chosen_cat, role, ftype, st.st_size, st.st_mtime, ext_txt,
                         _merge_scan_tags("[]", sub_tags), int(role == "template"), now_str, now_str, csig),
                    )
                    _sync_fts_doc(conn, cur.lastrowid)
                    imported_count += 1
                batch.commit(conn)

            sync_stats = sync_filesystem(force=True)
            self._send_json({
                "ok": True,
                "imported_count": imported_count,
                "matched_count": matched_count,
                "sync_stats": sync_stats,
                "target_category": target_cat,
            })
            return

        m_totask = re.match(r"^/api/docs/(\d+)/to-task$", path)
        if m_totask:
            doc_id = int(m_totask.group(1))
            with DB_LOCK:
                with db_conn() as conn:
                    d_row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if not d_row:
                self._send_json({"error": "文件不存在"}, status=404)
                return
            ws_root = get_workspace_root(cfg)
            src_file = ws_root / d_row["rel_path"]
            task_obj = create_task_record({
                "raw_notice_text": d_row["extracted_text"] or "",
                "category": d_row["category"] if d_row["category"] in list_physical_categories("task") else get_fallback_task_category(),
                "source_channel": "上级来文",
                "auto_ai": True,
                "reuse_doc_id": doc_id if d_row["task_id"] is None and d_row["archive_id"] is None and d_row["record_id"] is None else None,
                "files": [
                    {
                        "filename": d_row["filename"],
                        "local_source_path": str(src_file),
                        "doc_role": "incoming",
                    }
                ],
                "_allow_local_path": True,
            })
            self._send_json({"ok": True, "task": task_obj})
            return

        if path == "/api/categories":
            cat_name = sanitize_filename(body.get("name") or "")
            scope = str(body.get("scope") or "task").strip()
            if not cat_name or cat_name in RESERVED_TOP_DIRS:
                self._send_json({"error": "分类目录名称无效"}, status=400)
                return
            ws_root = get_workspace_root(cfg)
            ensure_category_dir(ws_root, cat_name, scope=scope)
            self._send_json({
                "ok": True,
                "scope": scope,
                "categories": list_physical_categories(scope=scope),
            })
            return

        if path == "/api/recurring":
            title_tpl = str(body.get("title_template") or "").strip()
            if not title_tpl:
                self._send_json({"error": "规则标题模板不能为空"}, status=400)
                return
            try:
                freq, freq_value, offset_days = _recurring_values(body)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            chk_raw = body.get("checklist") or []
            norm_chk = []
            for idx, item in enumerate(chk_raw):
                if isinstance(item, str) and item.strip():
                    norm_chk.append({"id": f"chk_{idx+1}", "text": item.strip(), "done": False})
                elif isinstance(item, dict) and item.get("text"):
                    norm_chk.append({"id": f"chk_{idx+1}", "text": str(item["text"]).strip(), "done": False})
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with DB_LOCK:
                with db_conn() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        """
                        INSERT INTO recurring_rules (
                            title_template, category, source_channel, issuing_org, priority,
                            freq_type, freq_value, deadline_offset_days, summary, checklist_json,
                            enabled, last_spawned_period, last_spawned_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, '', '', ?)
                        """,
                        (
                            title_tpl,
                            sanitize_filename(body.get("category") or get_fallback_task_category()),
                            body.get("source_channel") or "上级来文",
                            body.get("issuing_org") or "",
                            body.get("priority") or "重要",
                            freq, freq_value, offset_days,
                            body.get("summary") or "",
                            json.dumps(norm_chk, ensure_ascii=False),
                            now_str,
                        ),
                    )
                    rid = cur.lastrowid
                    conn.commit()
            self._send_json({"ok": True, "id": rid})
            return

        m_spawn = re.match(r"^/api/recurring/(\d+)/spawn$", path)
        if m_spawn:
            rid = int(m_spawn.group(1))
            task_obj = spawn_task_from_recurring_rule(rid, force_manual=True)
            if not task_obj:
                self._send_json({"error": "规则不存在"}, status=404)
                return
            self._send_json({"ok": True, "task": task_obj, "already_spawned": bool(task_obj.get("already_spawned"))})
            return

        if path == "/api/ai/summary":
            try:
                with db_conn() as conn:
                    report = reports.snapshot(conn, body)
            except (ValueError, OverflowError):
                self._send_json({"error": "请选择有效的统计起止日期，或填写年月（如 2026年12月）。"}, status=400)
                return
            if (body.get("use_ai") is True or body.get("revision")) and body.get("revision") != report["revision"]:
                self._send_json({"error": "统计范围内有更新，请重新核对明细。"}, status=409)
                return
            raw = reports.markdown(report)
            draft = None
            if body.get("use_ai") is True and cfg.get("ai_api_base") and any(report["groups"].values()):
                with db_conn() as conn:
                    mem, _ = get_active_memory_prompt(conn, scope="report", ensure_tables=False)
                prompt = ("按给定台账整理工作摘要。每项事实标注原事项或存档编号。禁止推断未记录的进展、"
                          "报送、成效、数字和按期完成情况。区分本期数据和当前存量。")
                draft = call_openai_compatible_api(cfg, prompt + "\n" + (mem or ""), raw)
            self._send_json({"ok": True, "report": report, "raw_context": raw, "ai_used": bool(draft),
                             "summary_markdown": ("# 辅助初稿 · 待核对\n\n" + draft + "\n\n" if draft else "") + raw})
            return

        if path == "/api/settings":
            # 安全红线：workspace_root、xkl_gw_cli、agent_token 仅允许本机修改
            if not self._is_localhost():
                for restricted_k in ("workspace_root", "xkl_gw_cli", "agent_token"):
                    if restricted_k in body and body[restricted_k] is not None:
                        incoming_v = str(body[restricted_k]).strip()
                        current_v = str(cfg.get(restricted_k) or "").strip()
                        if (restricted_k == "agent_token" and incoming_v) or (restricted_k != "agent_token" and incoming_v != current_v):
                            self._send_json({"error": f"安全限制：仅本机可修改 {restricted_k}"}, status=403)
                            return

            allowed_general = ("default_org_name", "prefix_archived_folder", "ai_api_base", "ai_model", "lan_notice", "ip_whitelist")
            for k in allowed_general:
                if k in body and body[k] is not None:
                    cfg[k] = body[k]
            if self._is_localhost():
                for k in ("workspace_root", "xkl_gw_cli"):
                    if k in body and body[k] is not None:
                        cfg[k] = body[k]
                new_agent_tok = str(body.get("agent_token") or "").strip()
                if new_agent_tok:
                    cfg["agent_token"] = new_agent_tok
            for pwd_key in ("view_password", "edit_password", "ai_api_key"):
                val = str(body.get(pwd_key) or "").strip()
                if val:
                    cfg[pwd_key] = val
            try:
                _save_settings_with_workspace(cfg)
            except OSError:
                self._send_json({"error": "资料库或配置文件不可用，设置未生效。请检查路径和权限。"}, status=409)
                return
            self._send_json({"ok": True})
            return

        if path == "/api/demo/purge":
            can_view2, can_edit2 = self._check_auth()
            if not can_edit2:
                self._send_json({"error": "需要开启【主理人编辑模式】"}, status=403)
                return
            delete_disk = body.get("delete_disk", True) is True
            stats = purge_demo_data(delete_disk=delete_disk)
            recovery = {key: stats.pop(key) for key in ("recovery_id", "recovery_rel", "recovery_count") if key in stats}
            cfg2 = load_config()
            cfg2["seed_demo_done"] = True
            cfg2["demo_data_enabled"] = False
            save_config(cfg2)
            sync_filesystem(force=True)
            self._send_json({"ok": True, "purged": stats, **recovery})
            return

        # v3.3.5: AI 接口一键连通性测试
        if path == "/api/ai/test":
            test_cfg = dict(cfg)
            for k in ("ai_api_base", "ai_api_key", "ai_model"):
                if body.get(k):
                    test_cfg[k] = str(body[k]).strip()
            t0 = time.monotonic()
            ans = call_openai_compatible_api(
                test_cfg,
                "你是连通性测试助手。",
                "请仅回复 OK 二字。",
                temperature=0.0,
                timeout=12,
                max_tokens=16,
                retries=0,
            )
            ms = int((time.monotonic() - t0) * 1000)
            if ans:
                self._send_json({"ok": True, "reply": ans[:80], "latency_ms": ms, "model": test_cfg.get("ai_model", "")})
            else:
                from ai_engine import get_last_api_error
                self._send_json({"ok": False, "error": get_last_api_error() or "接口无响应", "latency_ms": ms}, status=200)
            return

        # v3.4.0: 日程安排 POST 接口
        if path == "/api/schedules":
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        created_sch = create_schedule(conn, body)
                        conn.commit()
                self._send_json({"ok": True, "schedule": created_sch})
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        m_sch_restore = re.match(r"^/api/schedules/(\d+)/restore$", path)
        if m_sch_restore:
            sid = int(m_sch_restore.group(1))
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        restored = restore_schedule(conn, sid)
                        conn.commit()
                self._send_json({"ok": True, "schedule": restored})
            except KeyError as e:
                self._send_json({"ok": False, "error": str(e)}, status=404)
            return

        m_sch_dup = re.match(r"^/api/schedules/(\d+)/duplicate$", path)
        if m_sch_dup:
            sid = int(m_sch_dup.group(1))
            shift_days = int(body.get("shift_days", 7)) if str(body.get("shift_days", "7")).lstrip("-").isdigit() else 7
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        dup = duplicate_schedule(conn, sid, shift_days=shift_days)
                        conn.commit()
                self._send_json({"ok": True, "schedule": dup})
            except (KeyError, ValueError) as e:
                self._send_json({"ok": False, "error": str(e)}, status=404 if isinstance(e, KeyError) else 400)
            return

        # v3.3.5: 透明常驻业务记忆与红头规则库 POST 接口
        if path == "/api/memories":
            ws_root = get_workspace_root(cfg)
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        res = upsert_memory(conn, body, ws_root=ws_root)
                        conn.commit()
                self._send_json(res)
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        m_mem_toggle = re.match(r"^/api/memories/([^/]+)/toggle$", path)
        if m_mem_toggle:
            key_or_id = urllib.parse.unquote(m_mem_toggle.group(1))
            ws_root = get_workspace_root(cfg)
            enabled_val = body.get("enabled") if "enabled" in body else None
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        res = toggle_memory(conn, key_or_id, enabled=enabled_val, ws_root=ws_root)
                        conn.commit()
                self._send_json(res)
            except KeyError as e:
                self._send_json({"ok": False, "error": str(e)}, status=404)
            return

        m_mem_approve = re.match(r"^/api/memories/([^/]+)/approve$", path)
        if m_mem_approve:
            key_or_id = urllib.parse.unquote(m_mem_approve.group(1))
            ws_root = get_workspace_root(cfg)
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        res = approve_memory(conn, key_or_id, ws_root=ws_root)
                        conn.commit()
                self._send_json(res)
            except KeyError as e:
                self._send_json({"ok": False, "error": str(e)}, status=404)
            return

        self._send_json({"error": f"未知接口: {path}"}, status=404)

    # ---------------- API PUT ----------------
    def handle_api_put(self, path: str) -> None:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(getattr(self, "path", "")).query)
        can_view, can_edit = self._check_auth()
        if not can_edit:
            self._send_json({"error": "需要开启【主理人编辑模式】"}, status=403)
            return

        body = self._read_json_body()
        cfg = load_config()
        ws_root = get_workspace_root(cfg)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if path == "/api/categories":
            scope = str(body.get("scope") or "task").strip()
            old_name = sanitize_filename(body.get("old_name") or "")
            new_name = sanitize_filename(body.get("new_name") or "")
            if not old_name or not new_name or old_name == new_name:
                self._send_json({"error": "请输入有效的新分类目录名"}, status=400)
                return

            if scope == "library_unified":
                moves = []
                for sc, root_dn in (("archive", ARCHIVE_ROOT_DIRNAME), ("record", RECORD_ROOT_DIRNAME)):
                    od = ws_root / root_dn / old_name
                    nd = ws_root / root_dn / new_name
                    if od.exists():
                        moves.append((sc, od, nd))
                if not moves:
                    self._send_json({"error": "原资料分类目录不存在"}, status=404)
                    return
                with _multi_category_move_transaction(ws_root, moves) as (conn, maps_by_scope):
                    for sc, mappings in maps_by_scope.items():
                        _rename_library_category_rows(conn, ws_root, sc, old_name, new_name, now_str, mappings)
                self._send_json({
                    "ok": True,
                    "scope": scope,
                    "archive_categories": list_physical_categories(scope="archive"),
                    "record_categories": list_physical_categories(scope="record"),
                })
                return

            if scope == "archive":
                base_dir = ws_root / ARCHIVE_ROOT_DIRNAME
            elif scope == "record":
                base_dir = ws_root / RECORD_ROOT_DIRNAME
            else:
                base_dir = ws_root

            if scope not in ("task", "archive", "record") or (scope == "task" and (old_name in RESERVED_TOP_DIRS or new_name in RESERVED_TOP_DIRS)):
                self._send_json({"error": "系统保留目录不可重命名或覆盖"}, status=400)
                return
            old_dir = base_dir / old_name
            new_dir = base_dir / new_name
            if not old_dir.exists():
                self._send_json({"error": "原分类目录不存在"}, status=404)
                return

            with _category_move_transaction(ws_root, old_dir, new_dir) as (conn, moved_mappings):
                if scope in ("archive", "record"):
                    _rename_library_category_rows(conn, ws_root, scope, old_name, new_name, now_str, moved_mappings)
                else:
                    for tr in conn.execute("SELECT id, folder_rel_path FROM tasks WHERE category = ?", (old_name,)).fetchall():
                        nrel = _checked_category_path(ws_root, tr["folder_rel_path"] or "", moved_mappings)
                        conn.execute("UPDATE tasks SET category = ?, folder_rel_path = ?, updated_at = ? WHERE id = ?", (new_name, nrel, now_str, tr["id"]))
                    for dr in conn.execute("SELECT id, filename, rel_path FROM documents WHERE archive_id IS NULL AND record_id IS NULL AND category = ?", (old_name,)).fetchall():
                        nrel = _checked_category_path(ws_root, dr["rel_path"] or "", moved_mappings)
                        nfname = Path(nrel).name if nrel else dr["filename"]
                        conn.execute("UPDATE documents SET category = ?, rel_path = ?, filename = ?, updated_at = ? WHERE id = ?", (new_name, nrel, nfname, now_str, dr["id"]))
                        _sync_fts_doc(conn, dr["id"])
                    conn.execute("UPDATE recurring_rules SET category = ? WHERE category = ?", (new_name, old_name))
            self._send_json({"ok": True, "scope": scope, "categories": list_physical_categories(scope=scope)})
            return

        # v3.3.0: 重命名任务「我写的材料」单层子文件夹
        m_tfolders_put = re.match(r"^/api/tasks/(\d+)/folders$", path)
        if m_tfolders_put:
            task_id = int(m_tfolders_put.group(1))
            old_raw = str(body.get("old_name") or "").strip()
            new_raw = str(body.get("new_name") or "").strip()
            if not old_raw or not new_raw or old_raw.startswith(".") or new_raw.startswith("."):
                self._send_json({"error": "请输入有效的原/新子文件夹名称"}, status=400)
                return
            old_sf = sanitize_filename(old_raw)
            new_sf = sanitize_filename(new_raw)
            if old_sf == new_sf:
                self._send_json({"error": "新旧子文件夹名称相同"}, status=400)
                return
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未修改事项。")
                    t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if not t_row:
                        self._send_json({"error": "事项不存在"}, status=404)
                        return
                    task_folder = ws_root / t_row["folder_rel_path"]
                    old_dir = task_folder / old_sf
                    new_dir = task_folder / new_sf
                    if (task_folder.is_symlink() or not _is_safe_subpath(task_folder, ws_root)
                            or task_folder.resolve() == ws_root or old_dir.is_symlink() or new_dir.is_symlink()
                            or not _is_safe_subpath(old_dir, task_folder) or not _is_safe_subpath(new_dir, task_folder)):
                        self._send_json({"error": "非法子文件夹路径"}, status=400)
                        return
                    if not old_dir.exists() or not old_dir.is_dir():
                        self._send_json({"error": f"子文件夹【{old_sf}】不存在"}, status=404)
                        return
                    if new_dir.exists():
                        self._send_json({"error": f"目标子文件夹【{new_sf}】已存在"}, status=409)
                        return
                    batch.move(old_dir, new_dir)
                    old_prefix = f"{t_row['folder_rel_path'].rstrip('/')}/{old_sf}/"
                    new_prefix = f"{t_row['folder_rel_path'].rstrip('/')}/{new_sf}/"
                    for dr in conn.execute("SELECT id, rel_path FROM documents WHERE task_id = ?", (task_id,)).fetchall():
                        orp = dr["rel_path"] or ""
                        if not orp.startswith(old_prefix):
                            continue
                        nrp = new_prefix + orp[len(old_prefix):]
                        conn.execute(
                            "UPDATE documents SET rel_path = ?, sub_folder = ?, updated_at = ? WHERE id = ?",
                            (nrp, new_sf, now_str, dr["id"]),
                        )
                        _sync_fts_doc(conn, dr["id"])
                    write_task_readme_file(conn, task_id, batch)
                    batch.commit(conn)
                    u_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    res_task = serialize_task(conn, u_row, include_refs=False, ws_root=ws_root)
            self._send_json({"ok": True, "old_name": old_sf, "new_name": new_sf, "task": res_task})
            return

        m_arch = re.match(r"^/api/archives/(\d+)$", path)
        if m_arch:
            aid = int(m_arch.group(1))
            with DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    row = conn.execute("SELECT * FROM archives WHERE id = ?", (aid,)).fetchone()
                    if not row:
                        self._send_json({"error": "资料存档包不存在"}, status=404)
                        return
                    if body.get("expected_revision") is not None and body["expected_revision"] != _archive_revision(row):
                        raise IntakeError("资料已在其他窗口更新，当前输入已保留。", 409)
                    a = dict(_before_readme_edit(conn, "archives", row, body))
                    new_title = sanitize_filename(body.get("title") if body.get("title") is not None else a["title"])
                    new_date = str(body.get("archive_date") if body.get("archive_date") is not None else a["archive_date"]).strip()
                    new_cat = sanitize_filename(body.get("category") if body.get("category") is not None else a["category"])
                    # 原有同名分类不自动变成随手存，只有明确新建的条目才排除在汇总外。
                    quick = bool(body.get("is_quick", bool(a["is_quick"]) and new_cat == a["category"]))
                    links = []
                    for field, table in (("linked_task_id", "tasks"), ("linked_record_id", "important_records")):
                        value = body.get(field, a.get(field))
                        try:
                            ident = int(value) if value else None
                        except (ValueError, TypeError):
                            raise IntakeError("请选择有效的关联对象。")
                        if ident is not None and not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (ident,)).fetchone():
                            raise IntakeError("关联对象已移除，请刷新后重新选择", 409)
                        links.append(ident)
                    new_notes = str(body.get("notes_md") if body.get("notes_md") is not None else a["notes_md"])
                    new_pinned = 1 if body.get("is_pinned", bool(a["is_pinned"])) else 0
                    if "tags" in body:
                        raw_t = body["tags"]
                        new_tags = [t.strip() for t in re.split(r"[\s,，、;；]+", raw_t) if t.strip()] if isinstance(raw_t, str) else [str(t).strip() for t in (raw_t or []) if str(t).strip()]
                    else:
                        new_tags = json.loads(a["tags_json"] or "[]")

                    old_rel = a["folder_rel_path"]
                    new_rel = old_rel
                    old_abs = ws_root / old_rel
                    target_cat_dir = ensure_category_dir(ws_root, new_cat, scope="archive")
                    folder_leaf = sanitize_filename(f"{new_date}_{new_title}" if quick or not re.match(r"^\d{4}-\d{2}-\d{2}", new_title) else new_title)
                    new_abs = target_cat_dir / _bounded_component(folder_leaf, dest_dir=target_cat_dir)
                    changed = (new_title, new_date, new_cat) != (a["title"], a["archive_date"], a["category"])
                    if changed and not old_abs.is_dir():
                        raise IntakeError("资料目录不存在，请先同步本地资料", 409)
                    if changed and old_abs.resolve() != new_abs.resolve():
                        counter = 2
                        while new_abs.exists() and new_abs.resolve() != old_abs.resolve():
                            new_abs = target_cat_dir / _bounded_component(folder_leaf, counter=counter, dest_dir=target_cat_dir)
                            counter += 1
                        batch.move(old_abs, new_abs)
                        new_rel = str(new_abs.relative_to(ws_root)).replace("\\", "/")
                        for dr in conn.execute("SELECT id, rel_path FROM documents WHERE archive_id = ?", (aid,)).fetchall():
                            if dr["rel_path"].startswith(old_rel + "/"):
                                u_rel = new_rel + dr["rel_path"][len(old_rel):]
                                conn.execute(
                                    "UPDATE documents SET rel_path = ?, category = ?, updated_at = ? WHERE id = ?",
                                    (u_rel, new_cat, now_str, dr["id"]),
                                )
                                _sync_fts_doc(conn, int(dr["id"]))

                    conn.execute(
                        """
                        UPDATE archives SET
                            title = ?, archive_date = ?, category = ?, notes_md = ?,
                            tags_json = ?, is_pinned = ?, folder_rel_path = ?, updated_at = ?,
                            is_quick = ?, linked_task_id = ?, linked_record_id = ?
                        WHERE id = ?
                        """,
                        (
                            new_title,
                            new_date,
                            new_cat,
                            new_notes,
                            json.dumps(new_tags, ensure_ascii=False),
                            new_pinned,
                            new_rel,
                            now_str,
                            int(quick),
                            *links,
                            aid,
                        ),
                    )
                    if write_archive_readme_file(conn, aid, batch) is False:
                        raise ReadmeConflict("本地纪要已变化，未覆盖。请同步后重试。")
                    batch.commit(conn)
                    u_row = conn.execute("SELECT * FROM archives WHERE id = ?", (aid,)).fetchone()
                    res_arch = serialize_archive(conn, u_row, ws_root=ws_root)
            self._send_json({"ok": True, "archive": res_arch})
            return

        m_rec_put = re.match(r"^/api/records/(\d+)$", path)
        if m_rec_put:
            rid = int(m_rec_put.group(1))
            body["_allow_local_path"] = self._is_localhost()
            try:
                body["_light_response"] = qs.get("light") == ["1"]
                updated = upsert_important_record(body, record_id=rid)
            except RecordMissingError as err:
                self._send_json({"error": str(err)}, status=404)
                return
            except RecordConflictError as err:
                self._send_json({"error": str(err)}, status=409)
                return
            self._send_json({"ok": True, "record": updated})
            return

        m_rec = re.match(r"^/api/recurring/(\d+)$", path)
        if m_rec:
            rid = int(m_rec.group(1))
            with DB_LOCK:
                with db_conn() as conn:
                    row = conn.execute("SELECT * FROM recurring_rules WHERE id = ?", (rid,)).fetchone()
                    if not row:
                        self._send_json({"error": "规则不存在"}, status=404)
                        return
                    r_curr = dict(row)
                    try:
                        freq, freq_value, offset_days = _recurring_values(body, r_curr)
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, status=400)
                        return
                    enabled_val = 1 if body.get("enabled", bool(r_curr["enabled"])) else 0
                    chk_json = r_curr["checklist_json"]
                    if "checklist" in body and isinstance(body["checklist"], list):
                        norm_chk = [
                            {"id": f"chk_{i+1}", "text": (x.get("text") if isinstance(x, dict) else str(x)).strip(), "done": False}
                            for i, x in enumerate(body["checklist"])
                            if (x.get("text") if isinstance(x, dict) else str(x)).strip()
                        ]
                        chk_json = json.dumps(norm_chk, ensure_ascii=False)
                    conn.execute(
                        """
                        UPDATE recurring_rules SET
                            title_template = ?,
                            category = ?,
                            source_channel = ?,
                            issuing_org = ?,
                            priority = ?,
                            freq_type = ?,
                            freq_value = ?,
                            deadline_offset_days = ?,
                            summary = ?,
                            checklist_json = ?,
                            enabled = ?
                        WHERE id = ?
                        """,
                        (
                            body.get("title_template") or r_curr["title_template"],
                            sanitize_filename(body.get("category") or r_curr["category"]),
                            body.get("source_channel", r_curr["source_channel"]),
                            body.get("issuing_org", r_curr["issuing_org"]),
                            body.get("priority", r_curr["priority"]),
                            freq, freq_value, offset_days,
                            body.get("summary", r_curr["summary"]),
                            chk_json,
                            enabled_val,
                            rid,
                        ),
                    )
                    conn.commit()
            self._send_json({"ok": True})
            return

        m_task = re.match(r"^/api/tasks/(\d+)$", path)
        if m_task:
            task_id = int(m_task.group(1))
            if "deadline" in body and body["deadline"] is not None:
                try:
                    body["deadline"] = normalize_task_deadline(body["deadline"])
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                    return
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未修改事项。")
                    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if not row:
                        self._send_json({"error": "事项不存在"}, status=404)
                        return

                    op = body.get("operation_id")
                    if op is not None:
                        if not isinstance(op, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", op):
                            self._send_json({"error": "操作号无效"}, status=400)
                            return
                        conn.execute("BEGIN IMMEDIATE")
                        prior = conn.execute("SELECT * FROM task_write_receipts WHERE operation_id=?", (op,)).fetchone()
                        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                        if not row:
                            self._send_json({"error": "事项已移除"}, status=404)
                            return
                        if prior:
                            if prior["task_id"] != task_id or prior["payload_hash"] != reports.signature(body):
                                self._send_json({"error": "操作号已用于其他内容"}, status=409)
                                return
                            self._send_json({"ok":True, "task":serialize_task(conn, row, include_refs=False),
                                             "replayed":True})
                            return

                    t = dict(_before_readme_edit(conn, "tasks", row, body))
                    expected = body.get("expected_fields", {})
                    if not isinstance(expected, dict) or any(
                            k not in ("summary", "title", "deadline", "deadline_time", "status", "priority")
                            or (t.get(k) or "") != v for k, v in expected.items()):
                        self._send_json({"error": "事项已变更，请刷新后核对。"}, status=409)
                        return
                    try:
                        deadline_time = reports.clock(body.get("deadline_time", t["deadline_time"])
                                                      if body.get("deadline", t["deadline"]) else "",
                                                      body.get("deadline", t["deadline"]))
                        tracking = t["followup_json"]
                        if "tracking" in body:
                            tracking = reports.revise_followup(conn, t, body, now_str)
                            if body["tracking"].get("action") == "receipt":
                                version = json.loads(tracking)["receipts"][0]
                                doc = conn.execute("SELECT rel_path FROM documents WHERE id=?", (version["id"],)).fetchone()
                                root = get_workspace_root(cfg)
                                file_path = root / doc["rel_path"]
                                if not _is_safe_subpath(file_path, root) or _file_content_sig(file_path) != version["content_hash"]:
                                    raise ValueError("定稿有改动或无法读取，请同步资料并刷新后再登记。")
                    except (TypeError, ValueError) as exc:
                        self._send_json({"error": str(exc)}, status=409 if "刷新" in str(exc) else 400)
                        return
                    new_title = sanitize_filename(body.get("title") if body.get("title") is not None else t["title"])
                    new_cat = sanitize_filename(body.get("category") if body.get("category") is not None else t["category"])
                    new_status = body.get("status") if body.get("status") is not None else t["status"]
                    new_collapsed = 1 if body.get("is_collapsed", bool(t.get("is_collapsed", 0))) else 0

                    completed_at = t.get("completed_at") or ""
                    if new_status == "archived" and t["status"] != "archived":
                        completed_at = now_str
                    elif new_status != "archived":
                        completed_at = ""

                    try:
                        progress_list = workbench_progress.apply(
                            json.loads(t["progress_json"] or "[]"),
                            task_id, body, datetime.now().strftime("%Y-%m-%d %H:%M"),
                        )
                    except workbench_progress.ProgressConflict as exc:
                        self._send_json({"error": str(exc)}, status=409)
                        return
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, status=400)
                        return

                    checklist = json.loads(t["checklist_json"] or "[]")
                    if "expected_checklist" in body and body["expected_checklist"] != checklist:
                        self._send_json({"error": "办理清单已变更，请刷新后核对。"}, status=409)
                        return
                    if "set_check" in body:
                        change = body["set_check"]
                        if not isinstance(change, dict) or not isinstance(change.get("done"), bool):
                            self._send_json({"error": "细项状态无效"}, status=400)
                            return
                        entry = next((c for c in checklist if c.get("id") == change.get("id")), None)
                        if not entry or entry.get("text") != change.get("text") or (
                                bool(entry.get("done")) != change.get("before")):
                            self._send_json({"error":"细项已变更，请刷新后核对。"}, status=409)
                            return
                        entry["done"] = change["done"]
                    elif body.get("toggle_check_id"):
                        cid = body["toggle_check_id"]
                        for item in checklist:
                            if item.get("id") == cid:
                                item["done"] = not bool(item.get("done"))
                    elif body.get("edit_check_item") and isinstance(body["edit_check_item"], dict):
                        ec = body["edit_check_item"]
                        cid = ec.get("id")
                        new_txt = str(ec.get("text") or "").strip()
                        if cid and new_txt:
                            for item in checklist:
                                if item.get("id") == cid:
                                    item["text"] = new_txt
                    elif body.get("delete_check_id"):
                        dcid = body["delete_check_id"]
                        checklist = [item for item in checklist if item.get("id") != dcid]
                    elif body.get("append_check_text"):
                        text = str(body["append_check_text"]).strip()
                        lines = text.splitlines() if body.get("split_lines") else [text]
                        stamp = time.time_ns()
                        for i, line in enumerate(lines):
                            if line.strip():
                                checklist.append({"id": f"chk_{stamp}_{i}", "text": line.strip(), "done": False})
                    elif body.get("clear_checklist"):
                        checklist = []
                    elif body.get("clear_done_checklist"):
                        checklist = [item for item in checklist if not item.get("done")]
                    elif isinstance(body.get("batch_delete_check_ids"), list):
                        del_set = set(str(x) for x in body["batch_delete_check_ids"])
                        checklist = [item for item in checklist if str(item.get("id")) not in del_set]
                    elif body.get("checklist") is not None:
                        raw_chk = body["checklist"]
                        if isinstance(raw_chk, list):
                            norm_chk = []
                            for idx_c, c_it in enumerate(raw_chk):
                                if isinstance(c_it, dict) and str(c_it.get("text") or "").strip():
                                    norm_chk.append({
                                        "id": str(c_it.get("id") or f"chk_{idx_c+1}"),
                                        "text": str(c_it["text"]).strip(),
                                        "done": bool(c_it.get("done", False)),
                                    })
                                elif isinstance(c_it, str) and c_it.strip():
                                    norm_chk.append({"id": f"chk_{idx_c+1}", "text": c_it.strip(), "done": False})
                            checklist = norm_chk

                    new_cat, new_rel_folder = _move_task_folder_to_category(
                        conn,
                        ws_root,
                        task_id,
                        new_cat,
                        new_title=new_title,
                        new_status=new_status,
                        prefix_archived=bool(cfg.get("prefix_archived_folder")), batch=batch,
                    )

                    conn.execute(
                        """
                        UPDATE tasks SET
                            title = ?,
                            source_channel = ?,
                            doc_number = ?,
                            issuing_org = ?,
                            priority = ?,
                            deadline = ?,
                            category = ?,
                            summary = ?,
                            raw_notice_text = ?,
                            checklist_json = ?,
                            progress_json = ?,
                            status = ?,
                            is_pinned = ?,
                            is_collapsed = ?,
                            completed_at = ?,
                            folder_rel_path = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            new_title,
                            body.get("source_channel", t["source_channel"]),
                            body.get("doc_number", t["doc_number"]),
                            body.get("issuing_org", t["issuing_org"]),
                            body.get("priority", t["priority"]),
                            body.get("deadline", t["deadline"]),
                            new_cat,
                            body.get("summary", t["summary"]),
                            body.get("raw_notice_text", t["raw_notice_text"]),
                            json.dumps(checklist, ensure_ascii=False),
                            json.dumps(progress_list, ensure_ascii=False),
                            new_status,
                            1 if body.get("is_pinned", bool(t["is_pinned"])) else 0,
                            new_collapsed,
                            completed_at,
                            new_rel_folder,
                            now_str,
                            task_id,
                        ),
                    )
                    conn.execute("UPDATE tasks SET deadline_time=?,short_title=?,followup_json=? WHERE id=?",
                                 (deadline_time, str(body.get("short_title", t["short_title"]) or "").strip()[:120],
                                  tracking, task_id))
                    if op:
                        conn.execute("INSERT INTO task_write_receipts VALUES (?,?,?)",
                                     (op, task_id, reports.signature(body)))
                    if set(body) - {"is_pinned", "is_collapsed"}:
                        if write_task_readme_file(conn, task_id, batch) is False:
                            raise ReadmeConflict("本地说明在保存时发生变化，已保留原件。请先同步再重试。")
                    sync_schedules_on_task_status_change(conn, task_id, t["status"], new_status)
                    if body.get("deadline", t["deadline"]) != t["deadline"] or deadline_time != t["deadline_time"]:
                        _update_auto_deadline(conn, task_id, body.get("deadline", t["deadline"]), deadline_time, now_str)
                    batch.commit(conn)
                    updated_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    res_task = serialize_task(conn, updated_row, include_refs=False, ws_root=ws_root)
            self._send_json({"ok": True, "task": res_task})
            return

        m_doc = re.match(r"^/api/docs/(\d+)$", path)
        if m_doc:
            doc_id = int(m_doc.group(1))
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未保存文件。")
                    row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
                    if not row:
                        self._send_json({"error": "文件不存在"}, status=404)
                        return

                    d = dict(row)
                    old_abs = ws_root / d["rel_path"]
                    if not _is_safe_subpath(old_abs, ws_root) or old_abs.is_symlink():
                        raise ReadmeConflict("文件位置已变化，请同步后重试。")
                    new_filename = d["filename"]
                    if body.get("filename"):
                        if body.get("expected_filename", d["filename"]) != d["filename"] or not old_abs.is_file():
                            self._send_json({"error": "文件已改名或移走，请刷新后核对。"}, status=409)
                            return
                        clean = task_attachment_name if d["task_id"] is not None else sanitize_filename
                        new_filename = clean(body["filename"])
                    requested_category = body.get("category")
                    new_cat = sanitize_filename(requested_category or d["category"])
                    if d["archive_id"] is not None or d["record_id"] is not None:
                        table, owner_id = (
                            ("archives", d["archive_id"]) if d["archive_id"] is not None
                            else ("important_records", d["record_id"])
                        )
                        parent = conn.execute(
                            f"SELECT category, folder_rel_path FROM {table} WHERE id = ?", (owner_id,)
                        ).fetchone()
                        if parent is None:
                            raise ReadmeConflict("未找到文件所属的资料包，请同步后修改。")
                        if requested_category and new_cat not in (d["category"], parent["category"]):
                            raise IntakeError("附件分类随所属资料包，请在资料库移动整个资料包。", 409)
                        new_cat = parent["category"]
                        if not old_abs.is_file():
                            recovered = _reconcile_owned_doc_rel_path(conn, ws_root, d, parent["folder_rel_path"])
                            d["rel_path"] = recovered
                            old_abs = ws_root / recovered

                    new_role = body.get("doc_role") or d["doc_role"]
                    new_tags = body.get("tags") if body.get("tags") is not None else json.loads(d["tags_json"] or "[]")
                    new_starred = 1 if body.get("is_starred", bool(d["is_starred"])) else 0
                    new_pinned = 1 if body.get("is_pinned", bool(d["is_pinned"])) else 0
                    new_sub_folder = d.get("sub_folder") or ""
                    sf_requested = "sub_folder" in body
                    if sf_requested:
                        raw_sf = str(body.get("sub_folder") or "").strip()
                        new_sub_folder = sanitize_filename(raw_sf) if raw_sf else ""

                    if d["task_id"] is not None and new_cat != d["category"]:
                        moved_cat, moved_rel_folder = _move_task_folder_to_category(
                            conn, ws_root, int(d["task_id"]), new_cat, prefix_archived=bool(cfg.get("prefix_archived_folder")), batch=batch
                        )
                        conn.execute(
                            "UPDATE tasks SET category = ?, folder_rel_path = ?, updated_at = ? WHERE id = ?",
                            (moved_cat, moved_rel_folder, now_str, int(d["task_id"])),
                        )
                        row_refreshed = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
                        if row_refreshed:
                            d = dict(row_refreshed)
                            old_abs = ws_root / d["rel_path"]

                    new_rel_path = d["rel_path"]
                    if d["task_id"] is not None and sf_requested:
                        t_row_sf = conn.execute("SELECT folder_rel_path FROM tasks WHERE id = ?", (int(d["task_id"]),)).fetchone()
                        if t_row_sf and t_row_sf["folder_rel_path"]:
                            task_folder = ws_root / t_row_sf["folder_rel_path"]
                            target_dir = (task_folder / new_sub_folder) if new_sub_folder else task_folder
                            if (target_dir.is_symlink() or not _is_safe_subpath(target_dir, task_folder)
                                    or not _is_safe_subpath(task_folder, ws_root)):
                                raise IntakeError("非法子文件夹名称", 400)
                            if not old_abs.is_file():
                                raise ReadmeConflict("原件已移走，请同步后再移动。")
                            batch.directory(target_dir)
                            if new_sub_folder:
                                gk = target_dir / ".gitkeep"
                                if not gk.exists() and not gk.is_symlink():
                                    batch.create(gk, b"")
                            if old_abs.exists():
                                target_abs = target_dir / new_filename
                                if old_abs.resolve() != target_abs.resolve():
                                    target_abs = resolve_unique_dest_path(target_dir, new_filename)
                                    batch.move(old_abs, target_abs)
                                    new_filename = target_abs.name
                                    new_rel_path = str(target_abs.relative_to(ws_root)).replace("\\", "/")
                            if new_sub_folder and "doc_role" not in body:
                                new_role = "draft"
                    elif old_abs.exists():
                        if d["task_id"] is None and d["archive_id"] is None and d["record_id"] is None and (new_cat != d["category"] or new_filename != d["filename"]):
                            target_dir = ensure_category_dir(ws_root, new_cat, scope="task", batch=batch)
                            new_abs = target_dir / new_filename
                            if old_abs.resolve() != new_abs.resolve():
                                new_abs = resolve_unique_dest_path(target_dir, new_filename)
                                batch.move(old_abs, new_abs)
                                new_filename = new_abs.name
                                new_rel_path = str(new_abs.relative_to(ws_root)).replace("\\", "/")
                        elif new_filename != d["filename"]:
                            new_abs = old_abs.parent / new_filename
                            if old_abs.resolve() != new_abs.resolve():
                                new_abs = resolve_unique_dest_path(old_abs.parent, new_filename)
                                batch.move(old_abs, new_abs)
                                new_filename = new_abs.name
                                new_rel_path = str(new_abs.relative_to(ws_root)).replace("\\", "/")

                    lock_role = ("doc_role" in body or
                                 (d["task_id"] is not None and new_filename != d["filename"]))
                    conn.execute(
                        """
                        UPDATE documents SET
                            filename = ?,
                            rel_path = ?,
                            category = ?,
                            doc_role = ?,
                            sub_folder = ?,
                            role_locked = CASE WHEN ? THEN 1 ELSE role_locked END,
                            tags_json = ?,
                            is_starred = ?,
                            is_pinned = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            new_filename,
                            new_rel_path,
                            new_cat,
                            new_role,
                            new_sub_folder,
                            1 if lock_role else 0,
                            json.dumps(new_tags, ensure_ascii=False),
                            new_starred,
                            new_pinned,
                            now_str,
                            doc_id,
                        ),
                    )
                    _sync_fts_doc(conn, doc_id)
                    updated_task = None
                    if d["task_id"]:
                        write_task_readme_file(conn, d["task_id"], batch)
                        t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (d["task_id"],)).fetchone()
                        if t_row:
                            updated_task = serialize_task(conn, t_row, include_refs=False, ws_root=ws_root)
                    batch.commit(conn)
                    u_row = conn.execute(f"SELECT {DOC_LIGHT_COLS} FROM documents WHERE id = ?", (doc_id,)).fetchone()
                    res_doc = serialize_doc_light(u_row, ws_root=ws_root)
            self._send_json({"ok": True, "document": res_doc, "task": updated_task})
            return

        m_sch_put = re.match(r"^/api/schedules/(\d+)$", path)
        if m_sch_put:
            sid = int(m_sch_put.group(1))
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        updated_sch = update_schedule(conn, sid, body)
                        conn.commit()
                self._send_json({"ok": True, "schedule": updated_sch})
            except KeyError as e:
                self._send_json({"ok": False, "error": str(e)}, status=404)
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        m_mem_put = re.match(r"^/api/memories/([^/]+)$", path)
        if m_mem_put:
            key_or_id = urllib.parse.unquote(m_mem_put.group(1))
            payload = dict(body)
            if key_or_id.isdigit():
                payload["id"] = int(key_or_id)
            else:
                payload["mem_key"] = key_or_id
            ws_root = get_workspace_root(cfg)
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        res = upsert_memory(conn, payload, ws_root=ws_root)
                        conn.commit()
                self._send_json(res)
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        self._send_json({"error": f"未知接口: {path}"}, status=404)

    # ---------------- API DELETE ----------------
    def handle_api_delete(self, path: str) -> None:
        can_view, can_edit = self._check_auth()
        if not can_edit:
            self._send_json({"error": "需要开启【主理人编辑模式】"}, status=403)
            return

        parsed_url = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed_url.query)
        delete_disk = (qs.get("delete_disk") or ["0"])[0] == "1"
        ws_root = get_workspace_root()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if path == "/api/categories":
            cat_name = sanitize_filename((qs.get("name") or [""])[0])
            scope = (qs.get("scope") or ["task"])[0]
            if not cat_name:
                self._send_json({"error": "分类名不能为空"}, status=400)
                return

            if scope == "library_unified":
                with _SYNC_RUNNING_LOCK, DB_LOCK, _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未删除分类。")
                    conn.execute("BEGIN IMMEDIATE")
                    a_cnt = conn.execute("SELECT COUNT(*) FROM archives WHERE category=?", (cat_name,)).fetchone()[0]
                    r_cnt = conn.execute("SELECT COUNT(*) FROM important_records WHERE category=?", (cat_name,)).fetchone()[0]
                    if a_cnt or r_cnt:
                        raise IntakeError(f"资料分类【{cat_name}】下仍有 {a_cnt + r_cnt} 条资料，请先移入其他分类后再删除")
                    targets = []
                    for root_dn in (ARCHIVE_ROOT_DIRNAME, RECORD_ROOT_DIRNAME):
                        folder = ws_root / root_dn / cat_name
                        if folder.is_symlink() or not _is_safe_subpath(folder, ws_root):
                            raise ReadmeConflict("分类目录状态异常，未删除任何一侧。")
                        if folder.exists():
                            if not folder.is_dir():
                                raise ReadmeConflict("分类目录状态异常，未删除任何一侧。")
                            targets.append(folder)
                    if not targets:
                        raise ReadmeConflict("分类目录不存在，未删除。")
                    for folder in targets:
                        batch.remove_empty_category(folder)
                    batch.commit(conn)
                self._send_json({
                    "ok": True,
                    "scope": scope,
                    "archive_categories": list_physical_categories(scope="archive"),
                    "record_categories": list_physical_categories(scope="record"),
                })
                return

            with DB_LOCK:
                with db_conn() as conn:
                    if scope == "archive":
                        cnt = conn.execute("SELECT COUNT(*) FROM archives WHERE category = ?", (cat_name,)).fetchone()[0]
                        cat_dir = ws_root / ARCHIVE_ROOT_DIRNAME / cat_name
                        if cnt > 0:
                            self._send_json({"error": f"分类【{cat_name}】下仍有 {cnt} 个存档包，请先移入其他分类后再删除"}, status=400)
                            return
                    elif scope == "record":
                        cnt = conn.execute("SELECT COUNT(*) FROM important_records WHERE category = ?", (cat_name,)).fetchone()[0]
                        cat_dir = ws_root / RECORD_ROOT_DIRNAME / cat_name
                        if cnt > 0:
                            self._send_json({"error": f"分类【{cat_name}】下仍有 {cnt} 条重要事项记录，请先移入其他分类后再删除"}, status=400)
                            return
                    else:
                        t_cnt = conn.execute("SELECT COUNT(*) FROM tasks WHERE category = ?", (cat_name,)).fetchone()[0]
                        d_cnt = conn.execute("SELECT COUNT(*) FROM documents WHERE archive_id IS NULL AND record_id IS NULL AND category = ?", (cat_name,)).fetchone()[0]
                        cat_dir = ws_root / cat_name
                        if t_cnt > 0 or d_cnt > 0:
                            self._send_json({"error": f"分类【{cat_name}】下仍有 {t_cnt} 项工作和 {d_cnt} 份文件，请先点击【重命名/合并】将其归入其他目录后再删除"}, status=400)
                            return
                if scope not in ("task", "archive", "record") or cat_name in RESERVED_TOP_DIRS:
                    self._send_json({"error": "无效的分类或系统保留目录"}, status=400)
                    return
                if cat_dir.is_symlink() or not _is_safe_subpath(cat_dir, ws_root) or not cat_dir.is_dir():
                    self._send_json({"error": "分类目录不存在或当前不可用"}, status=409)
                    return
                try:
                    # 数据库可能尚未同步。只允许移除空占位文件，最终由系统原子检查空目录。
                    contents = list(cat_dir.iterdir())
                    keep = cat_dir / ".gitkeep"
                    if contents == [keep] and not keep.is_symlink() and keep.is_file() and not keep.stat().st_size:
                        keep.unlink()
                    cat_dir.rmdir()
                except OSError:
                    self._send_json({"error": "目录仍有文件、子目录或当前不可用，未删除。请在本机确认目录内容后重试。"}, status=409)
                    return
            self._send_json({"ok": True, "scope": scope, "categories": list_physical_categories(scope=scope)})
            return

        # v3.3.0: 删除任务「我写的材料」单层子文件夹（默认将内部文件安全移回任务根目录）
        m_tfolders_del = re.match(r"^/api/tasks/(\d+)/folders$", path)
        if m_tfolders_del:
            task_id = int(m_tfolders_del.group(1))
            del_body = self._read_json_body()
            raw_name = str(del_body.get("name") or (qs.get("name") or [""])[0]).strip()
            delete_files = del_body.get("delete_files", (qs.get("delete_files") or ["0"])[0] == "1") is True
            if not raw_name or raw_name.startswith("."):
                self._send_json({"error": "子文件夹名称不能为空"}, status=400)
                return
            sf_name = sanitize_filename(raw_name)
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未处理目录。")
                    conn.execute("BEGIN IMMEDIATE")
                    t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if not t_row:
                        self._send_json({"error": "事项不存在"}, status=404)
                        return
                    task_folder = ws_root / t_row["folder_rel_path"]
                    sub_dir = task_folder / sf_name
                    if not _is_safe_subpath(task_folder, ws_root) or task_folder == ws_root or not _is_safe_subpath(sub_dir, task_folder):
                        self._send_json({"error": "非法子文件夹路径"}, status=400)
                        return
                    if not sub_dir.exists() or not sub_dir.is_dir():
                        self._send_json({"error": f"子文件夹【{sf_name}】不存在"}, status=404)
                        return

                    child_rel = sub_dir.relative_to(ws_root).as_posix()
                    indexed = conn.execute("SELECT id, filename, rel_path FROM documents WHERE task_id=?", (task_id,)).fetchall()
                    sub_docs = [row for row in indexed if row["rel_path"].startswith(child_rel + "/")]
                    doc_by_rel = {dr["rel_path"]: dr for dr in sub_docs}

                    if delete_files:
                        batch.isolate(ws_root, child_rel, directory=True)
                        for dr in sub_docs:
                            conn.execute("DELETE FROM documents WHERE id = ?", (dr["id"],))
                            _delete_fts_doc(conn, dr["id"])
                    else:
                        # 安全将子目录内全部文件移回任务根目录
                        for f in sorted(sub_dir.rglob("*")):
                            if f.is_symlink() or not f.is_file():
                                continue
                            if f.name == ".gitkeep" or f.name.startswith("~$"):
                                continue
                            old_rel = str(f.relative_to(ws_root)).replace("\\", "/")
                            dest_abs = resolve_unique_dest_path(task_folder, f.name)
                            batch.move(f, dest_abs)
                            new_rel = str(dest_abs.relative_to(ws_root)).replace("\\", "/")
                            dr = doc_by_rel.get(old_rel)
                            if dr:
                                conn.execute(
                                    "UPDATE documents SET filename = ?, rel_path = ?, sub_folder = '', updated_at = ? WHERE id = ?",
                                    (dest_abs.name, new_rel, now_str, dr["id"]),
                                )
                                _sync_fts_doc(conn, dr["id"])
                        # 清理可能残留未匹配到磁盘文件的 sub_folder 字段
                        conn.execute(
                            "UPDATE documents SET sub_folder = '', updated_at = ? WHERE task_id = ? AND sub_folder = ?",
                            (now_str, task_id, sf_name),
                        )
                        batch.isolate(ws_root, child_rel, directory=True)

                    write_task_readme_file(conn, task_id, batch)
                    batch.commit(conn)
                    u_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    res_task = serialize_task(conn, u_row, include_refs=False, ws_root=ws_root)
            self._send_json({"ok": True, "task": res_task, **batch.recovery_result()})
            return

        m_rec = re.match(r"^/api/recurring/(\d+)$", path)
        if m_rec:
            rid = int(m_rec.group(1))
            with DB_LOCK:
                with db_conn() as conn:
                    conn.execute("DELETE FROM recurring_rules WHERE id = ?", (rid,))
                    conn.commit()
            self._send_json({"ok": True})
            return

        m_arch = re.match(r"^/api/archives/(\d+)$", path)
        if m_arch:
            aid = int(m_arch.group(1))
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未移除。")
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT * FROM archives WHERE id = ?", (aid,)).fetchone()
                    if row:
                        if delete_disk:
                            docs = _isolate_owned_directory(batch, conn, ws_root, row, "archive_id")
                        else:
                            _detach_from_sync(conn, "archives", row)
                            docs = conn.execute("SELECT id FROM documents WHERE archive_id = ?", (aid,)).fetchall()
                        for doc in docs:
                            _delete_fts_doc(conn, doc["id"])
                        conn.execute("DELETE FROM documents WHERE archive_id = ?", (aid,))
                        conn.execute("DELETE FROM archives WHERE id = ?", (aid,))
                        batch.commit(conn)
            self._send_json({"ok": True, **batch.recovery_result()})
            return

        m_imp = re.match(r"^/api/records/(\d+)$", path)
        if m_imp:
            rid = int(m_imp.group(1))
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未移除。")
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT * FROM important_records WHERE id = ?", (rid,)).fetchone()
                    if row:
                        if delete_disk:
                            docs = _isolate_owned_directory(batch, conn, ws_root, row, "record_id")
                        else:
                            _detach_from_sync(conn, "important_records", row)
                            docs = conn.execute("SELECT id FROM documents WHERE record_id = ?", (rid,)).fetchall()
                        for doc in docs:
                            _delete_fts_doc(conn, doc["id"])
                        conn.execute("DELETE FROM documents WHERE record_id = ?", (rid,))
                        conn.execute("DELETE FROM important_records WHERE id = ?", (rid,))
                        batch.commit(conn)
            self._send_json({"ok": True, **batch.recovery_result()})
            return

        m_task = re.match(r"^/api/tasks/(\d+)$", path)
        if m_task:
            task_id = int(m_task.group(1))
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未移除。")
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if row:
                        if delete_disk:
                            docs = _isolate_owned_directory(batch, conn, ws_root, row, "task_id")
                            for doc in docs:
                                _delete_fts_doc(conn, doc["id"])
                            conn.execute("DELETE FROM documents WHERE task_id = ?", (task_id,))
                        else:
                            # 仅移除事项时，保留本地说明及所有原件。
                            conn.execute("UPDATE documents SET task_id = NULL, sub_folder = '' WHERE task_id = ?", (task_id,))
                        cleanup_schedules_on_task_delete(conn, task_id)
                        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
                        batch.commit(conn)
            self._send_json({"ok": True, **batch.recovery_result()})
            return

        m_doc = re.match(r"^/api/docs/(\d+)$", path)
        if m_doc:
            doc_id = int(m_doc.group(1))
            with _SYNC_RUNNING_LOCK, DB_LOCK:
                with _IntakeBatch() as batch, db_conn() as conn:
                    if get_workspace_root() != ws_root:
                        raise WorkspaceUnavailable("资料库刚变更，未移除。")
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
                    if row:
                        if delete_disk:
                            batch.isolate(ws_root, row["rel_path"])
                        else:
                            _detach_from_sync(conn, "documents", row)
                        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
                        _delete_fts_doc(conn, doc_id)
                        if row["task_id"]:
                            write_task_readme_file(conn, row["task_id"], batch)
                        if row["archive_id"]:
                            write_archive_readme_file(conn, row["archive_id"], batch)
                        if row["record_id"]:
                            _reselect_record_primary_doc(conn, int(row["record_id"]), doc_id)
                            write_record_readme_file(conn, row["record_id"], batch)
                        batch.commit(conn)
            self._send_json({"ok": True, **batch.recovery_result()})
            return

        m_sch_del = re.match(r"^/api/schedules/(\d+)$", path)
        if m_sch_del:
            sid = int(m_sch_del.group(1))
            hard_del = (qs.get("hard") or ["0"])[0] in ("1", "true", "yes")
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        res = delete_schedule(conn, sid, hard=hard_del)
                        conn.commit()
                self._send_json(res)
            except KeyError as e:
                self._send_json({"ok": False, "error": str(e)}, status=404)
            return

        m_mem_del = re.match(r"^/api/memories/([^/]+)$", path)
        if m_mem_del:
            key_or_id = urllib.parse.unquote(m_mem_del.group(1))
            try:
                with DB_LOCK:
                    with db_conn() as conn:
                        res = delete_memory(conn, key_or_id, ws_root=ws_root)
                        conn.commit()
                self._send_json(res)
            except KeyError as e:
                self._send_json({"ok": False, "error": str(e)}, status=404)
            return

        self._send_json({"error": f"未知接口: {path}"}, status=404)


def _demo_signatures() -> Dict[str, List[str]]:
    """示例数据的识别特征。只用于「清理示例数据」，绝不用于任何自动删除。"""
    return {
        # 由 seed_demo_data_if_empty 插入的两条周期规则
        "recurring_titles": [
            "报送《重点行业领域重大事故隐患排查整治周调度简表》({period})",
            "{month}全县自然灾害风险形势联合会商与月度防灾减灾工作总结",
        ],
        # 由 seed_demo_data_if_empty 写入的两条重要事项记录
        "record_titles": ["高密汛情基本情况", "地震应急预案"],
        # 由 seed_demo_data_if_empty 写入的两个归档包
        "archive_titles": [
            "11.17冬春防灾减灾会商暨业务培训会议记录",
            "11.18救灾物资库与重点企业隐患排查下沉照片",
        ],
        # 示例事项
        "task_doc_numbers": ["鲁应急发〔2026〕42号"],
    }


def purge_demo_data(delete_disk: bool = True) -> Dict[str, Any]:
    """清除由示例种子函数生成的示例数据（数据库行 + 对应磁盘文件夹）。

    识别依据是标题/文号的精确匹配，不做模糊删除，避免误伤用户真实数据。
    v3.3.0 修复：改用 .fetchall() 清理全部残留示例副本。
    """
    sig = _demo_signatures()
    stats = {"recurring": 0, "records": 0, "archives": 0, "tasks": 0}
    cfg = load_config()
    ws_root = get_workspace_root(cfg)

    with _SYNC_RUNNING_LOCK, DB_LOCK:
        with _IntakeBatch() as batch, db_conn() as conn:
            if get_workspace_root() != ws_root:
                raise WorkspaceUnavailable("资料库已变更，未清除示例资料。")
            conn.execute("BEGIN IMMEDIATE")
            # 1) 周期规则（纯数据库行，无磁盘文件）
            for title in sig["recurring_titles"]:
                cur = conn.execute("DELETE FROM recurring_rules WHERE title_template = ?", (title,))
                stats["recurring"] += cur.rowcount or 0

            # 2) 重要事项记录
            for title in sig["record_titles"]:
                for row in conn.execute("SELECT * FROM important_records WHERE title = ?", (title,)).fetchall():
                    rid = row["id"]
                    if delete_disk:
                        _isolate_owned_directory(batch, conn, ws_root, row, "record_id")
                    elif row["folder_rel_path"]:
                        note = ws_root / row["folder_rel_path"] / "00_重要事项内容.md"
                        if note.is_file() and _is_safe_subpath(note, ws_root):
                            batch.isolate(ws_root, note.relative_to(ws_root).as_posix())
                    for d in conn.execute("SELECT id FROM documents WHERE record_id = ?", (rid,)).fetchall():
                        _delete_fts_doc(conn, d["id"])
                    conn.execute("DELETE FROM documents WHERE record_id = ?", (rid,))
                    conn.execute("DELETE FROM important_records WHERE id = ?", (rid,))
                    stats["records"] += 1

            # 3) 资料存档包
            for title in sig["archive_titles"]:
                for row in conn.execute("SELECT * FROM archives WHERE title = ?", (title,)).fetchall():
                    aid = row["id"]
                    if delete_disk:
                        _isolate_owned_directory(batch, conn, ws_root, row, "archive_id")
                    elif row["folder_rel_path"]:
                        note = ws_root / row["folder_rel_path"] / "00_存档说明与纪要.md"
                        if note.is_file() and _is_safe_subpath(note, ws_root):
                            batch.isolate(ws_root, note.relative_to(ws_root).as_posix())
                    for d in conn.execute("SELECT id FROM documents WHERE archive_id = ?", (aid,)).fetchall():
                        _delete_fts_doc(conn, d["id"])
                    conn.execute("DELETE FROM documents WHERE archive_id = ?", (aid,))
                    conn.execute("DELETE FROM archives WHERE id = ?", (aid,))
                    stats["archives"] += 1

            # 4) 示例事项（按文号精确匹配）
            for num in sig["task_doc_numbers"]:
                for row in conn.execute("SELECT * FROM tasks WHERE doc_number = ?", (num,)).fetchall():
                    tid = row["id"]
                    if delete_disk:
                        _isolate_owned_directory(batch, conn, ws_root, row, "task_id")
                    elif row["folder_rel_path"]:
                        note = ws_root / row["folder_rel_path"] / "00_事项要求与进展.md"
                        if note.is_file() and _is_safe_subpath(note, ws_root):
                            batch.isolate(ws_root, note.relative_to(ws_root).as_posix())
                    for d in conn.execute("SELECT id FROM documents WHERE task_id = ?", (tid,)).fetchall():
                        _delete_fts_doc(conn, d["id"])
                    conn.execute("DELETE FROM documents WHERE task_id = ?", (tid,))
                    conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
                    stats["tasks"] += 1

            # 5) 兜底：清掉因历史启动残留、但已无归属的记录文件
            for d in conn.execute(
                "SELECT id, rel_path FROM documents WHERE record_id IS NULL AND archive_id IS NULL AND task_id IS NULL "
                "AND rel_path LIKE '%高密防汛重点水库与易涝点责任人底数表%'"
            ).fetchall():
                _delete_fts_doc(conn, d["id"])
                conn.execute("DELETE FROM documents WHERE id = ?", (d["id"],))

            batch.commit(conn)

    # 清掉空分类目录，保持文件系统整洁
    for root_name in ("重要事项记录", "资料存档"):
        base = ws_root / root_name
        if not base.is_dir():
            continue
        for cat_dir in base.iterdir():
            if cat_dir.is_dir():
                try:
                    if not any(cat_dir.iterdir()):
                        cat_dir.rmdir()
                except OSError:
                    pass

    return {**stats, **batch.recovery_result()}


def run_server(port: Optional[int] = None) -> None:
    listen_port = gw_runtime.resolve_port(DATA_DIR, port)
    address = "127.0.0.1" if os.getenv("GW_LOCAL_ONLY") == "1" else "0.0.0.0"
    # 先取得实例锁并绑定端口。端口占用时绝不先迁移数据库、生成示例或同步文件。
    with gw_runtime.bound_service(DATA_DIR, address, listen_port, WorkbenchHTTPRequestHandler) as httpd:
        cfg = load_config()
        init_db()
        _recover_external_previews_on_startup()
        if gw_runtime.stop_requested(httpd, DATA_DIR):
            return
        available = workspace_is_available()
        if available:
            seed_demo_data_if_empty()
            sync_filesystem(force=True)
            if gw_runtime.stop_requested(httpd, DATA_DIR):
                return
            check_and_spawn_all_recurring()

        def announce():
            print(f"公文与材料智能工作台 (GW-Workbench v{VERSION}) 已启动")
            print(f"本机访问：http://127.0.0.1:{listen_port}")
            if address == "0.0.0.0":
                print(f"局域网访问：http://{get_lan_ip()}:{listen_port}")
                rules = parse_whitelist_rules(cfg.get("ip_whitelist"))
                print(f"IP 白名单已启用，允许 {len(rules)} 条规则。" if rules else
                      "提醒：IP 白名单为空，请确认局域网访问设置。")
            if available:
                print(f"本地资料库：{get_workspace_root(cfg)}")
            else:
                print("资料库未挂载或身份不一致，已暂停同步。请在本机设置中重新定位原资料库。")
            print(f"原生 MCP Server 启动命令：python3 {BASE_DIR / 'wb.py'} mcp", flush=True)

        _BG_SYNC_STOP.clear()
        worker = start_background_sync_thread(interval=15.0)
        try:
            gw_runtime.serve(httpd, DATA_DIR, announce)
        finally:
            print("正在等待已接收的请求和后台任务完成…", flush=True)
            _BG_SYNC_STOP.set()
            worker.join()


if __name__ == "__main__":
    try:
        run_server(gw_runtime.resolve_port(DATA_DIR, sys.argv[1] if len(sys.argv) > 1 else None))
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"工作台启动或运行失败：{exc}", file=sys.stderr)
        sys.exit(1)
