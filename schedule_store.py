#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公文与材料智能工作台 (GW-Workbench v3.4.0) — 日程安排核心引擎 (schedule_store.py)
零第三方依赖（纯 Python 标准库 + SQLite），支持：
1. 手动 / Agent 增删改查、软删除与撤销恢复；
2. 收文弱识别自动生成（仅含明确会议时间或截止日期时触发，纯阅知不写入）；
3. 编辑即转正（手动或 Agent 显式编辑后自动从弱识别升级为正式日程）；
4. 与待办事项 1 对 N 关联及状态防误伤联动（办结级联完成、恢复仅还原联动完成项、删待办保留手动日程）；
5. 跨天日程展开、权限隐私过滤（is_private）、全局检索与移动端低 Token 速览摘要。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from ai_engine import _detect_doc_kind, _resolve_inferred_date

SCHEDULE_CATEGORIES = ("会议", "督导", "汇报", "值班", "节点", "其他")
SCHEDULE_STATUSES = ("pending", "done", "cancelled")
SCHEDULE_SOURCES = ("manual", "agent", "task_auto")
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def init_schedule_tables(conn: sqlite3.Connection) -> None:
    """初始化 schedules 表与索引（幂等，可在 init_db 中安全重复调用）。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT DEFAULT '',
            start_time TEXT DEFAULT '',
            end_time TEXT DEFAULT '',
            all_day INTEGER DEFAULT 0,
            location TEXT DEFAULT '',
            participants TEXT DEFAULT '',
            category TEXT DEFAULT '会议',
            notes TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            source TEXT DEFAULT 'manual',
            is_auto_weak INTEGER DEFAULT 0,
            is_private INTEGER DEFAULT 0,
            task_id INTEGER DEFAULT NULL,
            auto_completed_by_task INTEGER DEFAULT 0,
            is_deleted INTEGER DEFAULT 0,
            deleted_at TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_schedules_date ON schedules(is_deleted, start_date, start_time, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_schedules_task ON schedules(task_id, is_deleted)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_schedules_status ON schedules(is_deleted, status, start_date)"
    )


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normalize_date(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.fullmatch(r"(\d{4})([-/.])(\d{1,2})\2(\d{1,2})", s)
    if not m:
        return ""
    try:
        dt = date(int(m.group(1)), int(m.group(3)), int(m.group(4)))
        return dt.isoformat()
    except ValueError:
        return ""


def _normalize_time(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("：", ":")
    m = re.match(r"^(\d{1,2}):(\d{1,2})$", s)
    if not m:
        return ""
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}:{mm:02d}"
    return ""


def _optional_date(raw: Any, label: str) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ""
    normalized = _normalize_date(raw)
    if not normalized:
        raise ValueError(f"{label}无效，请使用真实的公历日期 YYYY-MM-DD")
    return normalized


def normalize_task_deadline(raw: Any) -> str:
    return _optional_date(raw, "截止日期")


def _schedule_bounds(payload: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Tuple[str, str, str, str, int]:
    old = current or {}
    start_raw = payload.get("start_date", payload.get("date", old.get("start_date")))
    start = _optional_date(start_raw, "开始日期")
    end = _optional_date(payload.get("end_date", old.get("end_date")), "结束日期")
    if not start:
        raise ValueError("请填写开始日期")
    if end and end < start:
        raise ValueError("结束日期不能早于开始日期")
    if end == start:
        end = ""

    def parse_time(key: str, label: str) -> str:
        raw = payload.get(key, old.get(key))
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return ""
        value = _normalize_time(raw)
        if not value:
            raise ValueError(f"{label}无效，请使用 00:00 至 23:59 的时间")
        return value

    start_time = parse_time("start_time", "开始时间")
    end_time = parse_time("end_time", "结束时间")
    if payload.get("all_day") is None:
        all_day = not (start_time or end_time) and (not current or bool(old.get("all_day")))
    else:
        flag = str(payload["all_day"]).lower()
        if flag not in ("0", "1", "true", "false"):
            raise ValueError("全天选项无效")
        all_day = flag in ("1", "true")
    if all_day:
        start_time = end_time = ""
    elif end_time and not start_time:
        raise ValueError("填写结束时间时，请同时填写开始时间")
    elif not end and end_time and end_time < start_time:
        raise ValueError("同日结束时间不能早于开始时间；跨夜请指定结束日期")
    return start, end, start_time, end_time, int(all_day)


def _parse_date_safe(d_str: str) -> Optional[date]:
    try:
        return datetime.strptime(d_str, "%Y-%m-%d").date()
    except Exception:
        return None


def serialize_schedule(
    row: Any,
    task_map: Optional[Dict[int, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    d = dict(row)
    d["all_day"] = bool(d.get("all_day", 0))
    d["is_auto_weak"] = bool(d.get("is_auto_weak", 0))
    d["is_private"] = bool(d.get("is_private", 0))
    d["auto_completed_by_task"] = bool(d.get("auto_completed_by_task", 0))
    d["is_deleted"] = bool(d.get("is_deleted", 0))
    start_d = d.get("start_date") or ""
    end_d = d.get("end_date") or ""
    if end_d and end_d <= start_d:
        end_d = ""
        d["end_date"] = ""
    sd_obj = _parse_date_safe(start_d)
    ed_obj = _parse_date_safe(end_d) if end_d else sd_obj
    if sd_obj and ed_obj and ed_obj >= sd_obj:
        d["span_days"] = (ed_obj - sd_obj).days + 1
    else:
        d["span_days"] = 1
    tid = d.get("task_id")
    if tid and task_map and int(tid) in task_map:
        t_info = task_map[int(tid)]
        d["task_title"] = t_info.get("title", "")
        d["task_status"] = t_info.get("status", "")
        d["task_category"] = t_info.get("category", "")
    else:
        d["task_title"] = d.get("task_title") or ""
        d["task_status"] = d.get("task_status") or ""
        d["task_category"] = d.get("task_category") or ""
    return d


def _load_task_map(conn: sqlite3.Connection, task_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    ids = sorted({int(x) for x in task_ids if x})
    if not ids:
        return {}
    result = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        ph = ",".join("?" for _ in chunk)
        for row in conn.execute(f"SELECT id, title, status, category FROM tasks WHERE id IN ({ph})", chunk):
            result[int(row["id"])] = dict(row)
    return result


def schedule_overview(conn: sqlite3.Connection, *, include_private: bool = True,
                      today: Optional[date] = None) -> List[Dict[str, Any]]:
    """首页仅带近 3 天提醒与待办关联条，不让历史行抢占今日名额。详情按 ID 读取。"""
    start = today or date.today()
    rows = conn.execute("""
        SELECT id, title, start_date, end_date, start_time, end_time, all_day, location,
               category, status, is_auto_weak, task_id, is_deleted, is_private
        FROM schedules
        WHERE is_deleted = 0 AND (? OR is_private = 0)
          AND (task_id IS NOT NULL OR (
             status = 'pending' AND start_date <= ?
             AND COALESCE(NULLIF(end_date, ''), start_date) >= ?))
        ORDER BY start_date, all_day DESC, COALESCE(NULLIF(start_time, ''), '99:99'), id
    """, (int(include_private), (start + timedelta(days=2)).isoformat(), start.isoformat()))
    return [serialize_schedule(row) for row in rows]


def list_schedules(
    conn: sqlite3.Connection,
    *,
    start: str = "",
    end: str = "",
    status: str = "",
    category: str = "",
    task_id: Optional[int] = None,
    include_weak: bool = True,
    include_private: bool = True,
    include_deleted: bool = False,
    query: str = "",
    title_only: bool = False,
    limit: int = 500,
    offset: int = 0,
    page_info: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    where: List[str] = []
    params: List[Any] = []

    if not include_deleted:
        where.append("is_deleted = 0")
    if not include_private:
        where.append("is_private = 0")
    if not include_weak:
        where.append("is_auto_weak = 0")
    if status == "finished":
        where.append("status IN ('done', 'cancelled')")
    elif status == "overdue":
        where.append("status = 'pending' AND COALESCE(NULLIF(end_date, ''), start_date) < ?")
        params.append(date.today().isoformat())
    elif status and status != "all":
        where.append("status = ?")
        params.append(status)
    if category:
        where.append("category = ?")
        params.append(category)
    if task_id is not None:
        where.append("task_id = ?")
        params.append(int(task_id))

    start_n = _optional_date(start, "查询开始日期")
    end_n = _optional_date(end, "查询结束日期")
    if start_n and end_n and end_n < start_n:
        raise ValueError("查询结束日期不能早于开始日期")
    if start_n:
        # 跨天日程只要结束日期 >= start_n 即落在范围内
        where.append("(CASE WHEN end_date != '' THEN end_date ELSE start_date END) >= ?")
        params.append(start_n)
    if end_n:
        where.append("start_date <= ?")
        params.append(end_n)

    terms = list(dict.fromkeys((query or "").split()))
    columns = ["title"] if title_only else ["title", "location", "participants", "notes", "category"]
    if len(terms) > 100:
        # 较旧的 SQLite 默认最多 999 个绑定参数，长检索串不能展开成每词 5 个参数。
        needles = [term.casefold() for term in terms]
        def matches(*values: Any) -> int:
            fields = [str(value or "").casefold() for value in values]
            return int(all(any(needle in field for field in fields) for needle in needles))
        conn.create_function("gw_schedule_matches", len(columns), matches)
        where.append(f"gw_schedule_matches({', '.join(columns)})")
    else:
        for kw in terms:
            where.append("(" + " OR ".join(f"instr(lower({col}), lower(?)) > 0" for col in columns) + ")")
            params.extend([kw] * len(columns))

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    eff_limit = max(1, min(int(limit or 500), 2000))
    sql = f"""
        SELECT * FROM schedules
        {where_sql}
        ORDER BY
            start_date ASC,
            all_day DESC,
            CASE WHEN start_time = '' THEN '99:99' ELSE start_time END ASC,
            id ASC
        LIMIT ? OFFSET ?
    """
    offset = max(0, int(offset))
    rows = conn.execute(sql, [*params, eff_limit + 1, offset]).fetchall()
    if page_info is not None:
        page_info["has_more"] = len(rows) > eff_limit
        page_info["total"] = (conn.execute(f"SELECT COUNT(*) FROM schedules{where_sql}", params).fetchone()[0]
                              if offset or len(rows) > eff_limit else len(rows))
    rows = rows[:eff_limit]
    tmap = _load_task_map(conn, [r["task_id"] for r in rows if r["task_id"]])
    return [serialize_schedule(r, task_map=tmap) for r in rows]


def get_schedule(conn: sqlite3.Connection, schedule_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM schedules WHERE id = ?", (int(schedule_id),)).fetchone()
    if not row:
        return None
    tmap = _load_task_map(conn, [row["task_id"]] if row["task_id"] else [])
    return serialize_schedule(row, task_map=tmap)


def create_schedule(conn: sqlite3.Connection, payload: Dict[str, Any]) -> Dict[str, Any]:
    title = str(payload.get("title") or "").strip()
    if not title:
        raise ValueError("日程标题不能为空")
    start_date, end_date, start_time, end_time, all_day = _schedule_bounds(payload)

    category = str(payload.get("category") or "会议").strip()
    if category not in SCHEDULE_CATEGORIES:
        category = "其他"

    status = str(payload.get("status") or "pending").strip()
    if status not in SCHEDULE_STATUSES:
        status = "pending"

    source = str(payload.get("source") or "manual").strip()
    if source not in SCHEDULE_SOURCES:
        source = "manual"

    is_auto_weak = 1 if payload.get("is_auto_weak") else 0
    is_private = 1 if payload.get("is_private") else 0

    task_id_raw = payload.get("task_id")
    task_id: Optional[int] = None
    if task_id_raw not in (None, "", 0, "0"):
        try:
            tid = int(task_id_raw)
            exists = conn.execute("SELECT id FROM tasks WHERE id = ?", (tid,)).fetchone()
            if exists:
                task_id = tid
        except Exception:
            task_id = None

    now = _now_str()
    cur = conn.execute(
        """
        INSERT INTO schedules (
            title, start_date, end_date, start_time, end_time, all_day,
            location, participants, category, notes, status, source,
            is_auto_weak, is_private, task_id, auto_completed_by_task,
            is_deleted, deleted_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '', ?, ?)
        """,
        (
            title,
            start_date,
            end_date,
            start_time,
            end_time,
            all_day,
            str(payload.get("location") or "").strip(),
            str(payload.get("participants") or "").strip(),
            category,
            str(payload.get("notes") or "").strip(),
            status,
            source,
            is_auto_weak,
            is_private,
            task_id,
            now,
            now,
        ),
    )
    new_id = int(cur.lastrowid)
    return get_schedule(conn, new_id)  # type: ignore[return-value]


def update_schedule(
    conn: sqlite3.Connection,
    schedule_id: int,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM schedules WHERE id = ?", (int(schedule_id),)).fetchone()
    if not row:
        raise KeyError(f"日程 #{schedule_id} 不存在")
    cur_d = dict(row)

    title = str(payload["title"]).strip() if "title" in payload else cur_d["title"]
    if not title:
        raise ValueError("日程标题不能为空")

    start_date, end_date, start_time, end_time, all_day = _schedule_bounds(payload, cur_d)

    location = str(payload["location"]).strip() if "location" in payload else (cur_d.get("location") or "")
    participants = (
        str(payload["participants"]).strip()
        if "participants" in payload
        else (cur_d.get("participants") or "")
    )
    category = str(payload["category"]).strip() if "category" in payload else (cur_d.get("category") or "会议")
    if category not in SCHEDULE_CATEGORIES:
        category = "其他"
    notes = str(payload["notes"]).strip() if "notes" in payload else (cur_d.get("notes") or "")

    status = str(payload["status"]).strip() if "status" in payload else (cur_d.get("status") or "pending")
    if status not in SCHEDULE_STATUSES:
        status = cur_d.get("status") or "pending"

    auto_completed = int(cur_d.get("auto_completed_by_task") or 0)
    if "status" in payload and status != cur_d.get("status"):
        # 手动变更状态后，清除“随待办联动自动完成”标记
        auto_completed = 0

    is_private = (
        (1 if payload["is_private"] else 0)
        if "is_private" in payload
        else int(cur_d.get("is_private") or 0)
    )

    task_id = cur_d.get("task_id")
    if "task_id" in payload:
        raw_tid = payload.get("task_id")
        if raw_tid in (None, "", 0, "0"):
            task_id = None
        else:
            tid = int(raw_tid)
            exists = conn.execute("SELECT id FROM tasks WHERE id = ?", (tid,)).fetchone()
            task_id = tid if exists else None

    # Q8-A 编辑即转正：只要显式 promote 或编辑了实质字段，弱识别自动升级为正式日程
    is_auto_weak = int(cur_d.get("is_auto_weak") or 0)
    source = cur_d.get("source") or "manual"
    substantive_fields = {
        "title", "start_date", "date", "end_date", "start_time", "end_time",
        "all_day", "location", "participants", "category", "notes", "is_private",
    }
    if payload.get("promote") or payload.get("is_auto_weak") is False:
        is_auto_weak = 0
        if source == "task_auto":
            source = str(payload.get("source") or "manual")
    elif "is_auto_weak" in payload:
        is_auto_weak = 1 if payload["is_auto_weak"] else 0
    elif is_auto_weak == 1 and any(k in payload for k in substantive_fields):
        is_auto_weak = 0
        if source == "task_auto":
            source = str(payload.get("source") or "manual")

    now = _now_str()
    conn.execute(
        """
        UPDATE schedules SET
            title = ?, start_date = ?, end_date = ?, start_time = ?, end_time = ?,
            all_day = ?, location = ?, participants = ?, category = ?, notes = ?,
            status = ?, source = ?, is_auto_weak = ?, is_private = ?, task_id = ?,
            auto_completed_by_task = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            title, start_date, end_date, start_time, end_time,
            all_day, location, participants, category, notes,
            status, source, is_auto_weak, is_private, task_id,
            auto_completed, now, int(schedule_id),
        ),
    )
    return get_schedule(conn, int(schedule_id))  # type: ignore[return-value]


def delete_schedule(
    conn: sqlite3.Connection,
    schedule_id: int,
    *,
    hard: bool = False,
) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM schedules WHERE id = ?", (int(schedule_id),)).fetchone()
    if not row:
        raise KeyError(f"日程 #{schedule_id} 不存在")
    if hard:
        conn.execute("DELETE FROM schedules WHERE id = ?", (int(schedule_id),))
        return {"ok": True, "id": int(schedule_id), "hard_deleted": True, "can_restore": False}
    now = _now_str()
    conn.execute(
        "UPDATE schedules SET is_deleted = 1, deleted_at = ?, updated_at = ? WHERE id = ?",
        (now, now, int(schedule_id)),
    )
    return {"ok": True, "id": int(schedule_id), "soft_deleted": True, "can_restore": True}


def restore_schedule(conn: sqlite3.Connection, schedule_id: int) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM schedules WHERE id = ?", (int(schedule_id),)).fetchone()
    if not row:
        raise KeyError(f"日程 #{schedule_id} 不存在")
    now = _now_str()
    conn.execute(
        "UPDATE schedules SET is_deleted = 0, deleted_at = '', updated_at = ? WHERE id = ?",
        (now, int(schedule_id)),
    )
    return get_schedule(conn, int(schedule_id))  # type: ignore[return-value]


def duplicate_schedule(
    conn: sqlite3.Connection,
    schedule_id: int,
    *,
    shift_days: int = 7,
) -> Dict[str, Any]:
    """一键复制/顺延日程（默认顺延 7 天，跨天保持原跨度）。"""
    orig = get_schedule(conn, schedule_id)
    if not orig or orig.get("is_deleted"):
        raise KeyError(f"日程 #{schedule_id} 不存在")
    sd = _parse_date_safe(orig["start_date"])
    if not sd:
        raise ValueError("原日程日期无效")
    new_sd = (sd + timedelta(days=int(shift_days))).strftime("%Y-%m-%d")
    new_ed = ""
    if orig.get("end_date"):
        ed = _parse_date_safe(orig["end_date"])
        if ed and ed >= sd:
            new_ed = (ed + timedelta(days=int(shift_days))).strftime("%Y-%m-%d")
    return create_schedule(
        conn,
        {
            "title": orig["title"],
            "start_date": new_sd,
            "end_date": new_ed,
            "start_time": orig.get("start_time", ""),
            "end_time": orig.get("end_time", ""),
            "all_day": orig.get("all_day", False),
            "location": orig.get("location", ""),
            "participants": orig.get("participants", ""),
            "category": orig.get("category", "会议"),
            "notes": orig.get("notes", ""),
            "status": "pending",
            "source": "manual",
            "is_auto_weak": False,
            "is_private": orig.get("is_private", False),
            "task_id": orig.get("task_id"),
        },
    )


# ==================== 待办 ↔ 日程 自动生成与 1 对 N 状态联动 ====================

def _extract_event_time_from_text(text: str, ref_year: int) -> Tuple[str, str, str]:
    """
    从公文/通知正文中轻量提取明确的会议/培训/督导日期与时间（纯正则，零依赖）。
    返回 (event_date, start_time, category_hint)；若未命中则返回 ("", "", "")。
    """
    if not text:
        return "", "", ""
    sample = text[:4000]
    if _detect_doc_kind("", sample) == "fyi":
        return "", "", ""
    categories = (
        ("会议", ("召开", "会议", "会商", "座谈", "调度会", "视频会", "培训", "参会")),
        ("督导", ("督导", "调研", "暗访", "检查", "演练")),
        ("汇报", ("汇报", "述职", "答辩")),
    )
    def category(s: str) -> str:
        return next((cat for cat, words in categories if any(w in s for w in words)), "")

    pat = re.compile(
        r"(?<![\d年])(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日(?:\s*[（(](?:周|星期)[一二三四五六日天][）)])?\s*"
        r"(上午|下午|晚上|晚)?\s*(\d{1,2})\s*([:：时点])\s*(\d{0,2})(?!\d)"
    )
    for clause in re.split(r"[。；;！!\n]+", sample):
        if re.search(r"取消|已于|原定|回顾|无需|无须|作废", clause):
            continue
        hint = category(clause)
        if not hint and re.search(r"(?:时间|日期)[：:]", clause):
            hint = category(sample)
        if not hint:
            continue
        for m in pat.finditer(clause):
            if (re.search(r"截止|报送时间|提交时间", clause[max(0, m.start()-10):m.start()]) or
                    re.match(r"分?\s*(?:之?前|截止|报送|提交|上报|反馈)", clause[m.end():])):
                continue
            year = int(m[1]) if m[1] else None
            ref = datetime.now()
            if ref.year != ref_year:
                ref = datetime(ref_year, 1, 1)
            ev_date = _resolve_inferred_date(year, int(m[2]), int(m[3]), ref)
            hh, mm = int(m[5]), int(m[7] or 0)
            if not ev_date or hh > 23 or mm > 59 or (m[6] in ":：" and not m[7]):
                continue
            if m[4] in ("下午", "晚上", "晚") and 1 <= hh <= 11:
                hh += 12
            return ev_date, f"{hh:02d}:{mm:02d}", hint
    return "", "", ""


def maybe_auto_create_schedule_for_task(
    conn: sqlite3.Connection,
    task_dict: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """
    Q5 + Q7-A：收文建档时仅在存在明确会议/活动时间或截止日期时，生成 1 条弱识别日程。
    纯阅知、无日期事项绝不写入。
    """
    task_id = task_dict.get("id")
    if not task_id or task_dict.get("status") == "archived":
        return None

    # 幂等保护：避免同一待办重复自动生成
    exists = conn.execute(
        "SELECT id FROM schedules WHERE task_id = ? AND source = 'task_auto' AND is_deleted = 0 LIMIT 1",
        (int(task_id),),
    ).fetchone()
    if exists:
        return None

    title = str(task_dict.get("title") or "").strip()
    if not title:
        return None
    deadline = _normalize_date(task_dict.get("deadline"))
    issuing_org = str(task_dict.get("issuing_org") or "").strip()
    text_blob = "\n".join(
        x for x in (title, task_dict.get("summary") or "", task_dict.get("raw_notice_text") or "") if x
    )

    raw_notice = str(task_dict.get("raw_notice_text") or "").strip()
    if task_dict.get("doc_kind") == "fyi" or _detect_doc_kind(title, raw_notice or text_blob) == "fyi":
        return None
    ev_date, ev_time, cat_hint = _extract_event_time_from_text(
        raw_notice or text_blob, datetime.now().year
    )
    if ev_date:
        return create_schedule(
            conn,
            {
                "title": title,
                "start_date": ev_date,
                "start_time": ev_time,
                "all_day": not bool(ev_time),
                "participants": issuing_org,
                "category": cat_hint or "会议",
                "notes": (task_dict.get("summary") or "")[:200],
                "status": "pending",
                "source": "task_auto",
                "is_auto_weak": True,
                "task_id": int(task_id),
            },
        )
    if deadline:
        return create_schedule(
            conn,
            {
                "title": f"【截止】{title}",
                "start_date": deadline,
                "start_time": task_dict.get("deadline_time") or "",
                "all_day": not bool(task_dict.get("deadline_time")),
                "participants": issuing_org,
                "category": "节点",
                "notes": (task_dict.get("summary") or "")[:200],
                "status": "pending",
                "source": "task_auto",
                "is_auto_weak": True,
                "task_id": int(task_id),
            },
        )
    return None


def sync_schedules_on_task_status_change(
    conn: sqlite3.Connection,
    task_id: int,
    old_status: str,
    new_status: str,
) -> int:
    """
    Q9-A：待办状态变更时联动名下 1 对 N 关联日程：
    - 办结(archived)：将名下所有 pending 日程自动标为 done，并置 auto_completed_by_task=1；
    - 恢复(reopen)：仅将此前 auto_completed_by_task=1 的日程还原为 pending，不误伤原本就手动勾完的阶段日程。
    """
    if old_status == new_status:
        return 0
    now = _now_str()
    if new_status == "archived" and old_status != "archived":
        cur = conn.execute(
            """
            UPDATE schedules
            SET status = 'done', auto_completed_by_task = 1, updated_at = ?
            WHERE task_id = ? AND is_deleted = 0 AND status = 'pending'
            """,
            (now, int(task_id)),
        )
        return cur.rowcount
    if old_status == "archived" and new_status != "archived":
        cur = conn.execute(
            """
            UPDATE schedules
            SET status = 'pending', auto_completed_by_task = 0, updated_at = ?
            WHERE task_id = ? AND is_deleted = 0 AND auto_completed_by_task = 1
            """,
            (now, int(task_id)),
        )
        return cur.rowcount
    return 0


def cleanup_schedules_on_task_delete(conn: sqlite3.Connection, task_id: int) -> Dict[str, int]:
    """
    Q9-A：删除待办时：
    - 软删除名下未改动过的弱识别自动日程（is_auto_weak=1）；
    - 保留用户手动添加/编辑过的正式日程（is_auto_weak=0），仅解绑 task_id=NULL。
    """
    now = _now_str()
    cur_del = conn.execute(
        """
        UPDATE schedules
        SET is_deleted = 1, deleted_at = ?, task_id = NULL, updated_at = ?
        WHERE task_id = ? AND is_auto_weak = 1 AND is_deleted = 0
        """,
        (now, now, int(task_id)),
    )
    cur_keep = conn.execute(
        """
        UPDATE schedules
        SET task_id = NULL, updated_at = ?
        WHERE task_id = ? AND is_auto_weak = 0 AND is_deleted = 0
        """,
        (now, int(task_id)),
    )
    return {"soft_deleted_weak": cur_del.rowcount, "preserved_manual": cur_keep.rowcount}


# ==================== 移动端低 Token 速览摘要 ====================

def compute_schedule_digest_etag(
    conn: sqlite3.Connection,
    query_sig: str = "",
) -> str:
    row = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS mx, COALESCE(SUM(id), 0) AS sm FROM schedules"
    ).fetchone()
    raw = f"{row['c']}|{row['mx']}|{row['sm']}|{date.today().isoformat()}|{query_sig}"
    return '"' + hashlib.md5(raw.encode("utf-8")).hexdigest()[:16] + '"'


def build_schedule_digest(
    conn: sqlite3.Connection,
    *,
    range_mode: str = "upcoming",
    include_weak: bool = True,
    include_private: bool = True,
    max_chars: int = 1500,
    today: Optional[date] = None,
    cache_tag: Optional[str] = None,
) -> Dict[str, Any]:
    """生成适合手机竖屏与 Agent 直接回复的极简纯文本日程速览。"""
    today = today or date.today()
    mode = (range_mode or "upcoming").strip().lower()
    if mode == "today":
        s_d = today.strftime("%Y-%m-%d")
        e_d = s_d
        label = f"今日日程（{s_d} {WEEKDAY_CN[today.weekday()]}）"
    elif mode == "tomorrow":
        tm = today + timedelta(days=1)
        s_d = tm.strftime("%Y-%m-%d")
        e_d = s_d
        label = f"明日日程（{s_d} {WEEKDAY_CN[tm.weekday()]}）"
    elif mode == "week":
        s_d = today.strftime("%Y-%m-%d")
        e_d = (today + timedelta(days=6)).strftime("%Y-%m-%d")
        label = f"近7天日程（{s_d} ~ {e_d}）"
    elif mode == "all":
        s_d, e_d = "", ""
        label = "全部未完成日程"
    else:
        mode = "upcoming"
        s_d = today.strftime("%Y-%m-%d")
        e_d = (today + timedelta(days=14)).strftime("%Y-%m-%d")
        label = f"近期日程（{s_d} ~ {e_d}）"

    page_info: Dict[str, Any] = {}
    items = list_schedules(
        conn,
        page_info=page_info,
        start=s_d,
        end=e_d,
        status="pending",
        include_weak=include_weak,
        include_private=include_private,
        limit=100,
    )

    total = page_info["total"]
    more = f"（仅列前 {len(items)} 项）" if page_info["has_more"] else ""
    lines = [f"📅 {label} · 共 {total} 项{more}"]
    if not items:
        lines.append("（暂无待办日程安排）")
    else:
        cur_day = ""
        for it in items:
            sd = it["start_date"]
            if sd != cur_day:
                cur_day = sd
                d_obj = _parse_date_safe(sd)
                wk = WEEKDAY_CN[d_obj.weekday()] if d_obj else ""
                rel = "今天" if d_obj == today else ("明天" if d_obj == today + timedelta(days=1) else "")
                tag = f"（{rel}）" if rel else ""
                lines.append(f"\n【{sd} {wk}{tag}】")
            t_str = "全天" if it["all_day"] else (
                f"{it['start_time']}-{it['end_time']}" if it.get("end_time") else (it.get("start_time") or "全天")
            )
            span_str = f" [至{it['end_date']}]" if it.get("end_date") else ""
            weak_str = " (待办自动)" if it.get("is_auto_weak") else ""
            loc_str = f" @{it['location']}" if it.get("location") else ""
            task_str = f" [待办#{it['task_id']}]" if it.get("task_id") else ""
            lines.append(f"- #{it['id']} [{it['category']}] {t_str}{span_str} {it['title']}{loc_str}{task_str}{weak_str}")

    text = "\n".join(lines).strip()
    lim_chars = max(200, min(int(max_chars or 1500), 8000))
    truncated = page_info["has_more"]
    if len(text) > lim_chars:
        text = text[: lim_chars - 18].rstrip() + "\n…（内容已截断）"
        truncated = True

    etag = cache_tag or compute_schedule_digest_etag(
        conn,
        query_sig=f"{mode}|{int(include_weak)}|{int(include_private)}|{lim_chars}",
    )
    return {
        "ok": True,
        "range": mode,
        "count": total,
        "truncated": truncated,
        "etag": etag,
        "text": text,
        "schedules": items,
    }
