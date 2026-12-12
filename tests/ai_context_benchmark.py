"""本地候选准备性能复测；不调用任何模型，只连接临时回环服务。

python tests/ai_context_benchmark.py --source /path/to/checkout --output result.json
"""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from statistics import median
import sys
import tempfile
import threading
import time
from urllib.request import build_opener, ProxyHandler, Request


class LockProbe:
    """只记录应用原全局锁的持有区间；不添加人工阻塞。"""
    def __init__(self, original):
        self.original = original
        self.starts = []
        self.ms = []

    def __enter__(self):
        self.original.acquire()
        self.starts.append(time.perf_counter())
        return self

    def __exit__(self, *exc):
        self.ms.append((time.perf_counter() - self.starts.pop()) * 1000)
        self.original.release()


def seed(app, count=1000):
    ws = app.get_workspace_root()
    cat = app.DEFAULT_TASK_CATEGORY
    stamp = "2026-01-01 09:00:00"
    with app.db_conn() as c:
        for i in range(1, count+1):
            folder = f"{cat}/事项{i}"
            (ws / folder).mkdir(exist_ok=True)
            c.execute(
                "INSERT INTO tasks(id,title,raw_notice_text,category,folder_rel_path,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (i, f"关于例行检查反馈的通知第{i}期", "收到通知，及时反馈。" * 45, cat, folder, stamp, stamp))
            for j in range(4):
                name = f"附件{i}-{j}.txt"
                text = f"样本{i}-{j}，" + "合成例行检查文本，不含业务数据，归类整理本周会议材料。" * 25
                c.execute(
                    "INSERT INTO documents(task_id,filename,rel_path,doc_role,category,is_starred,"
                    "file_type,file_size,extracted_text,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (i, name, folder + "/" + name, "incoming" if j == 0 else "draft",
                     cat, int(j == 2), "txt", len(text.encode()), text, stamp, stamp))
        if app._has_fts(c):
            rows = c.execute("SELECT id,filename,category,tags_json,extracted_text FROM documents")
            c.executemany(app._FTS_INSERT, (app._fts_values(r) for r in rows))
        c.commit()


def measure(app, origin, path, query):
    payload = json.dumps({"query": query}).encode()
    opener = build_opener(ProxyHandler({}))
    lock = app.DB_LOCK
    samples = []
    for _ in range(6):
        req = Request(origin + path, data=payload,
                      headers={"Content-Type": "application/json", "Accept-Encoding": "gzip"})
        lock.ms.clear()
        start = time.perf_counter()
        with opener.open(req, timeout=20) as resp:
            raw = resp.read()
            elapsed = (time.perf_counter() - start) * 1000
            data = json.loads(gzip.decompress(raw) if resp.headers.get("Content-Encoding") == "gzip" else raw)
        assert data["engine"] == "local-test"
        samples.append((elapsed, sum(lock.ms)))
    root_literal = json.dumps(str(app.BASE_DIR), ensure_ascii=False)[1:-1]
    normalized = json.dumps(data, ensure_ascii=False, sort_keys=True).replace(root_literal, "<root>")
    return {"http_ms": round(median(r[0] for r in samples[1:]), 2),
            "db_lock_ms": round(median(r[1] for r in samples[1:]), 2),
            "task_count": len(data["tasks"]), "doc_count": len(data["documents"]),
            "response_sha256": hashlib.sha256(normalized.encode()).hexdigest()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for source in list(args.source.glob("*.py")) + [args.source / "VERSION"]:
            shutil.copyfile(source, work / source.name)
        sys.path.insert(0, str(work))
        import server as app
        assert app.BASE_DIR == work.resolve()
        app.get_lan_ip = lambda: "127.0.0.1"
        app.synthesize_ai_search_answer = lambda *args, **kwargs: {"engine": "local-test", "answer": ""}
        app.init_db()
        seed(app)
        app.DB_LOCK = LockProbe(app.DB_LOCK)
        with app.ThreadingHTTPServer(("127.0.0.1", 0), app.WorkbenchHTTPRequestHandler) as server:
            origin = f"http://127.0.0.1:{server.server_port}"
            threading.Thread(target=server.serve_forever, daemon=True).start()
            results = {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version}
            try:
                for label, path, text in [("common", "/api/ai/search", "例行检查"),
                                          ("miss", "/api/ai/search", "无匹配字串"),
                                          ("context", "/api/agent/context-search", "例行检查")]:
                    results[label] = measure(app, origin, path, text)
                    print(label, results[label], flush=True)
            finally:
                server.shutdown()
            if args.output:
                args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
