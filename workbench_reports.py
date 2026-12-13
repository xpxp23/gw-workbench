"""Time-bounded, traceable reporting and explicit delivery records (Python 3.8+)."""
import calendar
import hashlib
import json
import re
from datetime import date, timedelta


def iso(value):
    return date.fromisoformat(str(value)).isoformat()


def clock(value, deadline):
    value = str(value or "").strip()
    if value and (not deadline or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value)):
        raise ValueError("请同时填写有效的截止日期和时刻（时:分）。")
    return value


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def followup(row):
    return json.loads(row.get("followup_json") or '{"units":[],"receipts":[]}')


def revise_followup(conn, task, body, stamp):
    """Accept one scoped change, never overwrite the complete tracking sheet from a client."""
    data = followup(task)
    if body.get("tracking_revision") != signature(data):
        raise ValueError("催报记录已更新，请刷新后核对。")
    edit = body["tracking"]
    if not isinstance(edit, dict):
        raise ValueError("请检查催报记录。")
    kind = edit.get("action")
    if kind == "units":
        names = list(dict.fromkeys(n.strip() for n in str(edit.get("names", "")).splitlines() if n.strip()))
        if not names:
            raise ValueError("请每行填写一个单位。")
        existing = {u["name"] for u in data["units"]}
        data["units"].extend({"name": n, "received": "", "contact": ""} for n in names if n not in existing)
    elif kind in ("contact", "received", "remove"):
        unit = next((u for u in data["units"] if u["name"] == edit.get("name")), None)
        if not unit:
            raise ValueError("单位已变化，请刷新。")
        if kind == "remove":
            data["units"].remove(unit)
        else:
            unit[kind] = "" if kind == "received" and unit[kind] else stamp
    elif kind == "receipt":
        note = str(edit.get("note") or "").strip()
        doc = conn.execute("SELECT id,filename,content_hash FROM documents WHERE task_id=? AND id=? "
                           "AND doc_role='draft'", (task["id"], int(edit.get("doc") or 0))).fetchone()
        if not doc or not doc["content_hash"] or not note:
            raise ValueError("请选择本事项的定稿并填写回执号或签收依据。")
        day = iso(edit.get("date"))
        if day > stamp[:10]:
            raise ValueError("报送日期不能在未来。")
        data["receipts"].insert(0, dict(doc, date=day, note=note, recorded=stamp))
    elif kind == "void":
        idx = int(edit.get("index", -1))
        if not 0 <= idx < len(data["receipts"]):
            raise ValueError("回执已变化，请刷新。")
        data["receipts"][idx]["voided"] = stamp
    else:
        raise ValueError("未知的催报操作。")
    return json.dumps(data, ensure_ascii=False)


def period(body):
    start, end = body.get("start_date"), body.get("end_date")
    if not (start or end):
        label = str(body.get("period_label") or "").strip()
        if not label or label == "全库":
            return "", "", "全库"
        m = re.fullmatch(r"(\d{4})年(\d{1,2})月(?:阶段性)?", label)
        if not m:
            raise ValueError("请指定起止日期，或使用明确的年月。")
        year, month = map(int, m.groups())
        start = date(year, month, 1)
        end = date(year, month, calendar.monthrange(year, month)[1])
    first, last = iso(start), iso(end)
    if first > last:
        raise ValueError("开始日期不能晚于结束日期。")
    return first, last, first + " 至 " + last


def snapshot(conn, body):
    first, last, label = period(body)
    low, high = first or "0001-01-01", last or "9999-12-31"
    cat = str(body.get("category") or "").strip()
    groups = {key: [] for key in ("收文", "办结", "有进展", "跨期仍在办", "报送回执", "资料存档")}
    unknown = 0
    # An immutable read transaction. No folder scan, attachment bodies, or writer lock.
    conn.execute("BEGIN")
    query = """SELECT id,title,COALESCE(NULLIF(received_date,''),substr(created_at,1,10)) received,
               completed_at,status,progress_json,followup_json FROM tasks
               WHERE (?='' OR category=?)
               ORDER BY id DESC"""
    for row in conn.execute(query, (cat, cat)):
        task = dict(row)
        base = {"id": task["id"], "title": task["title"]}
        received = task["received"]
        if low <= received <= high:
            groups["收文"].append(dict(base, date=received))
        if task["status"] == "archived" and low <= (task["completed_at"] or "")[:10] <= high:
            groups["办结"].append(dict(base, date=task["completed_at"][:10]))
        if received and received < low and task["status"] != "archived":
            groups["跨期仍在办"].append(dict(base, date=received))
        entries = []
        for p in json.loads(task["progress_json"] or "[]"):
            stamp = str(p.get("time", "")) if isinstance(p, dict) else ""
            if not re.match(r"^\d{4}-\d{2}-\d{2}", stamp):
                unknown += 1
                if first:
                    continue
            elif not low <= stamp[:10] <= high:
                continue
            entries.append((stamp, str(p.get("text", "")) if isinstance(p, dict) else str(p)))
        if entries:
            groups["有进展"].append(dict(base, date=entries[0][0] or "时间待核",
                                          note=" / ".join(stamp + " " + text for stamp,text in entries), count=len(entries)))
        for r in followup(task)["receipts"]:
            if not r.get("voided") and low <= r["date"] <= high:
                groups["报送回执"].append(dict(base, date=r["date"], note=r["filename"]+" · "+r["note"]))
    for row in conn.execute("SELECT id,title,archive_date AS date FROM archives WHERE is_quick=0 AND archive_date BETWEEN ? AND ? "
                            "AND (?='' OR category=?) ORDER BY archive_date DESC,id DESC", (low, high, cat, cat)):
        groups["资料存档"].append(dict(row))
    return {"label": label, "groups": groups, "undated": unknown, "revision": signature([label, groups, unknown])}


def markdown(report):
    lines = ["# " + report["label"] + "工作汇总", "",
             "收文、办结、进展分别按事项计，报送只计有效回执。跨期仍在办按当前状态列示。"]
    if report["undated"]:
        lines.append("库内有 %d 条进展未注明完整日期，按日期统计时不计入。" % report["undated"])
    for key, rows in report["groups"].items():
        lines.extend(["", "## %s（%d）" % (key, len(rows))])
        for item in rows:
            source = "存档" if key == "资料存档" else "事项"
            lines.append("- %s #%d · %s · %s%s" % (source, item["id"], item["date"],
                         item["title"], " · " + item["note"] if item.get("note") else ""))
    return "\n".join(lines)


def next_periods(rule, compute, today):
    result = []
    d = today
    for i in range(3):
        key, due, base = compute(rule["freq_type"], rule["freq_value"], d)
        target = date.fromisoformat(base)
        if rule["freq_type"] == "custom_days":
            days = rule["freq_value"]
            offset = (d - date(2026, 1, 1)).days % days
            d += timedelta(days=days-offset)
        elif rule["freq_type"] == "weekly":
            d += timedelta(days=7)
        else:
            d = target.replace(day=28) + timedelta(days=4)
        start = target - timedelta(days=7) if rule["freq_type"] == "quarterly" else target
        result.append({"period": key, "trigger": start.isoformat(), "due": i == 0 and due,
                       "deadline": (target+timedelta(days=rule["deadline_offset_days"])).isoformat()})
    return result
