"""Local-only primitives shared by the optional desktop shell and staging tray."""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


def is_trusted_origin(uri, port):
    try:
        url = urllib.parse.urlsplit(str(uri or ""))
        return (
            url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost")
            and url.port == port and url.username is None and url.password is None
        )
    except (TypeError, ValueError):
        return False


def http_json(port, path, method="GET", payload=None):
    url = "http://127.0.0.1:" + str(port) + path
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if raw is not None:
        headers["Content-Type"] = "application/json"
    try:
        request = urllib.request.Request(url, data=raw, method=method, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=2.0) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            except (ValueError, OSError):
                return exc.code, {"ok": False, "error": "工作台未能完成操作"}
    except (OSError, ValueError, urllib.error.URLError):
        return 0, {"ok": False, "error": "暂未连接工作台，请重试"}


def read_session(port, token, workspace, request=http_json):
    query = urllib.parse.urlencode({"session": token, "workspace_id": workspace})
    return request(port, "/api/local/staging?" + query)


def mutate_session(port, token, workspace, operations, revision=None, request=http_json):
    """Retry the same logical operations on conflict, never replay a stale list."""
    if not token or not workspace or not operations:
        return 400, {"ok": False, "error": "当前暂存处未连接或没有可执行的操作"}
    if revision is None:
        status, snapshot = read_session(port, token, workspace, request)
        if status != 200 or not snapshot.get("ok") or snapshot.get("closed"):
            return status, snapshot
        revision = int(snapshot.get("revision") or 0)
    first_revision = revision
    clearing = all(op.get("op") == "clear" for op in operations)
    mutation_id = "native_" + uuid.uuid4().hex
    for _ in range(3):
        status, response = request(
            port, "/api/local/staging/sync", method="POST",
            payload={
                "session_token": token, "workspace_id": workspace, "expected_revision": revision,
                "mutation_id": mutation_id, "operations": operations,
            },
        )
        if status != 409 or not response.get("conflict"):
            return status, response
        cleared = response.get("clear_revision")
        if not clearing and type(cleared) is int and cleared > first_revision:
            return 409, {"ok": False, "error": "暂存处已被清空，未重新加入旧文件"}
        newer = response.get("revision")
        if not isinstance(newer, int) or newer <= revision:
            return status, response
        revision = newer
    return 409, {"ok": False, "error": "暂存处仍在更新，操作未完成，请重试"}


def local_file_paths(paths):
    valid = []
    seen = set()
    for path in paths:
        try:
            resolved = Path(path).resolve(strict=True)
            key = os.path.normcase(str(resolved))
            if key not in seen and resolved.is_file():
                seen.add(key)
                valid.append(str(resolved))
        except (TypeError, ValueError, OSError, RuntimeError):
            continue
    return valid


def uri_file_paths(uris):
    paths = []
    for raw in uris:
        try:
            uri = urllib.parse.urlsplit(raw)
            if uri.scheme.lower() != "file" or uri.netloc.lower() not in ("", "localhost") or uri.query or uri.fragment:
                continue
            paths.append(urllib.request.url2pathname(uri.path))
        except (ValueError, TypeError, UnicodeError):
            continue
    return local_file_paths(paths)


def exact_local_paths(paths):
    """Preserve order, refuse partial or collapsed native file selections."""
    if not paths or any(not isinstance(path, str) or not path for path in paths):
        return []
    valid = local_file_paths(paths)
    return valid if len(valid) == len(paths) else []


class DragGesture:
    """Pair one native left-button movement with one web drag intent."""
    def __init__(self, threshold=8):
        self.threshold = threshold
        self.serial = 0
        self.cancel()

    def cancel(self):
        self.serial += 1
        self.point = None
        self.crossed = False
        self.claimed = False
        self.payload = None
        self.event = None
        self.started_at = 0.0

    def press(self, point):
        self.cancel()
        self.point = point
        self.started_at = time.monotonic()

    def claim(self):
        if self.point is None or self.claimed or time.monotonic() - self.started_at > 2.5:
            return None
        self.claimed = True
        return self.serial

    def motion(self, point, event=None):
        if self.point is None:
            return
        if self.crossed or max(abs(point[0] - self.point[0]), abs(point[1] - self.point[1])) >= self.threshold:
            self.crossed = True
            self.event = event

    def resolved(self, serial, payload):
        if serial == self.serial and self.point is not None:
            self.payload = payload

    def take(self):
        if not (self.crossed and self.payload and self.point is not None):
            return None
        result = self.payload, self.event
        self.cancel()
        return result

