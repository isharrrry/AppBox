"""安全插件包安装器：zip 防穿越/防炸弹、暂存目录原子落位、规范化内容摘要。"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from apphub.application.pluginhost.manifest import load_manifest_file
from apphub.application.pluginhost.model import PluginManifest
from apphub.application.shared.errors import (
    CODE_PLUGIN_MANIFEST,
    CODE_PLUGIN_PACKAGE,
    AppError,
)

MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_ENTRIES = 20000
MAX_RATIO = 200.0

_SYSTEM_JUNK = {".ds_store", "thumbs.db"}


def _replace_dir_with_retry(source: Path, target: Path, *, attempts: int = 8) -> None:
    """Windows 上目录改名偶发 `WinError 5/32`（索引器/杀软短暂占用）；短退避重试几次。"""
    last_error: OSError | None = None
    for index in range(attempts):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            last_error = exc
            if index + 1 < attempts:
                time.sleep(0.08 * (index + 1))
    assert last_error is not None
    raise last_error


def _is_junk(rel: Path) -> bool:
    parts = rel.parts
    if any(part == "__pycache__" for part in parts):
        return True
    if rel.suffix in (".pyc", ".pyo"):
        return True
    return rel.name.lower() in _SYSTEM_JUNK


def package_digest(package_dir: Path) -> str:
    """规范化内容 SHA-256：按相对路径排序，哈希路径 + 文件字节；排除缓存垃圾。"""
    root = Path(package_dir)
    hasher = hashlib.sha256()
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if _is_junk(rel):
            continue
        files.append(rel)
    for rel in sorted(files, key=lambda item: item.as_posix()):
        hasher.update(rel.as_posix().encode("utf-8"))
        hasher.update(b"\0")
        hasher.update((root / rel).read_bytes())
        hasher.update(b"\n")
    return hasher.hexdigest()


@dataclass
class InstalledPackage:
    dir_name: str
    plugin_id: str
    version: str
    path: Path
    digest: str
    manifest: PluginManifest

    def to_dict(self) -> dict:
        return {
            "dir_name": self.dir_name,
            "id": self.plugin_id,
            "version": self.version,
            "path": str(self.path),
            "digest": self.digest,
            "manifest": self.manifest.to_public_dict(),
        }


def _validate_zip_member(info: zipfile.ZipInfo) -> None:
    name = info.filename.replace("\\", "/")
    stripped = name.rstrip("/")
    parts = stripped.split("/")
    if not stripped or name.startswith("/") or any(part in ("..", "") for part in parts) or ":" in parts[0]:
        raise AppError(CODE_PLUGIN_PACKAGE, f"ZIP 含越界条目：{info.filename}")
    mode = (info.external_attr >> 16) & 0xFFFF
    if stat.S_ISLNK(mode):
        raise AppError(CODE_PLUGIN_PACKAGE, f"ZIP 含符号链接条目：{info.filename}")


def _extract_zip_safely(zip_path: Path, target_dir: Path) -> int:
    zip_path = Path(zip_path)
    size = zip_path.stat().st_size
    if size > MAX_ARCHIVE_BYTES:
        raise AppError(CODE_PLUGIN_PACKAGE, f"插件包过大（{size} 字节，上限 {MAX_ARCHIVE_BYTES}）")
    target_dir.mkdir(parents=True, exist_ok=True)
    total_uncompressed = 0
    count = 0
    with zipfile.ZipFile(zip_path) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES:
            raise AppError(CODE_PLUGIN_PACKAGE, f"插件包条目过多（{len(infos)} > {MAX_ENTRIES}）")
        for info in infos:
            _validate_zip_member(info)
            if info.is_dir():
                continue
            count += 1
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_EXTRACTED_BYTES:
                raise AppError(CODE_PLUGIN_PACKAGE, "插件包解压后体积超限（疑似压缩炸弹）")
            if (
                info.compress_size
                and info.file_size / max(1, info.compress_size) > MAX_RATIO
                and info.file_size > 10 * 1024 * 1024
            ):
                raise AppError(CODE_PLUGIN_PACKAGE, f"插件包压缩比异常：{info.filename}")
            dest = (target_dir / info.filename).resolve()
            try:
                dest.relative_to(target_dir.resolve())
            except ValueError as exc:
                raise AppError(CODE_PLUGIN_PACKAGE, f"ZIP 条目越出目标目录：{info.filename}") from exc
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, dest.open("wb") as sink:
                shutil.copyfileobj(source, sink, length=1 << 20)
    return count


def _locate_package_root(extracted: Path) -> Path:
    """单顶层目录且内含 manifest.json 时把它当包根（支持 `<id>@<ver>/...` 布局）。"""
    entries = [item for item in extracted.iterdir() if item.name not in ("__MACOSX",)]
    dirs = [item for item in entries if item.is_dir()]
    files = [item for item in entries if item.is_file()]
    if len(dirs) == 1 and not files:
        candidate = dirs[0]
        if (candidate / "manifest.json").is_file():
            return candidate
    return extracted


class PackageInstaller:
    def __init__(self, plugins_dir: Path, *, trash_dir: Path | None = None) -> None:
        self.plugins_dir = Path(plugins_dir)
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.trash_dir = Path(trash_dir) if trash_dir else self.plugins_dir.parent / ".trash"

    # ---------------------------------------------------------- 安装
    def _install_root(self, source_root: Path, *, dir_name: str | None = None) -> InstalledPackage:
        # dir_name=None 表示「来源目录名不要求是 <id>@<version>」：本地目录安装可以来自任意
        # 名称的目录，平铺 ZIP 的暂存目录名更是 .staging-xxx。此时必须显式传空串跳过父目录名
        # 核对（load_manifest_file 默认会用父目录名当 dir_name），落位后再用规范 target_name 核对。
        manifest = load_manifest_file(
            source_root / "manifest.json",
            dir_name=dir_name or "",
            check_entry_files=True,
        )
        target_name = f"{manifest.id}@{manifest.version}"
        target = self.plugins_dir / target_name
        digest = package_digest(source_root)
        if target.exists():
            existing_digest = package_digest(target)
            if existing_digest == digest:
                existing_manifest = load_manifest_file(target / "manifest.json", dir_name=target_name)
                return InstalledPackage(target_name, manifest.id, manifest.version, target, digest, existing_manifest)
            raise AppError(
                CODE_PLUGIN_PACKAGE,
                f"插件目录已存在且内容不同：{target_name}（升级请换版本号或先卸载旧版）",
                field="dir_name",
            )
        staging = self.plugins_dir / f".staging-{uuid.uuid4().hex[:12]}"
        try:
            shutil.copytree(
                source_root,
                staging,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
            )
            _replace_dir_with_retry(staging, target)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        installed_manifest = load_manifest_file(target / "manifest.json", dir_name=target_name)
        return InstalledPackage(target_name, manifest.id, manifest.version, target, digest, installed_manifest)

    def install_from_dir(self, source_dir: Path) -> InstalledPackage:
        source = Path(source_dir).resolve()
        if not (source / "manifest.json").is_file():
            raise AppError(CODE_PLUGIN_MANIFEST, f"目录内没有 manifest.json：{source}", field="manifest.json")
        return self._install_root(source)

    def install_from_zip(self, zip_path: Path) -> InstalledPackage:
        staging = self.plugins_dir / f".staging-{uuid.uuid4().hex[:12]}"
        try:
            _extract_zip_safely(Path(zip_path), staging)
            root = _locate_package_root(staging)
            if not (root / "manifest.json").is_file():
                raise AppError(CODE_PLUGIN_MANIFEST, "ZIP 内找不到 manifest.json（插件包根必须含清单）", field="manifest.json")
            dir_name = root.name if root != staging and "@" in root.name else None
            return self._install_root(root, dir_name=dir_name)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    # ---------------------------------------------------------- 查询/卸载
    def list_installed(self) -> list[dict]:
        items: list[dict] = []
        if not self.plugins_dir.is_dir():
            return items
        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            try:
                manifest = load_manifest_file(entry / "manifest.json", dir_name=entry.name)
            except AppError as exc:
                items.append({"dir_name": entry.name, "error": {"code": exc.code, "message": exc.message}})
                continue
            items.append(
                {
                    "dir_name": entry.name,
                    "id": manifest.id,
                    "version": manifest.version,
                    "path": str(entry),
                    "digest": package_digest(entry),
                    "manifest": manifest.to_public_dict(),
                }
            )
        return items

    def digest_of(self, dir_name: str) -> str:
        return package_digest(self.plugins_dir / dir_name)

    def move_to_trash(self, dir_name: str) -> Path:
        source = self.plugins_dir / dir_name
        if not source.exists():
            raise AppError(CODE_PLUGIN_MANIFEST, f"插件目录不存在：{dir_name}", field="dir_name")
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        target = self.trash_dir / f"{dir_name}-{int(time.time())}"
        suffix = 1
        while target.exists():
            target = self.trash_dir / f"{dir_name}-{int(time.time())}-{suffix}"
            suffix += 1
        shutil.move(str(source), str(target))
        return target

    def cleanup_staging(self) -> list[str]:
        removed: list[str] = []
        if not self.plugins_dir.is_dir():
            return removed
        for entry in self.plugins_dir.glob(".staging-*"):
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
                removed.append(entry.name)
        return removed


__all__ = [
    "PackageInstaller",
    "InstalledPackage",
    "package_digest",
    "MAX_ARCHIVE_BYTES",
    "MAX_EXTRACTED_BYTES",
]
