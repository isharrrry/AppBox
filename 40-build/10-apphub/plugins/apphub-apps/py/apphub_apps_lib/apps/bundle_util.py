"""共享打包/解压/清单/哈希/入口探测工具。

本模块被 P3（本地应用导入）、P4（传输安装）和 P5（发布快照/推送）共同使用，
接口尽量保持稳定。这里只做纯文件系统操作，不连数据库、不发网络请求。

安全约束（对应实施计划 §5.2）：
- ZIP 解压禁止路径穿越（zip slip）、绝对路径、盘符路径与符号链接；
- 限制压缩展开后的总字节数与文件数，避免压缩炸弹；
- 入口探测只认包根/目录内明确可执行的文件，不猜测任意程序。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import time
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Iterator

from apphub.plugin_sdk import load_yaml

# 默认解压上限：足够覆盖普通桌面应用，同时挡住明显的压缩炸弹。
DEFAULT_MAX_UNZIP_BYTES = 1024 * 1024 * 1024  # 1 GiB
DEFAULT_MAX_UNZIP_FILES = 20000

# 包根可识别的部署清单名；两者并存按契约视为冲突。
BUNDLE_MANIFEST_NAMES = ("apphub.yaml", "apphub.yml")

# 目录入口优先级：启动脚本优先于裸 exe（很多桌面应用目录里有多个 exe，
# start.bat / start.exe 才是那个“总启动器”）。POSIX 包若同时带 Windows 和
# Linux 启动器，先选 start.sh，避免把 start.bat 当入口。
_START_NAMES_WINDOWS = (
    "start.exe",
    "start.bat",
    "start.cmd",
    "start.ps1",
    "start.sh",
    "start.py",
    "start.lnk",
    "start.url",
)
_START_NAMES_POSIX = (
    "start.sh",
    "start.py",
    "start.exe",
    "start.bat",
    "start.cmd",
    "start.ps1",
    "start.lnk",
    "start.url",
)


def _is_posix() -> bool:
    return os.name != "nt"


def _is_executable(path: Path) -> bool:
    return os.access(path, os.X_OK)


def _start_names() -> tuple[str, ...]:
    return _START_NAMES_POSIX if _is_posix() else _START_NAMES_WINDOWS


def is_posix_runnable(path: Path) -> bool:
    """POSIX 下判断是否为可直接执行的 ELF 或带 shebang 的脚本（需有执行位）。"""
    if not _is_posix():
        return False
    try:
        if not path.is_file() or not _is_executable(path):
            return False
        with path.open("rb") as handle:
            head = handle.read(4)
    except OSError:
        return False
    return head.startswith(b"\x7fELF") or head.startswith(b"#!")


def sha256_bytes(data: bytes) -> str:
    """一段字节的 SHA-256 小写十六进制。"""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """文件内容 SHA-256（流式，避免大包整块进内存）。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_zip_name(raw_name: str) -> PurePosixPath:
    """把 ZIP 条目名规范成安全的相对 POSIX 路径；不合法直接抛 ValueError。"""
    name = str(raw_name or "").replace("\\", "/")
    if not name:
        raise ValueError("ZIP 内含空路径条目")
    # 绝对路径与盘符路径（C:/... 或 //server/...）一律拒绝。
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ValueError(f"ZIP 条目使用了绝对路径，已拒绝：{raw_name}")
    parts: list[str] = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"ZIP 条目包含越界路径（..），已拒绝：{raw_name}")
        if ":" in part:
            raise ValueError(f"ZIP 条目路径含非法字符，已拒绝：{raw_name}")
        parts.append(part)
    if not parts:
        raise ValueError(f"ZIP 条目路径为空：{raw_name}")
    return PurePosixPath(*parts)


def _is_symlink_entry(info: zipfile.ZipInfo) -> bool:
    """ZIP 里用 Unix 权限位标记的符号链接：不解压，直接拒绝。"""
    mode = (info.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def _safe_posix_file_mode(raw_mode: int) -> int | None:
    """从 ZIP 的 Unix 权限位派生安全落盘权限：保留执行/读位，去掉组和其他写位。"""
    mode = int(raw_mode or 0) & 0o777
    if not mode:
        return None
    return (mode & 0o755) | 0o600


def safe_extract_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    max_total_bytes: int = DEFAULT_MAX_UNZIP_BYTES,
    max_files: int = DEFAULT_MAX_UNZIP_FILES,
) -> dict:
    """安全解压 ZIP 到 dest_dir。

    返回 ``{"files": [相对路径...], "total_bytes": 实际解压字节数}``。
    任何不安全条目/超限都会抛 ``ValueError``（调用方转业务失败并清理暂存）。
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dest_root = dest.resolve()

    try:
        archive = zipfile.ZipFile(zip_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError(f"不是有效的 ZIP 包：{exc}") from exc

    with archive:
        infos = archive.infolist()
        if len(infos) > max_files:
            raise ValueError(f"ZIP 内文件数过多（{len(infos)} > 上限 {max_files}）")
        declared = sum(max(0, info.file_size) for info in infos if not info.is_dir())
        if declared > max_total_bytes:
            raise ValueError(
                f"ZIP 展开大小超限（{declared} 字节 > 上限 {max_total_bytes} 字节）"
            )

        extracted: list[str] = []
        written_total = 0
        for info in infos:
            if _is_symlink_entry(info):
                raise ValueError(f"ZIP 内含符号链接，已拒绝：{info.filename}")
            relative = _normalize_zip_name(info.filename)
            target = (dest_root / Path(*relative.parts)).resolve()
            # 规范化后再确认仍落在目的目录内；防止符号链接/特殊路径绕过。
            if target != dest_root and dest_root not in target.parents:
                raise ValueError(f"ZIP 条目越出解压目录，已拒绝：{info.filename}")

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            remaining = max_total_bytes - written_total
            if remaining < 0:
                raise ValueError("ZIP 展开后超过大小上限")
            with archive.open(info, "r") as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(64 * 1024)
                    if not chunk:
                        break
                    written_total += len(chunk)
                    if written_total > max_total_bytes:
                        raise ValueError(
                            f"ZIP 实际展开大小超过上限 {max_total_bytes} 字节"
                        )
                    dst.write(chunk)
            if os.name != "nt":
                # Linux 应用包里的可执行文件/脚本依赖执行位；ZIP 的 DOS 属性没有该位时保持默认。
                mode = _safe_posix_file_mode((info.external_attr >> 16) & 0xFFFF)
                if mode is not None:
                    try:
                        os.chmod(target, mode)
                    except OSError:
                        pass
            extracted.append(relative.as_posix())

    return {"files": extracted, "total_bytes": written_total}


# 兼容别名：外部调用方可能按“安全解压”语义取名。
extract_zip_safely = safe_extract_zip


def build_zip(
    source_dir: Path,
    target_zip: Path,
    *,
    include_root: bool = False,
    exclude: Callable[[str], bool] | None = None,
) -> dict:
    """把目录打包成 ZIP（供发布快照/推送复用）。

    ``exclude`` 接收相对 POSIX 路径，返回 True 表示跳过该文件/目录。
    返回 ``{"path": str, "files": [...], "size_bytes": 压缩文件大小}``。
    """
    source = Path(source_dir).resolve()
    target = Path(target_zip)
    target.parent.mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_dir():
                continue
            relative = path.relative_to(source).as_posix()
            if exclude is not None and exclude(relative):
                continue
            arcname = relative
            if include_root:
                arcname = source.name
                arcname = f"{arcname}/{relative}"
            archive.write(path, arcname)
            files.append(relative)
    return {"path": str(target), "files": files, "size_bytes": target.stat().st_size}


def build_file_manifest(root_dir: Path, *, with_hash: bool = False) -> list[dict]:
    """列出目录下所有普通文件的相对路径与大小（可选 SHA-256）。

    安装时保存该清单，卸载时用来判断哪些文件属于安装包、哪些是用户数据。
    """
    root = Path(root_dir)
    if not root.exists():
        return []
    manifest: list[dict] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        item = {"path": relative, "size": path.stat().st_size}
        if with_hash:
            item["sha256"] = sha256_file(path)
        manifest.append(item)
    return manifest


def directory_size_bytes(root_dir: Path) -> int:
    """目录内普通文件总大小；目录不存在返回 0。"""
    root = Path(root_dir)
    if not root.exists():
        return 0
    total = 0
    for path in root.rglob("*"):
        if path.is_file():
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return total


def _iter_root_files(directory: Path) -> list[Path]:
    try:
        return [path for path in directory.iterdir() if path.is_file()]
    except OSError:
        return []


def detect_entry_in_dir(directory: Path, *, preferred: str = "") -> str:
    """在目录内探测入口文件，返回相对该目录的 POSIX 路径；探测不到返回空串。

    优先级：
    1. 调用方显式给的 preferred（只要文件存在且不越界）；
    2. 根目录 start.* 启动器；
    3. 根目录唯一的 .exe；
    4. 根目录唯一的 .lnk / .url；
    5. 递归找到唯一的 .exe（排除 bin/obj/node_modules 等依赖目录）。
    """
    root = Path(directory)
    if not root.is_dir():
        return ""
    if preferred:
        normalized = str(preferred).replace("\\", "/").strip()
        if normalized and not normalized.startswith("/") and ".." not in normalized.split("/"):
            candidate = (root / Path(*normalized.split("/"))).resolve()
            try:
                if root.resolve() in candidate.parents and candidate.is_file():
                    return normalized
            except OSError:
                pass
            # 入口提示（如 <名称>.exe）也可能在包内子目录：按文件名递归找最浅的一份。
            target_name = PurePosixPath(normalized).name.lower()
            matches: list[Path] = []
            for path in root.rglob("*"):
                if not path.is_file() or path.name.lower() != target_name:
                    continue
                relative_parts = path.relative_to(root).parts
                if any(
                    part.lower() in {"node_modules", ".git", "logs", "__pycache__"}
                    for part in relative_parts[:-1]
                ):
                    continue
                matches.append(path)
            if matches:
                matches.sort(
                    key=lambda item: (
                        len(item.relative_to(root).parts),
                        item.relative_to(root).as_posix().lower(),
                    )
                )
                return matches[0].relative_to(root).as_posix()

    root_files = _iter_root_files(root)
    by_lower = {path.name.lower(): path for path in root_files}
    for name in _start_names():
        found = by_lower.get(name)
        if found is not None and found.is_file():
            return found.name

    if _is_posix():
        posix_runnable = [path for path in root_files if is_posix_runnable(path)]
        if len(posix_runnable) == 1:
            return posix_runnable[0].name

    exes = [path for path in root_files if path.suffix.lower() == ".exe"]
    if len(exes) == 1:
        return exes[0].name

    shortcuts = [
        path for path in root_files if path.suffix.lower() in (".lnk", ".url")
    ]
    if len(shortcuts) == 1:
        return shortcuts[0].name

    ignored_dirs = {"node_modules", ".git", "logs", "__pycache__"}
    recursive_exes: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() != ".exe":
            continue
        relative_parts = path.relative_to(root).parts
        if any(part.lower() in ignored_dirs for part in relative_parts[:-1]):
            continue
        recursive_exes.append(path)
    if len(recursive_exes) == 1:
        return recursive_exes[0].relative_to(root).as_posix()
    if _is_posix():
        recursive_runnable = [
            path
            for path in root.rglob("*")
            if is_posix_runnable(path)
            and not any(
                part.lower() in ignored_dirs for part in path.relative_to(root).parts[:-1]
            )
        ]
        if len(recursive_runnable) == 1:
            return recursive_runnable[0].relative_to(root).as_posix()
    return ""


def detect_zip_entry(zip_path: Path, *, preferred: str = "") -> str:
    """不真正解压，只从 ZIP 条目表里推断入口（给预览/快速判断用）。"""
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            names: list[str] = []
            exec_names: set[str] = set()
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = _normalize_zip_name(info.filename).as_posix()
                names.append(name)
                if ((info.external_attr >> 16) & 0o111) and _is_posix():
                    exec_names.add(name)
    except (OSError, ValueError, zipfile.BadZipFile):
        return ""
    if preferred and preferred in names:
        return preferred
    if preferred:
        wanted_name = PurePosixPath(str(preferred).replace("\\", "/")).name.lower()
        nested = [
            name
            for name in names
            if PurePosixPath(name).name.lower() == wanted_name
            and not any(
                part.lower() in {"node_modules", ".git", "logs", "__pycache__"}
                for part in PurePosixPath(name).parts[:-1]
            )
        ]
        if nested:
            nested.sort(key=lambda item: (item.count("/"), item.lower()))
            return nested[0]
    root_names = [name for name in names if "/" not in name]
    by_lower = {name.lower(): name for name in root_names}
    for name in _start_names():
        if name in by_lower:
            return by_lower[name]
    if _is_posix():
        root_exec = [
            name for name in root_names if name in exec_names and not PurePosixPath(name).suffix
        ]
        if len(root_exec) == 1:
            return root_exec[0]
    exes = [name for name in root_names if name.lower().endswith(".exe")]
    if len(exes) == 1:
        return exes[0]
    shortcuts = [
        name for name in root_names if name.lower().endswith((".lnk", ".url"))
    ]
    if len(shortcuts) == 1:
        return shortcuts[0]
    recursive_exes = [
        name
        for name in names
        if name.lower().endswith(".exe")
        and not any(
            part.lower() in {"node_modules", ".git", "logs", "__pycache__"}
            for part in PurePosixPath(name).parts[:-1]
        )
    ]
    if len(recursive_exes) == 1:
        return recursive_exes[0]
    if _is_posix():
        recursive_exec = [
            name
            for name in names
            if name in exec_names
            and not PurePosixPath(name).suffix
            and not any(
                part.lower() in {"node_modules", ".git", "logs", "__pycache__"}
                for part in PurePosixPath(name).parts[:-1]
            )
        ]
        if len(recursive_exec) == 1:
            return recursive_exec[0]
    return ""


def fallback_timestamp_version() -> str:
    """旧 AppBox 的默认版本格式：yy.MMdd.HHmmss。"""
    return datetime.now().strftime("%y.%m%d.%H%M%S")


def read_exe_version(path: Path) -> str:
    """读 Windows PE 文件版本号；非 Windows / 读不到回空串。

    用 ctypes 调系统 version.dll，不依赖第三方包；测试文件是空文件时会
    自然回落到调用方的 yy.MMdd.HHmmss 规则。
    """
    if os.name != "nt":
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        version_dll = ctypes.windll.version
        target = str(Path(path))
        handle = wintypes.DWORD(0)
        size = version_dll.GetFileVersionInfoSizeW(target, ctypes.byref(handle))
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(target, 0, size, buffer):
            return ""

        class VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
                ("dwFileFlagsMask", wintypes.DWORD),
                ("dwFileFlags", wintypes.DWORD),
                ("dwFileOS", wintypes.DWORD),
                ("dwFileType", wintypes.DWORD),
                ("dwFileSubtype", wintypes.DWORD),
                ("dwFileDateMS", wintypes.DWORD),
                ("dwFileDateLS", wintypes.DWORD),
            ]

        pointer = ctypes.c_void_p()
        length = wintypes.UINT(0)
        if not version_dll.VerQueryValueW(
            buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)
        ):
            return ""
        if not pointer.value or length.value < ctypes.sizeof(VS_FIXEDFILEINFO):
            return ""
        info = ctypes.cast(pointer, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
        ms = int(info.dwFileVersionMS)
        ls = int(info.dwFileVersionLS)
        parts = (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
        if not any(parts):
            return ""
        return ".".join(str(part) for part in parts)
    except Exception:  # noqa: BLE001 - 取版本失败只代表“读不到”，不是错误
        return ""


def read_bundle_manifest(directory: Path) -> dict:
    """识别包根 apphub.yaml / apphub.yml，返回 services 摘要。

    返回：``{"present": bool, "path": str, "conflict": bool, "error": str,
    "services": [{"id","label","group","default_mode","modes": [key...]}]}``。
    完整校验（可执行文件越界、mode 细节等）由 deployments 模块负责，这里
    只做轻量摘要，供“应用”页与导入结果展示“包内有哪些服务”。
    """
    root = Path(directory)
    result = {
        "present": False,
        "path": "",
        "conflict": False,
        "error": "",
        "services": [],
    }
    if not root.is_dir():
        return result
    found = [root / name for name in BUNDLE_MANIFEST_NAMES if (root / name).is_file()]
    if not found:
        return result
    if len(found) > 1:
        result["conflict"] = True
        result["path"] = str(found[0])
        result["error"] = "apphub.yaml 与 apphub.yml 同时存在，无法确定使用哪一份"
        return result

    manifest_path = found[0]
    result["path"] = str(manifest_path)
    try:
        raw = load_yaml(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - YAML/IO 错误统一进 error
        result["error"] = f"apphub 清单解析失败：{exc}"
        return result
    if not isinstance(raw, dict):
        result["error"] = "apphub 清单必须是映射"
        return result

    services_raw = raw.get("services")
    services: list[dict] = []
    if isinstance(services_raw, list):
        for item in services_raw:
            if not isinstance(item, dict):
                continue
            service_id = str(item.get("id") or "").strip()
            if not service_id:
                continue
            modes_raw = item.get("modes")
            modes = (
                [str(key) for key in modes_raw.keys()]
                if isinstance(modes_raw, dict)
                else []
            )
            services.append(
                {
                    "id": service_id,
                    "label": str(item.get("label") or service_id),
                    "group": str(item.get("group") or ""),
                    "default_mode": str(item.get("default_mode") or (modes[0] if modes else "")),
                    "modes": modes,
                }
            )
    result["present"] = True
    result["services"] = services
    return result


def sanitize_filename(name: str, *, fallback: str = "app.bin") -> str:
    """把外部传入的文件名压成单层安全文件名（不允许路径分隔符）。"""
    text = str(name or "").replace("\\", "/").split("/")[-1].strip()
    text = re.sub(r'[<>:"|?*\x00-\x1f]', "_", text)
    # Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）不能作为文件名主体；
    # 结尾的点与空格在 Windows 上也会被静默吞掉，一并去掉。
    text = text.rstrip(" .")
    stem = text.split(".", 1)[0].upper()
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if stem in reserved:
        text = "_" + text
    if text in ("", ".", ".."):
        return fallback
    return text


def remove_path_quiet(path: Path) -> bool:
    """尽力删除一个文件或目录，返回是否删除干净（不存在也算成功）。"""
    target = Path(path)
    try:
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif target.exists() or target.is_symlink():
            target.unlink()
        return True
    except OSError:
        return False


__all__ = [
    "DEFAULT_MAX_UNZIP_BYTES",
    "DEFAULT_MAX_UNZIP_FILES",
    "BUNDLE_MANIFEST_NAMES",
    "sha256_bytes",
    "sha256_file",
    "safe_extract_zip",
    "extract_zip_safely",
    "build_zip",
    "build_file_manifest",
    "directory_size_bytes",
    "detect_entry_in_dir",
    "detect_zip_entry",
    "is_posix_runnable",
    "fallback_timestamp_version",
    "read_exe_version",
    "read_bundle_manifest",
    "sanitize_filename",
    "remove_path_quiet",
]
