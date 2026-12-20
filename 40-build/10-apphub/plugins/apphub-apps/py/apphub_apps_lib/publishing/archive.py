"""独立打包 / 归档校验 / 安装文件清单对比工具。

这一层只做纯文件与 zip 操作，不依赖应用包（bundle_io）或任何用例服务，
发布快照（P5）与部署卸载（P6）共用同一套「什么是程序文件、什么是用户数据」
的判据，避免两处各写一套导致卸载与发布排除项不一致。
对外由 `adapters/outbound/package_io.py` 按原 API 转出（保持依赖方向门禁通过）。

约定：
- 归档内路径一律使用 POSIX 风格相对路径（`/` 分隔），不允许绝对路径、`..`、
  盘符或符号链接；
- 打包采用固定时间戳（1980-01-01），同样的文件内容产出同样的 zip 摘要，
  因而发布快照天然按内容寻址、不可变、可幂等复用；
- 用户数据 = 安装清单之外新增的文件，以及清单内但内容已被改动的文件。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import uuid
import zipfile
from pathlib import Path
from typing import Any, Iterable

CHUNK_SIZE = 64 * 1024

# 打包发布时整目录跳过的名字（目录级别）。
EXCLUDED_DIRS = frozenset(
    {"logs", "node_modules", ".git", "__pycache__", ".venv", "venv"}
)
# 打包发布时按文件名/后缀跳过的密钥与日志文件。
EXCLUDED_FILE_SUFFIXES = (".log", ".pem", ".key", ".p12", ".pfx", ".jks")
EXCLUDED_FILENAMES = frozenset(
    {"credentials.json", "id_rsa", "id_ed25519", ".npmrc", ".pypirc"}
)

# zip 解压防护默认上限：上传接口传入的包先整体读入内存，再按这些上限校验。
DEFAULT_MAX_UNCOMPRESSED = 2 * 1024 * 1024 * 1024
DEFAULT_MAX_MEMBERS = 100_000

_ZIP_FIXED_TIME = (1980, 1, 1, 0, 0, 0)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def normalize_rel_path(value: str) -> str:
    """把外部/清单里的相对路径规整成 POSIX 相对路径；越界或绝对路径直接拒绝。"""
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        raise ValueError("路径为空")
    if text.startswith("/") or (len(text) >= 2 and text[1] == ":"):
        raise ValueError(f"不允许绝对路径：{value}")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"路径不允许越界：{value}")
        if ":" in part or "\x00" in part:
            raise ValueError(f"路径包含非法字符：{value}")
        parts.append(part)
    if not parts:
        raise ValueError(f"路径非法：{value}")
    return "/".join(parts)


def _is_excluded_filename(name: str) -> bool:
    lowered = name.lower()
    if lowered == ".env" or lowered.startswith(".env."):
        return True
    if lowered.endswith(EXCLUDED_FILE_SUFFIXES):
        return True
    return lowered in EXCLUDED_FILENAMES


def _try_normalize_rel(value: str) -> str | None:
    try:
        return normalize_rel_path(value)
    except ValueError:
        return None


def parse_install_manifest(raw: Any) -> dict[str, str] | None:
    """解析 `installs.manifest_json` 为 `{相对路径: 校验标记}`。

    不同实现可能把清单写成几种形状，这里兼容常见写法：
    - `{"files": {"a/b": "<sha>"}}`
    - `{"files": [{"path"|"rel"|"name": ..., "sha256"|"sha"|"digest"|"hash": ...}]}`
    - 顶层就是 `{"a/b": "<sha>"}` 或裸列表。

    校验标记：有摘要时是 sha256 字符串；若清单只记了 `size`（没有摘要），退化为
    `"size:<n>"`，卸载/发布时用它做保守比较；两者都没有记为空串（不可验证，
    卸载时按用户数据保留）。

    返回 None 表示「清单缺失/不可解析/没有条目」：调用方此时不能自动认定程序文件，
    卸载会保守地把目录内全部文件当作用户数据保留。
    """
    data: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None

    def marker_of(value: Any) -> str:
        if isinstance(value, str):
            text = value.strip()
        elif isinstance(value, dict):
            text = ""
            for key in ("sha256", "sha", "digest", "hash", "checksum", "content_sha256"):
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    text = candidate.strip()
                    break
            if not text:
                size = value.get("size")
                if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                    return f"size:{size}"
        else:
            text = ""
        if text.lower().startswith("sha256:"):
            text = text[7:]
        return text

    def from_mapping(mapping: dict) -> dict[str, str] | None:
        result: dict[str, str] = {}
        for key, value in mapping.items():
            if not isinstance(key, str):
                continue
            rel = _try_normalize_rel(key)
            if rel is None:
                continue
            result[rel] = marker_of(value)
        return result or None

    entries: Any = None
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        container = None
        for key in ("files", "entries", "items", "manifest"):
            if key in data and isinstance(data.get(key), (list, dict)):
                container = data[key]
                break
        if isinstance(container, dict):
            return from_mapping(container)
        if isinstance(container, list):
            entries = container
        elif all(isinstance(value, (str, dict)) for value in data.values()) and data:
            return from_mapping(data)
    if isinstance(entries, list):
        result = {}
        for item in entries:
            if not isinstance(item, dict):
                continue
            rel_raw = (
                item.get("path")
                or item.get("rel")
                or item.get("relpath")
                or item.get("rel_path")
                or item.get("relative_path")
                or item.get("relative")
                or item.get("name")
                or item.get("file")
                or ""
            )
            rel = _try_normalize_rel(str(rel_raw))
            if rel is None:
                continue
            result[rel] = marker_of(item)
        return result or None
    return None


def _iter_all_files(root: Path) -> list[str]:
    """列出目录下全部常规文件/符号链接文件的相对路径（不跟随符号链接目录）。"""
    base = Path(root)
    if not base.is_dir():
        return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            full = current / name
            if full.is_symlink():
                # 符号链接目录不进入；符号链接本身当作未识别文件由调用方保留
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            full = current / name
            try:
                rel = full.relative_to(base).as_posix()
            except ValueError:
                continue
            found.append(rel)
    return sorted(found)


def plan_publish_files(
    root: Path, manifest: dict[str, str] | None = None
) -> tuple[list[str], list[dict[str, str]]]:
    """计算发布快照应包含的文件与排除项。

    `manifest` 为安装时保存的原始文件清单；给了清单就只收「清单内且未改动」的文件：
    安装后新增（用户数据）或被改动的文件、密钥/日志、运行缓存目录统统排除。
    返回 `(included_relpaths, excluded_entries)`，其中 excluded 每项形如
    `{"path": "...", "reason": "excluded_dir|secret_or_log|user_data|..."}`。
    """
    base = Path(root)
    included: list[str] = []
    excluded: list[dict[str, str]] = []
    if not base.is_dir():
        return included, excluded

    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            full = current / name
            rel = full.relative_to(base).as_posix()
            if full.is_symlink():
                excluded.append({"path": rel, "reason": "symlink"})
                continue
            if name in EXCLUDED_DIRS:
                excluded.append({"path": rel, "reason": "excluded_dir"})
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            full = current / name
            rel = full.relative_to(base).as_posix()
            if full.is_symlink():
                excluded.append({"path": rel, "reason": "symlink"})
                continue
            if _is_excluded_filename(name):
                excluded.append({"path": rel, "reason": "secret_or_log"})
                continue
            if manifest is not None:
                if rel not in manifest:
                    excluded.append({"path": rel, "reason": "user_data"})
                    continue
                expected = manifest.get(rel) or ""
                if expected:
                    if expected.startswith("size:"):
                        try:
                            expected_size = int(expected[5:])
                        except ValueError:
                            expected_size = -1
                        if expected_size >= 0 and full.stat().st_size != expected_size:
                            excluded.append({"path": rel, "reason": "user_data_modified"})
                            continue
                    elif sha256_file(full) != expected:
                        excluded.append({"path": rel, "reason": "user_data_modified"})
                        continue
            included.append(rel)
    return sorted(included), excluded


def build_archive(
    source_dir: Path, rel_paths: Iterable[str], dest_dir: Path
) -> dict[str, Any]:
    """把 `source_dir` 下的若干文件打成内容寻址 zip。

    返回 `{digest, path, size_bytes, files}`；目标文件 `<dest_dir>/<digest>.zip`
    已存在时直接复用（不可变快照）。打包先写同目录临时文件再原子改名，中途失败
    不会留下半截 zip。
    """
    base = Path(source_dir)
    target_dir = Path(dest_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    rels = sorted({normalize_rel_path(item) for item in rel_paths})
    tmp = target_dir / f".tmp-{uuid.uuid4().hex}.zip"
    file_hashes: dict[str, str] = {}
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for rel in rels:
                source = base / rel
                info = zipfile.ZipInfo(rel, date_time=_ZIP_FIXED_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                if os.name == "nt":
                    info.create_system = 0
                    info.external_attr = 0o644 << 16
                else:
                    # Linux 安装目录里的可执行文件/start.sh 发布后再解压仍需执行位；
                    # 沿用安全解压口径：保留读/执行位，去掉组和其他写位。
                    raw_mode = source.stat().st_mode & 0o777
                    safe_mode = ((raw_mode & 0o755) | 0o600) if raw_mode else 0o644
                    info.create_system = 3
                    info.external_attr = safe_mode << 16
                hasher = hashlib.sha256()
                with source.open("rb") as src, archive.open(info, "w") as dst:
                    while True:
                        chunk = src.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        dst.write(chunk)
                file_hashes[rel] = hasher.hexdigest()
        digest = sha256_file(tmp)
        target = target_dir / f"{digest}.zip"
        if target.exists():
            tmp.unlink(missing_ok=True)
        else:
            os.replace(tmp, target)
        return {
            "digest": digest,
            "path": target,
            "size_bytes": target.stat().st_size,
            "files": file_hashes,
        }
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def inspect_zip_bytes(
    data: bytes,
    *,
    max_uncompressed: int = DEFAULT_MAX_UNCOMPRESSED,
    max_members: int = DEFAULT_MAX_MEMBERS,
) -> dict[str, Any]:
    """校验上传的 zip 字节并返回文件摘要表；不合法抛 ValueError（带中文原因）。"""
    if not data:
        raise ValueError("zip 内容为空")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("不是合法的 zip 文件") from exc

    files: dict[str, str] = {}
    total_uncompressed = 0
    member_count = 0
    try:
        with archive:
            for info in archive.infolist():
                name = info.filename
                # 目录条目也做路径校验，防止 `../` 目录名夹带
                normalized = normalize_rel_path(name.rstrip("/") or name)
                if info.flag_bits & 0x1:
                    raise ValueError(f"压缩包条目已加密，不支持：{name}")
                file_mode = (info.external_attr >> 16) & 0o170000
                if file_mode == 0o120000:
                    raise ValueError(f"压缩包内不允许符号链接：{name}")
                member_count += 1
                if member_count > max_members:
                    raise ValueError("压缩包内条目数量过多")
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > max_uncompressed:
                    raise ValueError("压缩包解压后体积过大")
                if info.is_dir():
                    continue
                if normalized in files:
                    raise ValueError(f"压缩包内有重复文件：{normalized}")
                hasher = hashlib.sha256()
                with archive.open(info) as src:
                    while True:
                        chunk = src.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        hasher.update(chunk)
                files[normalized] = hasher.hexdigest()
    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
        raise ValueError(f"压缩包损坏：{exc}") from exc

    if not files:
        raise ValueError("压缩包里没有文件")
    return {"files": files, "count": len(files), "uncompressed_bytes": total_uncompressed}


def diff_install_files(root: Path, manifest: dict[str, str] | None) -> dict[str, list[str]]:
    """对比安装目录与安装清单，分出程序文件、用户数据与已缺失文件。"""
    base = Path(root)
    all_files = _iter_all_files(base)
    if manifest is None:
        return {
            "program": [],
            "kept": all_files,
            "missing": [],
            "all": all_files,
        }
    program: list[str] = []
    kept: list[str] = []
    missing: list[str] = []
    for rel in sorted(set(all_files) | set(manifest)):
        if rel not in all_files:
            missing.append(rel)
            continue
        if rel not in manifest:
            kept.append(rel)
            continue
        expected = manifest.get(rel) or ""
        full = base / rel
        if full.is_symlink():
            kept.append(rel)
            continue
        if not expected:
            # 没有摘要也没有大小：无法证明「未修改」，保守当作用户数据保留
            kept.append(rel)
            continue
        if expected.startswith("size:"):
            try:
                expected_size = int(expected[5:])
                actual_size = full.stat().st_size
            except (ValueError, OSError):
                kept.append(rel)
                continue
            if actual_size == expected_size:
                program.append(rel)
            else:
                kept.append(rel)
            continue
        if sha256_file(full) != expected:
            kept.append(rel)
            continue
        program.append(rel)
    return {"program": program, "kept": kept, "missing": missing, "all": all_files}


def prune_empty_dirs(root: Path, *, remove_root: bool = False) -> int:
    """自底向上删掉空目录；默认保留安装根目录本身。"""
    base = Path(root)
    if not base.is_dir():
        return 0
    removed = 0
    for dirpath, _dirnames, _filenames in os.walk(base, topdown=False, followlinks=False):
        current = Path(dirpath)
        if current == base and not remove_root:
            continue
        try:
            if not any(current.iterdir()):
                current.rmdir()
                removed += 1
        except OSError:
            continue
    return removed
