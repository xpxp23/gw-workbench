"""Locate a whole work item from fragments in its title, notes or related files.

The compact browser index omits the bodies. Search the local SQLite snapshot and
send back just keys and a short explanation, never a second copy of every file.
"""
import json
import re
from typing import Dict


def lookup(conn, query: str, scope: str) -> Dict:
    terms = list(dict.fromkeys(query.lower().split()))
    if scope not in ("tasks", "shelf") or len(query) > 256 or len(terms) > 12:
        raise ValueError("请在 256 字内输入最多 12 个检索词。")
    if not terms:
        return {}
    # Terms are literal. In particular, %, _ and brackets in filenames have
    # no special meaning here. No dependency on optional FTS tokenizers.
    patterns = ["%" + re.sub(r"([!%_])", r"!\1", t) + "%" for t in terms]
    masks, matches = {}, {}
    # 两位数字常是文号或文件版本，不能让资料日期里的 2026 匹配每一次“02”。
    date_query = any(re.match(r"^\d{4}(?:-|$)", term) for term in terms)
    id_terms = {t for t in terms if re.fullmatch(r"#\d{1,15}", t)}

    def collect(key, source, rank, file_id=None):
        if not source:
            return
        lower = source.lower()
        positions = [lower.find(t) if t not in id_terms or rank == -2 else -1 for t in terms]
        mask = sum(1 << i for i, pos in enumerate(positions) if pos != -1)
        if not mask:
            return
        masks[key] = masks.get(key, 0) | mask
        if rank == 0 and mask == (1 << len(terms)) - 1:
            rank = -1
        if key in matches:
            old = matches[key]
            if file_id and not old["file_id"] and old["rank"] != -1:
                old["file_id"] = file_id
                old["excerpt"] = source[:100]
            if old["rank"] <= rank:
                return
        start = max(0, min(pos for pos in positions if pos >= 0) - 22)
        excerpt = ("…" if start else "") + " ".join(source[start:start + 100].split())
        matches[key] = dict(rank=rank, excerpt=excerpt, file_id=file_id)

    # Only constants are used as identifiers. Each matching row is processed
    # independently, so separate terms may be found in different attachments.
    def scan(table, condition, cols, text):
        any_term = " OR ".join(f"({text}) LIKE ? ESCAPE '!'" for _ in terms)
        return conn.execute(f"SELECT {cols} FROM {table} WHERE ({condition}) AND ({any_term})", patterns)

    def fields(*names):
        return "||' '||".join(f"coalesce({name},'')" for name in names)

    def note_text(raw):
        try:
            entries = json.loads(raw or "[]")
            return " ".join(str(e.get("text", "") if isinstance(e, dict) else e) for e in entries)
        except (TypeError, ValueError):
            return ""

    if scope == "tasks":
        sources = [("t", "tasks", ["short_title", "doc_number", "issuing_org"], ["deadline", "received_date"],
                    ["summary", "raw_notice_text", "checklist_json", "progress_json"])]
        condition = "task_id IS NOT NULL"
    else:
        sources = [("a", "archives", ["tags_json"], ["archive_date"], ["notes_md"]),
                   ("r", "important_records", ["tags_json"], ["archive_date", "created_at"], ["content_md"])]
        condition = "archive_id IS NOT NULL OR record_id IS NOT NULL"
    for prefix, table, meta, dates, body in sources:
        columns = ["title", "category", *meta, *(dates if date_query else []), *body]
        for row in scan(table, "1", "id," + ",".join(columns), fields(*columns)):
            key = prefix + str(row[0])
            collect(key, row[1], 0)
            collect(key, re.sub(r"^\d+_", "", row[2] or ""), 2)
            for name, value in zip(columns[2:], row[3:]):
                if name.endswith("_json"):
                    value = note_text(value)
                collect(key, value, 4 if name in body else 2)
        for term in id_terms:
            if conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (int(term[1:]),)).fetchone():
                collect(prefix + term[1:], term, -2)

    doc_fields = fields("filename", "sub_folder", "tags_json", "extracted_text")
    for ident, tid, aid, rid, name, folder, tags, content in scan(
            "documents", condition, "id,task_id,archive_id,record_id,filename,sub_folder,tags_json,extracted_text", doc_fields):
        key = "t" + str(tid) if scope == "tasks" else ("a" + str(aid) if aid else "r" + str(rid))
        collect(key, name, 1, ident)
        collect(key, " ".join((folder or "", note_text(tags))), 3, ident)
        collect(key, content, 5, ident)
    return {k: v for k, v in matches.items() if masks[k] == (1 << len(terms)) - 1}
