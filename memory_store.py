#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
memory_store.py — 业务记忆、场景简报和红头配置。
保留用户原文，按场景、触发词和字符预算选择完整条目。简报缓存与场景及版本绑定。
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VALID_KINDS = ("contact", "redhead", "recipient", "rule")
KIND_LABELS = {
    "contact": "联络名片",
    "redhead": "红头配置",
    "recipient": "发文对象",
    "rule": "注意事项",
}

VALID_SCOPES = ("global", "draft", "task", "report", "archive", "mobile", "feedback", "edit", "search", "always")
SCOPE_LABELS = {
    "global": "通用（自动匹配）",
    "always": "各场景必读",
    "feedback": "意见反馈",
    "edit": "改写原件",
    "search": "资料问答",
    "draft": "起草排版",
    "task": "收文建档",
    "report": "汇报总结",
    "archive": "资料保存",
    "mobile": "手机端",
}

VALID_REVIEW_STATUS = ("approved", "pending_review")
MIRROR_FILENAME = "00_业务记忆与规则.md"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_memory_tables(conn: sqlite3.Connection) -> None:
    """幂等初始化常驻记忆表与版本号元表。"""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS agent_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mem_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL DEFAULT 'rule',
            scope TEXT NOT NULL DEFAULT 'global',
            priority INTEGER NOT NULL DEFAULT 2,
            title TEXT NOT NULL,
            rule_text TEXT NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '{}',
            triggers_json TEXT NOT NULL DEFAULT '[]',
            enabled INTEGER NOT NULL DEFAULT 1,
            review_status TEXT NOT NULL DEFAULT 'approved',
            source TEXT NOT NULL DEFAULT 'user_ui',
            hit_count INTEGER NOT NULL DEFAULT 0,
            last_used_at TEXT DEFAULT '',
            reviewed_at TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS memory_meta (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_memories_active
            ON agent_memories(enabled, review_status, scope, priority ASC, id ASC);

        CREATE INDEX IF NOT EXISTS idx_memories_kind
            ON agent_memories(kind, enabled, priority ASC);
        """
    )
    if "reviewed_at" not in {r[1] for r in conn.execute("PRAGMA table_info(agent_memories)")}:
        conn.execute("ALTER TABLE agent_memories ADD COLUMN reviewed_at TEXT DEFAULT ''")
    row = conn.execute("SELECT v FROM memory_meta WHERE k = 'revision'").fetchone()
    if row is None:
        conn.execute("INSERT OR IGNORE INTO memory_meta(k, v) VALUES ('revision', '1')")


def get_memory_revision(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT v FROM memory_meta WHERE k = 'revision'").fetchone()
        return int(row[0]) if row else 1
    except Exception:
        return 1


def bump_memory_revision(conn: sqlite3.Connection) -> int:
    conn.execute(
        "INSERT INTO memory_meta(k, v) VALUES ('revision', '2') "
        "ON CONFLICT(k) DO UPDATE SET v = CAST(CAST(v AS INTEGER) + 1 AS TEXT)"
    )
    return get_memory_revision(conn)


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        val = json.loads(str(raw))
        return val if isinstance(val, type(default)) else default
    except Exception:
        return default


def _normalize_mem_key(mem_key: str, kind: str, title: str) -> str:
    k = re.sub(r"[^a-zA-Z0-9._\-]+", "_", (mem_key or "").strip()).strip("._-")
    if k:
        return k[:64]
    digest = hashlib.sha1(f"{kind}:{title}".encode("utf-8")).hexdigest()[:8]
    return f"{kind}.{digest}"


def _normalize_triggers(raw: Any) -> List[str]:
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str):
        items = [x.strip() for x in re.split(r"[,，、;\s]+", raw) if x.strip()]
    else:
        items = []
    seen = set()
    out: List[str] = []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it[:24])
    return out[:12]


def _serialize_memory_row(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    meta = _safe_json_loads(d.get("meta_json"), {})
    triggers = _safe_json_loads(d.get("triggers_json"), [])
    return {
        "id": d["id"],
        "mem_key": d["mem_key"],
        "kind": d["kind"],
        "kind_label": KIND_LABELS.get(d["kind"], d["kind"]),
        "scope": d["scope"],
        "scope_label": SCOPE_LABELS.get(d["scope"], d["scope"]),
        "priority": int(d.get("priority", 2)),
        "title": d["title"],
        "rule_text": d["rule_text"],
        "meta": meta,
        "triggers": triggers,
        "enabled": bool(d.get("enabled", 1)),
        "review_status": d.get("review_status", "approved"),
        "source": d.get("source", "user_ui"),
        "hit_count": int(d.get("hit_count", 0)),
        "last_used_at": d.get("last_used_at") or "",
        "reviewed_at": d.get("reviewed_at") or "",
        "created_at": d.get("created_at") or "",
        "updated_at": d.get("updated_at") or "",
    }


def sync_memories_to_markdown(conn: sqlite3.Connection, ws_root: Optional[Path]) -> Optional[Path]:
    """将全部业务记忆同步输出为人类可读的本地 Markdown 镜像。"""
    if ws_root is None:
        return None
    try:
        ws_root = Path(ws_root)
        if not ws_root.exists():
            return None
        rev = get_memory_revision(conn)
        rows = conn.execute(
            "SELECT * FROM agent_memories ORDER BY kind ASC, priority ASC, id ASC"
        ).fetchall()
        items = [_serialize_memory_row(r) for r in rows]

        lines: List[str] = [
            "# 🧠 科室常驻业务记忆与红头规则库",
            f"<!-- gw_mem_rev: {rev} | updated_at: {_now_str()} -->",
            "",
            "> 本文件由工作台自动同步生成，供人工随时查阅。建议在工作台【🧠 记忆与规则】页签或通过 Agent 指令实时修改。",
            "",
        ]
        by_kind: Dict[str, List[Dict[str, Any]]] = {k: [] for k in VALID_KINDS}
        for it in items:
            by_kind.setdefault(it["kind"], []).append(it)

        for kind in VALID_KINDS:
            group = by_kind.get(kind) or []
            lines.append(f"## {KIND_LABELS[kind]}（{len(group)}）")
            lines.append("")
            if not group:
                lines.append("_暂无条目_")
                lines.append("")
                continue
            for it in group:
                status_tag = "启用" if it["enabled"] else "已停用"
                if it["review_status"] == "pending_review":
                    status_tag += " · 待审核"
                lines.append(
                    f"- **[P{it['priority']}][{it['mem_key']}] {it['title']}** "
                    f"（{it['scope_label']}｜{status_tag}）"
                )
                lines.append(f"  - 内容：{it['rule_text']}")
                if it["kind"] == "redhead" and it["meta"]:
                    m = it["meta"]
                    parts = []
                    if m.get("display_header"):
                        parts.append(f"抬头={m['display_header']}")
                    if m.get("doc_num_prefix"):
                        parts.append(f"代字={m['doc_num_prefix']}")
                    if m.get("default_recipients"):
                        parts.append(f"主送={m['default_recipients']}")
                    if m.get("default_cc"):
                        parts.append(f"抄送={m['default_cc']}")
                    if m.get("issuer_name"):
                        parts.append(f"印发={m['issuer_name']}")
                    if parts:
                        lines.append(f"  - 红头参数：{' ｜ '.join(parts)}")
                if it["triggers"]:
                    lines.append(f"  - 触发词：{', '.join(it['triggers'])}")
            lines.append("")

        target = ws_root / MIRROR_FILENAME
        tmp = ws_root / f".{MIRROR_FILENAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp.write_text("\n".join(lines), encoding="utf-8")
            tmp.replace(target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return target
    except Exception:
        return None


def list_memories(
    conn: sqlite3.Connection,
    kind: str = "",
    scope: str = "",
    enabled_only: bool = False,
    include_pending: bool = True,
    query: str = "",
) -> Dict[str, Any]:
    init_memory_tables(conn)
    sql = "SELECT * FROM agent_memories WHERE 1=1"
    params: List[Any] = []
    if kind and kind in VALID_KINDS:
        sql += " AND kind = ?"
        params.append(kind)
    if scope and scope in VALID_SCOPES:
        sql += " AND scope = ?"
        params.append(scope)
    if enabled_only:
        sql += " AND enabled = 1"
    if not include_pending:
        sql += " AND review_status = 'approved'"
    sql += " ORDER BY CASE review_status WHEN 'pending_review' THEN 0 ELSE 1 END, enabled DESC, priority ASC, id ASC"

    rows = conn.execute(sql, params).fetchall()
    items = [_serialize_memory_row(r) for r in rows]

    q = (query or "").strip().lower()
    if q:
        terms = [t for t in re.split(r"\s+", q) if t]
        filtered = []
        for it in items:
            hay = " ".join(
                [
                    it["mem_key"],
                    it["title"],
                    it["rule_text"],
                    " ".join(it["triggers"]),
                    json.dumps(it["meta"], ensure_ascii=False),
                ]
            ).lower()
            if all(t in hay for t in terms):
                filtered.append(it)
        items = filtered

    all_rows = conn.execute(
        "SELECT kind, enabled, review_status FROM agent_memories"
    ).fetchall()
    counts = {k: 0 for k in VALID_KINDS}
    active_count = 0
    pending_count = 0
    for r in all_rows:
        k = r["kind"]
        if k in counts:
            counts[k] += 1
        if r["enabled"] and r["review_status"] == "approved":
            active_count += 1
        if r["review_status"] == "pending_review":
            pending_count += 1

    return {
        "ok": True,
        "revision": get_memory_revision(conn),
        "total": len(items),
        "active_count": active_count,
        "pending_count": pending_count,
        "counts_by_kind": counts,
        "memories": items,
    }


def upsert_memory(
    conn: sqlite3.Connection,
    payload: Dict[str, Any],
    ws_root: Optional[Path] = None,
) -> Dict[str, Any]:
    init_memory_tables(conn)
    title = str(payload.get("title") or "").strip()
    rule_text = str(payload.get("rule_text") or payload.get("content") or "").strip()
    if not title:
        raise ValueError("标题 title 不能为空")
    if not rule_text:
        raise ValueError("规则/记忆内容 rule_text 不能为空")

    kind = str(payload.get("kind") or "rule").strip().lower()
    if kind not in VALID_KINDS:
        raise ValueError(f"无效的分类 kind: {kind}，可选: {', '.join(VALID_KINDS)}")

    scope = str(payload.get("scope") or "global").strip().lower()
    if scope not in VALID_SCOPES:
        scope = "global"

    try:
        priority = int(payload.get("priority", 2))
    except Exception:
        priority = 2
    priority = max(1, min(3, priority))

    enabled = 1 if payload.get("enabled", True) else 0
    source = str(payload.get("source") or "user_ui").strip()[:32] or "user_ui"
    review_status = str(payload.get("review_status") or "approved").strip()
    if review_status not in VALID_REVIEW_STATUS:
        review_status = "approved"

    meta_raw = payload.get("meta")
    if isinstance(meta_raw, str):
        meta = _safe_json_loads(meta_raw, {})
    elif isinstance(meta_raw, dict):
        meta = meta_raw
    else:
        meta = {}

    triggers = _normalize_triggers(payload.get("triggers"))
    now = _now_str()

    target_id = payload.get("id")
    existing = None
    if target_id is not None and str(target_id).isdigit():
        existing = conn.execute(
            "SELECT * FROM agent_memories WHERE id = ?", (int(target_id),)
        ).fetchone()

    mem_key = _normalize_mem_key(str(payload.get("mem_key") or payload.get("key") or ""), kind, title)
    if existing is None:
        existing = conn.execute(
            "SELECT * FROM agent_memories WHERE mem_key = ?", (mem_key,)
        ).fetchone()

    if existing is not None:
        # 保留原 mem_key（除非显式改名且不冲突）
        final_key = mem_key if payload.get("mem_key") or payload.get("key") else existing["mem_key"]
        if final_key != existing["mem_key"]:
            conflict = conn.execute(
                "SELECT id FROM agent_memories WHERE mem_key = ? AND id != ?",
                (final_key, existing["id"]),
            ).fetchone()
            if conflict is not None:
                final_key = existing["mem_key"]
        conn.execute(
            """
            UPDATE agent_memories
            SET mem_key=?, kind=?, scope=?, priority=?, title=?, rule_text=?,
                meta_json=?, triggers_json=?, enabled=?, review_status=?, source=?, updated_at=?
            WHERE id=?
            """,
            (
                final_key,
                kind,
                scope,
                priority,
                title[:48],
                rule_text[:600],
                json.dumps(meta, ensure_ascii=False),
                json.dumps(triggers, ensure_ascii=False),
                enabled,
                review_status,
                source,
                now,
                existing["id"],
            ),
        )
        mem_id = existing["id"]
        action = "updated"
    else:
        cur = conn.execute(
            """
            INSERT INTO agent_memories
                (mem_key, kind, scope, priority, title, rule_text, meta_json, triggers_json,
                 enabled, review_status, source, hit_count, last_used_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
            """,
            (
                mem_key,
                kind,
                scope,
                priority,
                title[:48],
                rule_text[:600],
                json.dumps(meta, ensure_ascii=False),
                json.dumps(triggers, ensure_ascii=False),
                enabled,
                review_status,
                source,
                now,
                now,
            ),
        )
        mem_id = cur.lastrowid
        action = "created"

    prev_reviewed = str(existing["reviewed_at"] or "") if existing is not None and "reviewed_at" in existing.keys() else ""
    reviewed_at = now if source == "user_ui" and review_status == "approved" else (prev_reviewed if review_status == "approved" else "")
    conn.execute("UPDATE agent_memories SET reviewed_at=? WHERE id=?", (reviewed_at, mem_id))
    rev = bump_memory_revision(conn)
    row = conn.execute("SELECT * FROM agent_memories WHERE id = ?", (mem_id,)).fetchone()
    sync_memories_to_markdown(conn, ws_root)
    return {
        "ok": True,
        "action": action,
        "revision": rev,
        "memory": _serialize_memory_row(row),
    }


def _find_memory_row(conn: sqlite3.Connection, id_or_key: Any) -> Optional[sqlite3.Row]:
    val = str(id_or_key or "").strip()
    if not val:
        return None
    if val.isdigit():
        row = conn.execute("SELECT * FROM agent_memories WHERE id = ?", (int(val),)).fetchone()
        if row:
            return row
    return conn.execute("SELECT * FROM agent_memories WHERE mem_key = ?", (val,)).fetchone()


def toggle_memory(
    conn: sqlite3.Connection,
    id_or_key: Any,
    enabled: Optional[bool] = None,
    ws_root: Optional[Path] = None,
) -> Dict[str, Any]:
    init_memory_tables(conn)
    row = _find_memory_row(conn, id_or_key)
    if not row:
        raise KeyError(f"未找到记忆条目: {id_or_key}")
    new_enabled = (0 if row["enabled"] else 1) if enabled is None else (1 if enabled else 0)
    conn.execute(
        "UPDATE agent_memories SET enabled=?, updated_at=? WHERE id=?",
        (new_enabled, _now_str(), row["id"]),
    )
    rev = bump_memory_revision(conn)
    updated = conn.execute("SELECT * FROM agent_memories WHERE id = ?", (row["id"],)).fetchone()
    sync_memories_to_markdown(conn, ws_root)
    return {"ok": True, "revision": rev, "memory": _serialize_memory_row(updated)}


def approve_memory(
    conn: sqlite3.Connection,
    id_or_key: Any,
    ws_root: Optional[Path] = None,
) -> Dict[str, Any]:
    init_memory_tables(conn)
    row = _find_memory_row(conn, id_or_key)
    if not row:
        raise KeyError(f"未找到记忆条目: {id_or_key}")
    now = _now_str()
    conn.execute(
        "UPDATE agent_memories SET review_status='approved', enabled=1, updated_at=?, reviewed_at=? WHERE id=?",
        (now, now, row["id"]),
    )
    rev = bump_memory_revision(conn)
    updated = conn.execute("SELECT * FROM agent_memories WHERE id = ?", (row["id"],)).fetchone()
    sync_memories_to_markdown(conn, ws_root)
    return {"ok": True, "revision": rev, "memory": _serialize_memory_row(updated)}


def delete_memory(
    conn: sqlite3.Connection,
    id_or_key: Any,
    ws_root: Optional[Path] = None,
) -> Dict[str, Any]:
    init_memory_tables(conn)
    row = _find_memory_row(conn, id_or_key)
    if not row:
        raise KeyError(f"未找到记忆条目: {id_or_key}")
    conn.execute("DELETE FROM agent_memories WHERE id = ?", (row["id"],))
    rev = bump_memory_revision(conn)
    sync_memories_to_markdown(conn, ws_root)
    return {"ok": True, "revision": rev, "deleted_id": row["id"], "deleted_key": row["mem_key"]}


def _format_memory_line(it: Dict[str, Any]) -> str:
    line = f"[P{it['priority']}][{it['kind']}][{it['mem_key']}] {it['title']}：{it['rule_text']}"
    if it["kind"] == "redhead" and it["meta"]:
        m = it["meta"]
        extras = []
        if m.get("display_header"):
            extras.append(f"抬头={m['display_header']}")
        if m.get("doc_num_prefix"):
            extras.append(f"代字={m['doc_num_prefix']}")
        if m.get("default_recipients"):
            extras.append(f"主送={m['default_recipients']}")
        if m.get("default_cc"):
            extras.append(f"抄送={m['default_cc']}")
        if extras:
            line += "（" + "｜".join(extras) + "）"
    return line


# 兼容既有通用规则的稳定键。只声明适用操作，不存业务内容，不改用户数据库。
# 设置了具体范围或触发词，优先按用户设置。可选 always 显式取消自动分流。
_RULE_SCENES = {
    "rule.naming_prefix": ("task", "draft", "archive", "feedback", "edit"),
    "rule.title_plain": ("task",),
    "rule.no_notes": ("task", "draft", "feedback", "edit"),
    "rule.role_conservative": ("task", "draft", "feedback"),
    "rule.solicit_feedback": ("feedback",),
    "rule.doc_backup": ("edit",),
}
_SCENE_TERMS = {
    "feedback": ("征求意见反馈", "无意见", "反馈件", "收意见", "意见回函", "反馈归档"),
    "edit": ("改写", "覆盖", "备份", "修改原", "修订", "更新原", "另存", "修改已有"),
}


def _brief_reason(it, scene, query):
    """空字符串表示跳过。P1 是同一场景内的排序，不改变条目的适用范围。"""
    if scene == "all":
        return "全部启用项"
    scope = it["scope"]
    if scope == "always":
        return "各场景必读"
    triggered = next((t for t in it["triggers"] if t and t.lower() in query), "")
    inferred = {s for s, terms in _SCENE_TERMS.items() if any(t in query for t in terms)}
    if scope != "global" and scope != scene and scope not in inferred:
        return ""
    if triggered:
        return "命中触发词 " + triggered
    if it["triggers"]:
        return ""
    if it["priority"] >= 3:
        return ""
    if scope != "global":
        return SCOPE_LABELS.get(scope, scope)
    suggested = _RULE_SCENES.get(it["mem_key"])
    if suggested:
        if scene in suggested or inferred.intersection(suggested):
            return "按规则用途匹配"
        return ""
    return "通用"


def _brief_line(it):
    # 简报只去掉重复的内部标识，保留正文、标题和红头元数据。
    return _format_memory_line(it).split("] ", 1)[-1]


def build_memory_brief(
    conn: sqlite3.Connection,
    scene: str = "",
    since_rev: int = 0,
    max_items: int = 8,
    max_chars: int = 800,
    record_hits: bool = True,
    *, ensure_tables: bool = True, query: str = "", since_key: str = "",
) -> Dict[str, Any]:
    """返回完整规则，连同标题与换行计入字符预算。预览和内置 AI 走只读快照。"""
    if ensure_tables:
        init_memory_tables(conn)
    rev = get_memory_revision(conn)
    raw_scene = str(scene or "").strip().lower()
    scene = raw_scene or "task"
    if scene not in VALID_SCOPES + ("all",):
        raise ValueError("无法识别简报场景，请选择收文、起草、改写、反馈、存资料或汇总等场景。")
    q = " ".join(str(query or "").lower().split())[:4096]
    max_items = max(1, min(100, int(max_items)))
    max_chars = max(1, min(16000, int(max_chars)))
    # 即使两个资料库的版本号相同，也不能跨库复用上下文。
    rows = conn.execute("SELECT * FROM agent_memories WHERE enabled=1 AND review_status='approved'").fetchall()
    candidates = []
    for row in rows:
        it = _serialize_memory_row(row)
        reason = _brief_reason(it, scene, q)
        if reason:
            it["reason"] = reason
            candidates.append(it)
    candidates.sort(key=lambda x: (x["priority"], not x["reason"].startswith("命中"),
                                   x["scope"] != scene, x["id"]))
    signature = [2, rev, scene, q, max_items, max_chars, [_brief_line(it) for it in candidates]]
    key = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode()).hexdigest()[:16]
    base = {"ok": True, "revision": rev, "scene": scene, "cache_key": key, "budget": max_chars,
            "available": len(rows), "matched": len(candidates)}
    # 旧版仅有版本号。只兼容不带场景、查询和自定义预算的老调用。
    legacy = not since_key and not raw_scene and not q and (max_items, max_chars) == (8, 800)
    if key == since_key or (legacy and str(since_rev) == str(rev)):
        return dict(base, unchanged=True, count=0, text=f"OK rev={rev} (unchanged)"[:max_chars],
                    memories=[], omitted=0)
    header = f"[GW-MEM {scene} rev={rev} key={key}]"
    lines, selected = [], []
    used = len(header)
    for it in candidates:
        if len(selected) >= max_items:
            break
        line = _brief_line(it)
        if used + len(line) + 1 > max_chars:
            continue
        selected.append(it)
        lines.append(line)
        used += len(line) + 1
    omitted = len(candidates) - len(selected)
    if omitted:
        warning = f"另有{omitted}条超出预算，可用 wb_mem_search"
        if used + len(warning) + 1 <= max_chars:
            lines.append(warning)
        else:
            # MCP 纯文本调用者也必须知道有遗漏。空间不足先省去缓存键，保留整条规则。
            header = f"[另有{omitted}条未列出]" if selected else warning
    elif not selected:
        lines.append("无匹配规则")
    if record_hits and selected:
        ids = [it["id"] for it in selected]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE agent_memories SET hit_count=hit_count+1,last_used_at=? WHERE id IN ({placeholders})",
            [_now_str()] + ids,
        )
    text = "\n".join([header] + lines)[:max_chars]
    return dict(base, unchanged=False, count=len(selected), text=text, memories=selected, omitted=omitted)


def search_memories(
    conn: sqlite3.Connection,
    query: str,
    kind: str = "",
    scope: str = "",
    top_k: int = 5,
) -> Dict[str, Any]:
    """L1 按关键词/触发词检索相关业务记忆与红头模板。"""
    init_memory_tables(conn)
    sql = "SELECT * FROM agent_memories WHERE enabled = 1 AND review_status = 'approved'"
    params: List[Any] = []
    if kind and kind in VALID_KINDS:
        sql += " AND kind = ?"
        params.append(kind)
    if scope and scope in VALID_SCOPES:
        sql += " AND (scope = ? OR scope = 'global')"
        params.append(scope)

    rows = conn.execute(sql, params).fetchall()
    q = (query or "").strip().lower()
    terms = [t for t in re.split(r"[\s,，、/]+", q) if t]

    scored: List[Tuple[int, Dict[str, Any]]] = []
    for r in rows:
        it = _serialize_memory_row(r)
        if not terms:
            scored.append((10 - it["priority"], it))
            continue
        score = 0
        title_l = it["title"].lower()
        key_l = it["mem_key"].lower()
        rule_l = it["rule_text"].lower()
        trig_l = " ".join(it["triggers"]).lower()
        meta_l = json.dumps(it["meta"], ensure_ascii=False).lower()
        for t in terms:
            if t in trig_l:
                score += 6
            if t in title_l or t in key_l:
                score += 5
            if t in rule_l:
                score += 3
            if t in meta_l:
                score += 3
        if any(t.lower() in q for t in it["triggers"] if t):
            score += 8
        if score > 0:
            score += max(0, 4 - it["priority"])
            scored.append((score, it))

    scored.sort(key=lambda x: (-x[0], x[1]["priority"], x[1]["id"]))
    top_k = max(1, min(20, int(top_k or 5)))
    hits = [it for _, it in scored[:top_k]]

    rev = get_memory_revision(conn)
    if not hits:
        text = f"[GW-MEM-SEARCH rev={rev} | query={query} | hits=0]"
    else:
        text = (
            f"[GW-MEM-SEARCH rev={rev} | query={query} | hits={len(hits)}]\n"
            + "\n".join(_format_memory_line(it) for it in hits)
        )
    return {
        "ok": True,
        "revision": rev,
        "count": len(hits),
        "text": text,
        "memories": hits,
    }


def get_redhead_profiles(conn: sqlite3.Connection, *, ensure_tables: bool = True) -> List[Dict[str, Any]]:
    """返回所有启用的红头配置，供 gw_formatter.py 与前端导出弹窗直接联动。"""
    if ensure_tables:
        init_memory_tables(conn)
    rows = conn.execute(
        """
        SELECT * FROM agent_memories
        WHERE kind = 'redhead' AND enabled = 1 AND review_status = 'approved'
        ORDER BY priority ASC, id ASC
        """
    ).fetchall()
    profiles: List[Dict[str, Any]] = []
    for r in rows:
        it = _serialize_memory_row(r)
        m = it["meta"] or {}
        profiles.append(
            {
                "id": it["id"],
                "mem_key": it["mem_key"],
                "title": it["title"],
                "rule_text": it["rule_text"],
                "display_header": str(m.get("display_header") or it["title"]).strip(),
                "doc_num_prefix": str(m.get("doc_num_prefix") or "").strip(),
                "style_type": str(m.get("style_type") or "redhead").strip(),
                "default_recipients": str(m.get("default_recipients") or "").strip(),
                "default_cc": str(m.get("default_cc") or "").strip(),
                "issuer_name": str(m.get("issuer_name") or "").strip(),
                "triggers": it["triggers"],
            }
        )
    return profiles


def get_active_memory_prompt(
    conn: sqlite3.Connection,
    scope: str = "",
    max_chars: int = 800,
    *, ensure_tables: bool = True, query: str = "",
) -> Tuple[str, List[Dict[str, Any]]]:
    """供 ai_engine.py 注入 System Prompt 的轻量常驻记忆片段与命中列表。"""
    brief = build_memory_brief(
        conn,
        scene=scope,
        since_rev=0,
        max_items=8,
        max_chars=max_chars, query=query,
        record_hits=False,
        ensure_tables=ensure_tables,
    )
    mems = brief.get("memories") or []
    if not mems:
        return "", []
    lines = ["【本次适用规则】"]
    applied: List[Dict[str, Any]] = []
    for it in mems:
        lines.append("- " + _brief_line(it))
        applied.append({"id": it["id"], "mem_key": it["mem_key"], "title": it["title"], "kind": it["kind"]})
    return "\n".join(lines), applied
