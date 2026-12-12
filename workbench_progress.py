"""Stable progress entry identities and lossless task README round trips."""
import hashlib
import json
import re
from collections import defaultdict, deque
from uuid import NAMESPACE_URL, uuid4, uuid5

ID = re.compile(r"[a-f0-9]{32}")
MARKER = re.compile(r" <!-- gw_progress:([a-f0-9]{32}) -->\s*$")
TIMED = re.compile(r"^-\s*\*\*\x60?([^\x60*]+)\x60?\*\*[：:] ?(.*)$")


class ProgressConflict(ValueError):
    """The requested entry or progress list changed since the client read it."""


def _value(row):
    return str(row.get("time") or "").strip(), str(row.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")


def normalize(entries, task_id):
    """Add deterministic IDs to legacy lists without doing writes during GET."""
    output, used, seen = [], set(), defaultdict(int)
    for row in entries if isinstance(entries, list) else ():
        if isinstance(row, str):
            row = {"text": row}
        if not isinstance(row, dict):
            continue
        stamp, body = _value(row)
        ident = str(row.get("id") or "")
        key = (stamp, body)
        if not ID.fullmatch(ident) or ident in used:
            while True:
                name = json.dumps([task_id, stamp, body, seen[key]], ensure_ascii=False)
                seen[key] += 1
                ident = uuid5(NAMESPACE_URL, "gw-progress:" + name).hex
                if ident not in used:
                    break
        used.add(ident)
        output.append({"id": ident, "time": stamp, "text": body})
    return output


def revision(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def serialized(entries, task_id):
    return [{**row, "revision": revision(row)} for row in normalize(entries, task_id)]


def format_markdown(entries, task_id):
    lines = []
    for row in normalize(entries, task_id):
        first, *rest = row["text"].split("\n")
        stamp = row["time"].replace(chr(96), "").replace("*", "").replace("\n", " ") or "未记时"
        mark = chr(96)
        lines.append(f"- **{mark}{stamp}{mark}**：{first} <!-- gw_progress:{row['id']} -->")
        lines.extend("    " + line for line in rest)
    return lines


def parse_markdown(text, previous, task_id, fallback_time):
    pool = defaultdict(deque)
    for row in normalize(previous, task_id):
        pool[_value(row)].append(row["id"])
    entries = []
    for line in text.splitlines():
        if entries and line.startswith("    "):
            entries[-1]["text"] += "\n" + line[4:]
            continue
        line = line.lstrip()
        if not line.startswith("-") or line.strip() in ("- （暂无进展记录）", "- 暂无进展记录"):
            continue
        match = MARKER.search(line)
        ident = match.group(1) if match else ""
        if match:
            line = line[:match.start()]
        timed = TIMED.match(line)
        label, message = (timed.group(1).strip(), timed.group(2)) if timed else (fallback_time, re.sub(r"^-\s*", "", line).strip())
        if label == "未记时":
            label = ""
        if not timed and not message:
            continue
        entries.append({"id": ident, "time": label, "text": message})
    # Pre-marker README files can be carried forward without changing IDs.
    for row in entries:
        key = _value(row)
        if not row["id"] and not pool[key]:
            neighbors = [k for k,v in pool.items() if v and k[1] == key[1]]
            if len(neighbors) == 1:
                row["time"] = neighbors[0][0]
                key = _value(row)
        if not row["id"] and pool[key]:
            row["id"] = pool[key].popleft()
    return normalize(entries, task_id)


def _text(value):
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def apply(entries, task_id, body, timestamp):
    rows = normalize(entries, task_id)
    if "append_progress" in body:
        message = _text(body["append_progress"])
        if message:
            rows.insert(0, {"id": uuid4().hex, "time": timestamp, "text": message})
    elif "edit_progress" in body or "delete_progress" in body:
        editing = "edit_progress" in body
        selector = body.get("edit_progress" if editing else "delete_progress")
        if not isinstance(selector, dict):
            raise ProgressConflict("请刷新后按进展记录重新操作，旧列表序号已停用。")
        index = next((i for i,row in enumerate(rows) if row["id"] == selector.get("id")), None)
        if index is None or selector.get("revision") != revision(rows[index]):
            raise ProgressConflict("这条进展已变更或删除，请刷新后重试。")
        if editing:
            message = _text(selector.get("text"))
            if not message:
                raise ValueError("进展正文不能为空。")
            rows[index]["text"] = message
        else:
            rows.pop(index)
    elif body.get("clear_progress") or body.get("progress_logs") is not None:
        if body.get("progress_revision") != revision(rows):
            raise ProgressConflict("进展列表已有更新，请刷新后重试。")
        if not body.get("clear_progress") and not isinstance(body.get("progress_logs"), list):
            raise ValueError("进展列表无效。")
        rows = [] if body.get("clear_progress") else normalize(body["progress_logs"], task_id)
    elif "restore_progress" in body:
        restore = body["restore_progress"]
        if not isinstance(restore, dict) or not isinstance(restore.get("entries"), list):
            raise ValueError("恢复的进展记录无效。")
        existing = {row["id"] for row in rows}
        # Undo adds only the deleted entries, never rewinds other people's edits.
        additions = [row for row in normalize(restore["entries"], task_id) if row["id"] not in existing]
        at = next((i+1 for i,row in enumerate(rows) if row["id"] == restore.get("after")), None)
        if at is None:
            at = next((i for i,row in enumerate(rows) if row["id"] == restore.get("before")), len(rows))
        rows[at:at] = additions
    return rows
