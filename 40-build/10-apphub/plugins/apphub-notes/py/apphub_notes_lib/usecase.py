"""笔记：Markdown 正文 + 附件，**一个笔记一个目录**。

为什么按目录存而不是单个 JSON：删除笔记必须连带清掉它的附件。附件和正文放在
同一目录下，「删一个目录」就是完整删除——不会留下孤儿附件（那是磁盘上永远
找不到主人的垃圾，谁也不敢删）。

目录结构：

```
config/notes/
  <12 位十六进制 id>/
    note.json     元数据：标题与时间
    note.md       正文（独立的 .md，用户能直接用别的编辑器打开）
    files/        附件（粘贴进来的图片、拖进来的文件）
```

正文单独存 `.md` 而不是塞进 JSON：笔记本来就该是一份能用任何工具打开的
Markdown 文件，塞进 JSON 之后「备份/搜索/对比」都得先解析一层。
"""

import json
import mimetypes
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from apphub.plugin_sdk import CODE_BAD_REQUEST, CODE_NOT_FOUND, AppError

META_NAME = "note.json"
BODY_NAME = "note.md"
FILES_DIR = "files"

# 正文上限 2 MB：一篇笔记到不了这个量级，而它每次保存都会整体重写。
MAX_BODY_BYTES = 2 * 1024 * 1024
# 单个附件默认上限 20 MB：粘贴截图、丢个 pdf 够用，又不至于把磁盘塞满。
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TITLE_LEN = 120
# 落盘文件名的长度上限。存与读都用它，见 `_safe_filename` 的说明。
MAX_STORED_NAME = 120
# 落盘文件名的 UTF-8 字节上限（含 9 位随机前缀）。Linux 单个文件名上限 255 字节，
# 中文一字 3 字节；只按字符数截断会触发 OSError: File name too long。
# 留出余量，Windows/macOS 的文件名限制更宽松，不受影响。
MAX_STORED_NAME_BYTES = 240
# 列表摘要长度：够看清一篇笔记是讲什么的，又不会让列表接口回几百 KB。
EXCERPT_LEN = 120
# 取摘要时只读正文开头这么多字节：笔记可能有几百 KB，列表不该把它们全读进内存。
EXCERPT_READ_BYTES = 4096

# id 由本模块生成（12 位小写十六进制），所以校验可以收得很紧——
# 这一条同时就是路径穿越的防线：不符合这个形状的 id 直接当「不存在」。
# 用 `\Z` 而不是 `$`：`$` 会放过结尾的换行，那等于让 `abc\n` 也过门。
_ID_PATTERN = re.compile(r"^[0-9a-f]{12}\Z")

# 各平台文件名里的非法字符。`\x00-\x1f` 是控制字符（Windows 上会被拒或截断）。
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

# 摘要里去掉 Markdown 标记，否则列表上一堆 `##` 和 `**`。
_MD_MARKERS = re.compile(r"^[#>\-\*\+\s]+|[*_`~]|\!\[[^\]]*\]\([^)]*\)|\[([^\]]*)\]\([^)]*\)")


def _now() -> float:
    return time.time()


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节数截断，且不把多字节字符切开。"""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    # errors="ignore" 只丢掉被截断的那半个字符，保证落盘名仍是合法 UTF-8。
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _safe_filename(
    raw: str,
    *,
    fallback: str = "file",
    cap: int = MAX_STORED_NAME,
    max_bytes: int | None = MAX_STORED_NAME_BYTES,
) -> str:
    """把上传时的文件名压成一个**单层**安全文件名。

    只取 basename、去掉各平台非法字符与控制字符；中文保留（用户会贴中文名）。
    不以 `.` 开头，避免落成 `.htaccess` 这类隐藏/特殊文件。

    `cap` / `max_bytes` 是**最终落盘名**的字符数与 UTF-8 字节数上限（含调用方
    加的前缀）。读回、删除时都会再调一次本函数，两边的上限必须是同一个数——
    否则「存的时候 129 字符、读的时候被截成 120」就永远找不到那个附件了。
    """
    base = Path(str(raw or "").replace("\\", "/")).name
    base = _BAD_NAME_CHARS.sub("_", base).strip().strip(".")
    if not base:
        base = fallback
    if len(base) > cap:
        stem, dot, ext = base.rpartition(".")
        if dot and len(ext) <= 16:
            base = stem[: cap - len(ext) - 1] + dot + ext
        else:
            base = base[:cap]
    if max_bytes is not None and len(base.encode("utf-8")) > max_bytes:
        stem, dot, ext = base.rpartition(".")
        if dot and len(ext) <= 16:
            suffix = f".{ext}"
            budget = max_bytes - len(suffix.encode("utf-8"))
            base = (
                _truncate_utf8(stem, budget) + suffix
                if budget > 0
                else _truncate_utf8(base, max_bytes)
            )
        else:
            base = _truncate_utf8(base, max_bytes)
    return base


def _excerpt(text: str) -> str:
    plain = _MD_MARKERS.sub("", text).strip()
    plain = re.sub(r"\s+", " ", plain)
    return plain[:EXCERPT_LEN]


class NotesStore:
    """笔记的增删改查与附件管理。

    所有写路径都在 `self._lock` 内完成「读-改-写」；落盘一律先写临时文件再 replace，
    半截 JSON 会让整个笔记打不开，比报错难查得多。

    `max_file_bytes_provider` 可选：每次写附件前动态取一次上限，便于跟随插件设置
    （`max_file_mb`）变化；不传时退回常量 `MAX_FILE_BYTES`（20 MB）。
    """

    def __init__(
        self,
        root,
        max_file_bytes_provider: Callable[[], int] | None = None,
    ) -> None:
        self._root = Path(root)
        self._lock = threading.RLock()
        self._max_file_bytes_provider = max_file_bytes_provider

    def _max_file_bytes(self) -> int:
        """当前生效的单附件字节上限；provider 为空（或返回非正数）时退回 20 MB。"""
        provider = self._max_file_bytes_provider
        if provider is None:
            return MAX_FILE_BYTES
        limit = int(provider())
        return limit if limit > 0 else MAX_FILE_BYTES

    # ------------------------------------------------------------- 读

    def list_notes(self) -> list[dict]:
        """按更新时间倒序；目录不存在就是空列表（还没建过任何笔记）。"""
        if not self._root.is_dir():
            return []
        notes: list[dict] = []
        with self._lock:
            for entry in self._root.iterdir():
                if not entry.is_dir() or not _ID_PATTERN.match(entry.name):
                    continue
                meta = self._read_meta(entry)
                if meta is None:
                    continue
                notes.append(
                    {
                        "id": entry.name,
                        "title": meta.get("title") or "未命名笔记",
                        "created_at": float(meta.get("created_at") or 0.0),
                        "updated_at": float(meta.get("updated_at") or 0.0),
                        "excerpt": self._read_excerpt(entry),
                        "files": self._count_files(entry),
                    }
                )
        notes.sort(key=lambda item: item["updated_at"], reverse=True)
        return notes

    def get_note(self, note_id: str) -> dict:
        with self._lock:
            directory = self._note_dir(note_id)
            meta = self._read_meta(directory) or {}
            body = self._read_body(directory)
            return {
                "id": note_id,
                "title": meta.get("title") or "未命名笔记",
                "content": body,
                "created_at": float(meta.get("created_at") or 0.0),
                "updated_at": float(meta.get("updated_at") or 0.0),
                "files": self._list_files(directory),
            }

    def read_file(self, note_id: str, name: str) -> tuple[bytes, str, str]:
        """读一个附件；返回 `(内容, MIME, 落盘时用的文件名)`。

        名字不合法或文件不在就抛 6001——**不做任何路径拼接上的妥协**：
        `_files_dir / name` 只在 name 是单层文件名时才安全，这里先把 name 归一化，
        再由 `read_file` 校验它确实落在 files 目录里。
        """
        with self._lock:
            directory = self._note_dir(note_id)
            files = directory / FILES_DIR
            target = self._resolve_in(files, name)
            if target is None or not target.is_file():
                raise AppError(CODE_NOT_FOUND, "附件不存在", field="name")
            data = target.read_bytes()
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            return data, mime, target.name

    # ------------------------------------------------------------- 写

    def create_note(self, title: str = "") -> dict:
        with self._lock:
            directory = self._root / uuid.uuid4().hex[:12]
            directory.mkdir(parents=True, exist_ok=True)
            (directory / FILES_DIR).mkdir(exist_ok=True)
            now = _now()
            self._write_meta(
                directory,
                {
                    "title": self._clean_title(title) or "未命名笔记",
                    "created_at": now,
                    "updated_at": now,
                },
            )
            self._write_body(directory, "")
            return self.get_note(directory.name)

    def save_note(self, note_id: str, *, title: str | None = None, content: str | None = None) -> dict:
        with self._lock:
            directory = self._note_dir(note_id)
            meta = self._read_meta(directory) or {"created_at": _now()}
            if title is not None:
                meta["title"] = self._clean_title(title) or "未命名笔记"
            meta["updated_at"] = _now()
            if content is not None:
                self._write_body(directory, content)
            self._write_meta(directory, meta)
            return self.get_note(note_id)

    def delete_note(self, note_id: str) -> dict:
        """删笔记 = 删整个目录，附件一并清掉。

        返回删掉的文件数，让界面能说「已删除，含 3 个附件」——
        用户最怕的是「删干净了吗」。
        """
        with self._lock:
            directory = self._note_dir(note_id)
            attached = self._count_files(directory)
            failures: list[str] = []

            def _on_error(_func, path, _exc_info) -> None:
                failures.append(Path(str(path)).name)

            # `ignore_errors=True` 会静默留下孤儿附件；`False` 则直接抛
            # `PermissionError`，被全局兜底成 6999「服务内部错误」——
            # 用户完全不知道「有个文件被 Excel 占着」。
            # 收集失败项，删完再判，好给一句能行动的提示。
            shutil.rmtree(directory, onerror=_on_error)
            if failures:
                shown = "、".join(failures[:3])
                more = f" 等 {len(failures)} 个" if len(failures) > 3 else ""
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"有文件删不掉（{shown}{more}），可能正被别的程序打开着。"
                    "关掉占用它的程序后再点一次删除",
                    field="id",
                )
            return {"id": note_id, "files_removed": attached}

    def add_file(self, note_id: str, filename: str, data: bytes) -> dict:
        if not data:
            raise AppError(CODE_BAD_REQUEST, "附件是空的", field="file")
        max_file_bytes = self._max_file_bytes()
        if len(data) > max_file_bytes:
            raise AppError(
                CODE_BAD_REQUEST,
                f"附件太大（{len(data) // 1024 // 1024} MB），单个上限 {max_file_bytes // 1024 // 1024} MB",
                field="file",
            )
        with self._lock:
            directory = self._note_dir(note_id)
            files = directory / FILES_DIR
            files.mkdir(exist_ok=True)
            safe = _safe_filename(
                filename,
                cap=MAX_STORED_NAME - 9,
                max_bytes=MAX_STORED_NAME_BYTES - 9,
            )
            # 加随机前缀：同名文件贴两次不能互相覆盖，否则第一篇笔记里的图会变成第二张。
            # 前缀 8 位 + 连字符 1 位，所以净化名的字符数和字节数都要扣除这 9 位：
            # 总长超过上限的话，读回时会被再截一次、名字对不上，
            # 结果是「传得上去、读不回来、删不掉」。
            stored = f"{uuid.uuid4().hex[:8]}-{safe}"
            (files / stored).write_bytes(data)
            self._touch(directory)
            return self._file_entry(stored, len(data), note_id)

    def delete_file(self, note_id: str, name: str) -> dict:
        with self._lock:
            directory = self._note_dir(note_id)
            files = directory / FILES_DIR
            target = self._resolve_in(files, name)
            if target is None or not target.is_file():
                raise AppError(CODE_NOT_FOUND, "附件不存在", field="name")
            target.unlink()
            self._touch(directory)
            return {"id": note_id, "name": target.name, "removed": True}

    # ------------------------------------------------------------- 内部

    def _clean_title(self, title: str) -> str:
        text = str(title or "").replace("\r", " ").replace("\n", " ").strip()
        return text[:MAX_TITLE_LEN]

    def _note_dir(self, note_id: str) -> Path:
        if not _ID_PATTERN.match(str(note_id or "")):
            # 形状不对直接当「不存在」：既不泄露目录结构，也天然挡住 `../`。
            raise AppError(CODE_NOT_FOUND, "笔记不存在", field="id")
        path = self._root / note_id
        if not path.is_dir():
            raise AppError(CODE_NOT_FOUND, "笔记不存在", field="id")
        return path

    def _resolve_in(self, base: Path, name: str) -> Path | None:
        """把用户给的名字解析成 `base` 下的一个**直接子文件**；不合法返回 None。"""
        candidate = (base / _safe_filename(name)).resolve()
        try:
            candidate.relative_to(base.resolve())
        except ValueError:
            return None
        return candidate if candidate.parent == base.resolve() else None

    def _read_meta(self, directory: Path) -> dict | None:
        path = directory / META_NAME
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def _read_body(self, directory: Path) -> str:
        try:
            return (directory / BODY_NAME).read_text(encoding="utf-8")
        except OSError:
            return ""

    def _read_excerpt(self, directory: Path) -> str:
        # 只读开头几 KB：摘要最多 120 字，没必要把整篇（可能几百 KB）读进来，
        # 而 `list_notes` 会对每篇都走一次。
        try:
            with (directory / BODY_NAME).open("r", encoding="utf-8", errors="replace") as handle:
                head = handle.read(EXCERPT_READ_BYTES)
        except OSError:
            return ""
        return _excerpt(head)

    def _count_files(self, directory: Path) -> int:
        files = directory / FILES_DIR
        if not files.is_dir():
            return 0
        return sum(1 for item in files.iterdir() if item.is_file())

    def _list_files(self, directory: Path) -> list[dict]:
        files = directory / FILES_DIR
        if not files.is_dir():
            return []
        items: list[dict] = []
        for item in sorted(files.iterdir(), key=lambda p: p.name):
            if not item.is_file():
                continue
            # 只 stat 拿大小：清单里要的只是 `size` 与 `mime`（后者只看文件名），
            # 为这两个数把每个附件整个读进内存，几个 15 MB 的图就能吃掉几十 MB。
            try:
                size = item.stat().st_size
            except OSError:
                continue
            items.append(self._file_entry(item.name, size, directory.name))
        return items

    def _file_entry(self, stored: str, size: int, note_id: str) -> dict:
        # 展示名去掉随机前缀，用户看到的就是他原来的文件名。
        display = stored.split("-", 1)[1] if "-" in stored else stored
        return {
            "name": stored,
            "title": display,
            "size": size,
            "mime": mimetypes.guess_type(stored)[0] or "application/octet-stream",
            # **必须 URL 编码**：这个地址会被原样写进 Markdown 的 `![](…)`，
            # 而中文和空格在 Markdown 里是断句符——`![x](a b.png)` 会被解析成
            # 图片地址 `a` 加一段普通文字。编码后才是单个 token。
            "url": f"/api/notes/{note_id}/files/{quote(stored, safe='')}",
        }

    def _touch(self, directory: Path) -> None:
        meta = self._read_meta(directory) or {"title": "未命名笔记", "created_at": _now()}
        meta["updated_at"] = _now()
        self._write_meta(directory, meta)

    def _write_meta(self, directory: Path, meta: dict) -> None:
        path = directory / META_NAME
        staging = path.with_name(path.name + ".tmp")
        staging.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        staging.replace(path)

    def _write_body(self, directory: Path, content: str) -> None:
        encoded = str(content or "").encode("utf-8")
        if len(encoded) > MAX_BODY_BYTES:
            raise AppError(
                CODE_BAD_REQUEST,
                f"笔记正文太大（{len(encoded) // 1024} KB），上限 {MAX_BODY_BYTES // 1024 // 1024} MB",
                field="content",
            )
        path = directory / BODY_NAME
        staging = path.with_name(path.name + ".tmp")
        staging.write_bytes(encoded)
        staging.replace(path)


__all__ = ["NotesStore", "MAX_FILE_BYTES", "MAX_BODY_BYTES"]
