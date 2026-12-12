"""无损文本编辑和乐观并发控制。预览提取结果不得送入此模块作原文。"""

import codecs
import hashlib
import os
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


TEXT_EXTENSIONS = frozenset((
    ".md", ".markdown", ".txt", ".csv", ".json", ".log", ".yaml", ".yml", ".ini",
))
MAX_BYTES = 5 * 1024 * 1024
TOO_LARGE = "文本超过 5 MiB，不能在线编辑或排版，请下载原件。"
CONFLICT = "原件已变更或移走，未覆盖。请下载原件核对，或将当前稿另存为副本。"


class EditError(Exception):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def _scope(workspace, doc_id):
    return os.fsencode(workspace) + b"\0" + str(doc_id).encode("ascii") + b"\0"


def revision(raw, workspace, doc_id):
    # 不能用索引的文件大小、时间戳或局部指纹替代整份原件（含 BOM）的校验。
    digest = hashlib.sha256(_scope(workspace, doc_id))
    digest.update(raw)
    return digest.hexdigest()


def _check_size(size):
    if size > MAX_BYTES:
        raise EditError(TOO_LARGE, 413)


def _validate_text(content):
    if not isinstance(content, str):
        raise EditError("缺少有效的文本正文。", 400)
    _check_size(len(content))
    if "\0" in content:
        raise EditError("文件包含空字符，不能作为纯文本编辑，请下载原件。")


def _bytes(path):
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or path.suffix.lower() not in TEXT_EXTENSIONS:
            raise EditError("只支持普通文本文件，请下载原件。")
        _check_size(st.st_size)
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        _check_size(len(data))
        if len(data) != st.st_size:
            raise EditError(CONFLICT, 409)
        return data
    except FileNotFoundError:
        raise EditError(CONFLICT, 409) from None
    except OSError:
        raise EditError("无法完整读取原件，请检查磁盘和访问权限。", 409) from None


@dataclass(frozen=True)
class Source:
    raw: bytes
    content: str
    encoding: str
    bom: bytes
    eol: str

    def metadata(self, workspace, doc_id):
        return {
            "revision": revision(self.raw, workspace, doc_id),
            "encoding": self.encoding.upper() + (" BOM" if self.bom else ""),
            "eol": {"\n": "LF", "\r": "CR", "\r\n": "CRLF", "": "混合"}[self.eol],
        }

    def edited(self, content):
        _validate_text(content)
        # HTML textarea 将所有行尾规范化为 LF；在写入前还原原件的行尾。
        text = content.replace("\r\n", "\n").replace("\r", "\n").replace("\n", self.eol)
        try:
            raw = self.bom + text.encode(self.encoding)
        except UnicodeError:
            raise EditError("当前编码无法无损表示正文，请另存为 UTF-8 副本。") from None
        _check_size(len(raw))
        result = _decode(raw)
        if result.content != text:
            raise EditError("保存后编码识别有歧义，请另存为 UTF-8 副本。")
        return result


def _decode(raw):
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise EditError("暂不支持 UTF-32，请下载原件。")
    for bom, encoding in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                          (codecs.BOM_UTF16_BE, "utf-16-be"), (b"", "utf-8"), (b"", "gb18030")):
        if not raw.startswith(bom):
            continue
        try:
            text = raw[len(bom):].decode(encoding)
            if bom + text.encode(encoding) == raw:
                break
        except UnicodeError:
            pass
        if bom:
            raise EditError("原件的字节与编码标记不符，请下载原件。")
    else:
        raise EditError("无法无损识别文字编码，请下载原件。")
    _validate_text(text)
    crlf = text.count("\r\n")
    endings = [eol for eol, n in (("\r\n", crlf), ("\n", text.count("\n") - crlf),
                                   ("\r", text.count("\r") - crlf)) if n]
    eol = "" if len(endings) > 1 else (endings[0] if endings else "\n")
    return Source(raw, text, encoding, bom, eol)


def read(path, *, for_export=False):
    src = _decode(_bytes(path))
    if not for_export and not src.eol:
        raise EditError("原件混用了多种换行符，仅供预览，请下载原件。")
    return src


def new_source(content):
    _validate_text(content)
    try:
        raw = content.encode("utf-8")
    except UnicodeError:
        raise EditError("正文含有无法编码的字符。") from None
    _check_size(len(raw))
    src = _decode(raw)
    if src.content != content:
        raise EditError("正文首字符与编码标记冲突，请先移除。")
    if not src.eol:
        raise EditError("请先统一正文的换行符。")
    return src


@contextmanager
def _staged(path, data):
    # 临时文件必须和目标同一文件系统；写入/刷新失败时原件仍在。
    fd, name = tempfile.mkstemp(prefix=".gw-text-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        yield name
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def publish_new(tmp, path):
    """仅发布完整新稿；在选名之后被外部抢先创建时绝不覆写。"""
    try:
        if os.name == "nt":
            os.rename(tmp, path)  # Windows: 已存在时失败
        else:
            os.link(tmp, path)
    except FileExistsError:
        raise EditError("同名文件刚被创建，未覆盖，请重试。", 409) from None
    except OSError:
        raise EditError("创建文件失败，请检查磁盘、权限和文件系统支持。", 500) from None


def create(path, data):
    try:
        with _staged(path, data) as tmp:
            publish_new(tmp, path)
    except OSError:
        raise EditError("写入失败，请检查磁盘和权限。", 500) from None


def replace(path, content, expected, workspace, doc_id, history):
    """调用方持有工作台写锁。保存最近三个原版，替换前再次检查外部修改。"""
    if not expected or not isinstance(expected, str):
        raise EditError("未取得可写的完整原文版本，请重新打开原件或另存副本。", 428)
    old = _bytes(path)
    if revision(old, workspace, doc_id) != expected:
        raise EditError(CONFLICT, 409)
    src = _decode(old)
    if not src.eol:
        raise EditError("原件混用了多种换行符，不能直接编辑。")
    new = src.edited(content)
    if new.raw == old:
        return src
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if not (mode & 0o222) or not os.access(path, os.W_OK):
            raise EditError("原件为只读，请另存副本。", 403)
        folder = history / hashlib.sha256(_scope(workspace, doc_id)).hexdigest()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = folder / (expected + ".bak")
        with _staged(path, new.raw) as tmp:
            os.chmod(tmp, mode & 0o777)
            with _staged(backup, old) as previous:
                os.replace(previous, backup)
            if _bytes(path) != old:
                raise EditError(CONFLICT, 409)
            os.replace(tmp, path)
    except OSError:
        raise EditError("原件或回退副本写入失败，未替换原件。请检查磁盘、权限及文件占用。", 500) from None
    try:
        older = sorted((p for p in folder.glob("*.bak") if p != backup),
                       key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for expired in older[2:]:
            expired.unlink()
    except OSError:
        pass  # 已成功提交，清理失败不应误报保存失败。
    return new
