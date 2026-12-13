"""Isolated HTTP timings for the summary and task progress interaction.
Reuses the disposable server fixture from tests/ux_browser_smoke.py. Needs the
Playwright Python package for that import but launches no browser. No real data.
"""
import gzip
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from ux_browser_smoke import sandbox


def seed(server):
    # Same shape as tests/workbench_browser_check.py, with physical folders/files.
    cat = server.DEFAULT_TASK_CATEGORY
    ws = server.get_workspace_root()
    stamp = "2026-12-01 09:00:00"
    with server.db_conn() as db:
        index = []
        for i in range(1, 1001):
            folder = f"{cat}/待办{i}"
            (ws / folder).mkdir(exist_ok=True)
            db.execute(
                "INSERT INTO tasks(id,title,raw_notice_text,summary,category,folder_rel_path,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (i, f"关于例行检查反馈的通知第{i}期", "内容为测试样例；归档和回复，会议工作记录。" * 20,
                 "本周接收，按时办理。", cat, folder, stamp, stamp))
            for j in range(4):
                name = f"测试附件{i}-{j}.txt"
                rel = folder + "/" + name
                body = f"编号{i}-{j}，" + "材料汇总。测试例行检查通知，完成本周工作，归类形成文件。" * 25
                (ws / rel).write_text(body, encoding="utf-8")
                doc = db.execute(
                    "INSERT INTO documents(task_id,filename,rel_path,category,doc_role,file_type,file_size,"
                    "extracted_text,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (i, name, rel, cat, "incoming" if j == 0 else "draft", "txt", len(body.encode()),
                     body, stamp, stamp))
                index.append((doc.lastrowid, *(server._cjk_segment_for_fts(s) for s in (name, cat, "[]", body))))
        if server._has_fts(db):
            db.executemany(server._FTS_INSERT, [(row[0], *row) for row in index])
        db.commit()


def measure(server, origin):
    assert not server.load_config().get("ai_api_base")

    def timed(method, path, data=None):
        opener = build_opener(ProxyHandler({}))
        request = Request(origin + path, method=method, headers={
            "Content-Type": "application/json", "Accept-Encoding": "gzip"
        }, data=json.dumps(data).encode() if data else None)
        start = time.perf_counter()
        with opener.open(request, timeout=60) as response:
            wire = response.read()
            ms = round((time.perf_counter() - start) * 1000, 2)
            raw = gzip.decompress(wire) if response.headers.get("Content-Encoding") == "gzip" else wire
            assert json.loads(raw).get("ok", True)
        return ms, len(raw)

    def summary():
        return timed("POST", "/api/ai/summary", {"period_label":"2026年12月"})[0]

    def save():
        return timed("PUT", "/api/tasks/1", {"append_progress":"这是一条模拟进展"})[0]

    def print_samples(name, samples):
        print(name, samples, "median (ms)", median(samples), flush=True)

    summary()
    print_samples("summary", [summary() for _ in range(5)])
    print_samples("save", [save() for _ in range(5)])
    # Observe the first call to snapshot, without inserting a delay or acquiring any lock.
    seen = threading.Event()
    original = server.reports.snapshot

    def watch(*args, **kwargs):
        seen.set()
        return original(*args, **kwargs)

    server.reports.snapshot = watch
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            parallel = []
            for _ in range(3):
                seen.clear()
                future = executor.submit(summary)
                if not seen.wait(10):
                    future.result()
                    print("Summary no longer invokes snapshot. Update the observation point.")
                    break
                parallel.append(save())
                future.result()
            if parallel:
                print_samples("save during summary", parallel)
    finally:
        server.reports.snapshot = original


def record_sizes(server, origin):
    for n in (0, 100, 400):
        with server.db_conn() as db:
            db.executemany(
                "INSERT INTO important_records(title,folder_rel_path,content_md,created_at,updated_at)"
                " VALUES (?,?,?,'2026-12-01','2026-12-01')",
                [(f"演示记录{i}", f"记录{n}-{i}", "工作进展总结" * 500) for i in range(n)])
            db.commit()
            total = db.execute("SELECT count(*) FROM important_records").fetchone()[0]
        ms = []
        for _ in range(6):
            opener = build_opener(ProxyHandler({}))
            req = Request(origin + "/api/bootstrap?compact=1", headers={"Accept-Encoding": "gzip"})
            start = time.perf_counter()
            with opener.open(req, timeout=60) as response:
                wire = response.read()
                ms.append(round((time.perf_counter() - start) * 1000, 2))
                raw = gzip.decompress(wire) if response.headers.get("Content-Encoding") == "gzip" else wire
        print("records", total, "wire", len(wire), "raw", len(raw), "median (ms)", median(ms[1:]), flush=True)


if __name__ == "__main__":
    with sandbox() as (server, origin):
        print("Creating 1,000 synthetic tasks with 4,000 files…", flush=True)
        seed(server)
        measure(server, origin)
        print("Measuring compact bootstrap in the same test database…", flush=True)
        record_sizes(server, origin)
