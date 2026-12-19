"""从可执行文件里取图标。

条目的 `icon` 没设置时，用「它到底跑的是什么」来出一张图标：`dotnet run` 给 .NET 的、
`python -m ...` 给 Python 的。比所有条目共用一张默认图标好认，也比让用户逐个找 ico 省事。

只做 Windows：图标是平台的显示资源，Unix 上各发行版各有一套主题与查找规则，这里不猜。
拿不到不是错误——调用方按「没有图标」处理，界面回落内置图标。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import shlex
import shutil
import struct
import sys
import threading
import zlib
from pathlib import Path

_WINDOWS = sys.platform == "win32"

# SHGetFileInfo 的标志位：要图标、要大图标（小图标是 16×16，24px 显示会糊）。
_SHGFI_ICON = 0x000000100
_SHGFI_LARGEICON = 0x000000000
_DIB_RGB_COLORS = 0
_BI_RGB = 0


def resolve_program(cmd: str, cwd: str | Path | None = None) -> str | None:
    """命令里的第一个可执行文件：绝对路径优先，否则在 PATH 里找。

    `dotnet run --project ...` 取到 `dotnet.exe`，`python manage.py ...` 取到 `python.exe`。

    `cwd` 是**条目自己的工作目录**（清单里的 `modes.<key>.cwd`）。裸程序名
    （`DemoApp.exe`）只存在于那个目录里：不先用它拼一遍，只写程序名的条目
    在控制台进程的 CWD 和 PATH 里都找不到，图标永远是默认那张。

    取不到（自定义脚本、只有相对路径）就返回 None，由调用方回落。
    """
    try:
        parts = shlex.split(cmd, posix=False)
    except ValueError:
        return None
    for token in parts:
        candidate = token.strip().strip('"').strip("'")
        if not candidate or candidate.startswith("-"):
            continue
        if cwd:
            try:
                local = Path(str(cwd)) / candidate
            except (OSError, ValueError):
                local = None
            if local is not None and local.is_file():
                return str(local)
        path = Path(candidate)
        if path.is_file():
            return str(path)
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _png(width: int, height: int, rgba: bytes) -> bytes:
    """把 RGBA 像素编码成 PNG（8 位真彩 + alpha）。

    只为了把 HICON 交给浏览器显示，不值得为它引一个图像库——PNG 的最小可用集合
    就是 IHDR / IDAT / IEND 三个块。
    """
    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # 过滤类型 0（None）：图标是平涂为主，用压缩率换实现简单
        raw += rgba[y * stride : (y + 1) * stride]

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


class _SHFILEINFOW(ctypes.Structure):
    _fields_ = [
        ("hIcon", wt.HICON),
        ("iIcon", ctypes.c_int),
        ("dwAttributes", wt.DWORD),
        ("szDisplayName", wt.WCHAR * 260),
        ("szTypeName", wt.WCHAR * 80),
    ]


class _ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wt.BOOL),
        ("xHotspot", wt.DWORD),
        ("yHotspot", wt.DWORD),
        ("hbmMask", wt.HBITMAP),
        ("hbmColor", wt.HBITMAP),
    ]


class _BITMAP(ctypes.Structure):
    _fields_ = [
        ("bmType", ctypes.c_long),
        ("bmWidth", ctypes.c_long),
        ("bmHeight", ctypes.c_long),
        ("bmWidthBytes", ctypes.c_long),
        ("bmPlanes", wt.WORD),
        ("bmBitsPixel", wt.WORD),
        ("bmBits", ctypes.c_void_p),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


def _icon_to_png(path: str) -> bytes | None:
    if not _WINDOWS:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    user32.GetDC.restype = wt.HDC
    user32.GetDC.argtypes = [wt.HWND]
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user32.DestroyIcon.argtypes = [wt.HICON]
    user32.GetIconInfo.argtypes = [wt.HICON, ctypes.POINTER(_ICONINFO)]
    user32.GetIconInfo.restype = wt.BOOL
    # 句柄一律按 void* 传：按 int 传会在 64 位上溢出（句柄高位是地址）。
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteObject.restype = wt.BOOL
    gdi32.GetObjectW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW.restype = ctypes.c_int
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [
        wt.HDC, ctypes.c_void_p, wt.UINT, wt.UINT, ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFOHEADER), wt.UINT,
    ]
    shell32.SHGetFileInfoW.restype = ctypes.c_void_p

    info = _SHFILEINFOW()
    shell32.SHGetFileInfoW(
        ctypes.c_wchar_p(path), 0, ctypes.byref(info), ctypes.sizeof(info),
        _SHGFI_ICON | _SHGFI_LARGEICON,
    )
    if not info.hIcon:
        return None

    # 系统给的图标句柄由我们负责销毁，成功失败都要还。
    icon_info = _ICONINFO()
    try:
        if not user32.GetIconInfo(info.hIcon, ctypes.byref(icon_info)):
            return None
        bitmap_holder = icon_info.hbmColor
        bitmap = _BITMAP()
        if not bitmap_holder or not gdi32.GetObjectW(
            bitmap_holder, ctypes.sizeof(bitmap), ctypes.byref(bitmap)
        ):
            return None
        width, height = int(bitmap.bmWidth), int(bitmap.bmHeight)
        if width <= 0 or height <= 0 or width > 512 or height > 512:
            return None

        header = _BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(header)
        header.biWidth = width
        # 负数 = top-down：省掉一次「把上下颠倒」的转换，出错面更小。
        header.biHeight = -height
        header.biPlanes = 1
        header.biBitCount = 32
        header.biCompression = _BI_RGB
        buffer = ctypes.create_string_buffer(width * height * 4)
        hdc = user32.GetDC(None)
        try:
            lines = gdi32.GetDIBits(
                hdc, bitmap_holder, 0, height, buffer, ctypes.byref(header), _DIB_RGB_COLORS
            )
        finally:
            if hdc:
                user32.ReleaseDC(None, hdc)
        if not lines:
            return None

        raw = buffer.raw
        rgba = bytearray(len(raw))
        for i in range(0, len(raw), 4):
            b, g, r, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
            rgba[i] = r
            rgba[i + 1] = g
            rgba[i + 2] = b
            rgba[i + 3] = a
        return _png(width, height, bytes(rgba))
    finally:
        if icon_info.hbmColor:
            gdi32.DeleteObject(icon_info.hbmColor)
        if icon_info.hbmMask:
            gdi32.DeleteObject(icon_info.hbmMask)
        user32.DestroyIcon(info.hIcon)


# 程序路径 → PNG 字节。只存成功结果（见 `icon_for_cmd` 的说明）。
_ICON_CACHE: dict[str, bytes] = {}
# Windows Shell 冷启动并发取不同程序的图标时可能返回空句柄。只串行化缓存未命中的提取。
_ICON_EXTRACT_LOCK = threading.Lock()

# 自定义图标只认这几种扩展名与上限：放开了就等于开一个「按路径读任意文件」的口子。
_IMAGE_TYPES = {
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
MAX_ICON_BYTES = 2 * 1024 * 1024


def image_file_bytes(path: str) -> tuple[bytes, str] | None:
    """按本机路径读一张图片的 `(字节, MIME)`；读不到或不合规返回 None。

    条目的 `icon` 允许写成本机绝对路径（`C:\\icons\\a.png`），浏览器打不开这种地址，
    只能由后端读成字节再交给 `<img>`。三道闸：
    - 扩展名必须在上表里（否则这里就成了通用文件读取器）；
    - 必须是常规文件（不是目录、不是设备）；
    - 不超过 `MAX_ICON_BYTES`（每次请求都要过一遍网络）。
    """
    try:
        target = Path(str(path or "").strip())
        if not target.is_file():
            return None
        media_type = _IMAGE_TYPES.get(target.suffix.lower())
        if media_type is None:
            return None
        if target.stat().st_size > MAX_ICON_BYTES:
            return None
        return target.read_bytes(), media_type
    except OSError:
        return None


def icon_for_cmd(cmd: str, cwd: str | Path | None = None) -> bytes | None:
    """命令 → PNG 图标。

    `cwd` 透传给 `resolve_program`：只写了程序名的条目靠它才解析得到。

    按程序路径缓存**成功结果**；解析失败不缓存——路径/环境问题不该被永久记住，
    下一次请求还有机会拿到（否则一次意外会让某个条目永远显示默认图标）。
    """
    program = resolve_program(cmd, cwd)
    if program is None:
        return None
    cached = _ICON_CACHE.get(program)
    if cached is not None:
        return cached
    with _ICON_EXTRACT_LOCK:
        cached = _ICON_CACHE.get(program)
        if cached is not None:
            return cached
        data = _icon_to_png(program)
        if data is not None:
            _ICON_CACHE[program] = data
        return data


__all__ = ["MAX_ICON_BYTES", "icon_for_cmd", "image_file_bytes", "resolve_program"]
