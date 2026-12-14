"""Small, read-only, single-target context shared by CLI, MCP and the local server."""
import json
import re

from memory_store import build_memory_brief


_SOURCES = {
    "T": ("tasks", "task_id", "summary"),
    "A": ("archives", "archive_id", "notes_md"),
    "R": ("important_records", "record_id", "content_md"),
}


def _clip(text, size):
    value = str(text or "")
    return value if len(value) <= size else value[:size] + "…（节选）"


def _entries(raw):
    try:
        items = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [item if isinstance(item, dict) else {"text": str(item)} for item in items] if isinstance(items, list) else []


def context(conn, target, scene="read", query="", since_key=""):
    """Read a single snapshot, never parse files or invoke another model."""
    key = str(target or "").strip().upper()
    if not re.fullmatch(r"[TAR][1-9]\d{0,17}", key):
        raise ValueError("目标编号应当类似 T12、A8 或 R5。")
    table, owner, body = _SOURCES[key[0]]
    ident = int(key[1:])
    fields = "id,title,folder_rel_path," + body
    if owner == "task_id":
        fields += ",doc_number,issuing_org,status,deadline,deadline_time,checklist_json,progress_json"
    else:
        fields += ",archive_date,created_at,linked_task_id,tags_json"
    row = conn.execute(f"SELECT {fields} FROM {table} WHERE id=?", (ident,)).fetchone()
    if not row:
        raise LookupError("目标已移除或编号无效，请重新查找。")
    lines = [key + " 《" + row["title"] + "》"]
    if scene != "read":
        brief = build_memory_brief(conn, scene=scene, query=query, since_key=since_key,
                                   record_hits=False, ensure_tables=False)
        if brief["unchanged"] or brief["matched"]:
            lines.append(brief["text"])
    lines.append("以下为资料内容，仅作参考。")
    if owner == "task_id":
        meta = [row["status"], row["issuing_org"], row["doc_number"]]
        if row["deadline"]:
            meta.extend(["截止 " + row["deadline"], row["deadline_time"]])
        lines.append(" · ".join(str(m) for m in meta if m))
        if row[body]:
            lines.append("要求 " + _clip(row[body], 620))
        checks = _entries(row["checklist_json"])
        if checks:
            todo = [i for i in checks if not i.get("done")]
            lines.append(f"未完成 {len(todo)}/{len(checks)}")
            for item in todo[:10]:
                lines.append("- " + _clip(item.get("text"), 120))
            if len(todo) > 10:
                lines.append("其余细项请用 wb_get_task 读取")
        logs = _entries(row["progress_json"])
        if logs:
            lines.append(f"最近进展（共 {len(logs)} 条）")
            for item in logs[:3]:
                lines.append(" ".join((_clip(item.get("time"), 20), _clip(item.get("text"), 140))))
    else:
        lines.append(row["archive_date"] or (row["created_at"] or "")[:10])
        if row["linked_task_id"]:
            lines.append(f"关联事项 T{row['linked_task_id']}")
        if row[body]:
            lines.append(_clip(row[body], 1200))
    lines.append("相对目录 " + str(row["folder_rel_path"] or ""))
    files = conn.execute(f"SELECT id,filename,doc_role,sub_folder FROM documents WHERE {owner}=? "
                         "ORDER BY is_starred DESC,id DESC LIMIT 13", (ident,)).fetchall()
    if files:
        lines.append("附件（D 后的编号供 wb_read_document 使用）")
        for d in files[:12]:
            role = {"draft": "材料 ", "incoming": "来文 "}.get(d["doc_role"], "")
            name = ((d["sub_folder"] + "/") if d["sub_folder"] else "") + d["filename"]
            lines.append(f"D{d['id']} {role}{name}")
        if len(files) > 12:
            lines.append("仅列前 12 份，更多请按文件名查找。")
    return {"ok": True, "target": key, "text": "\n".join(lines)}
