"""桌面窗口模式：用 Edge/Chrome 的 `--app` 打开控制台。

默认模式仍是普通浏览器网页（服务自己跑，用户用浏览器访问 URL）；
只有显式 `--mode window`（或 `--desktop`）时才启动一个无地址栏的应用窗口。
参考简单应用启动器做法：
- 优先找已安装的 Edge/Chrome/Chromium；
- 使用独立 user-data-dir，保证 `--window-size` 生效且不和日常浏览器抢配置；
- 先等端口监听成功再打开窗口，避免浏览器先到报错页；
- 找不到桌面浏览器时降级到系统默认浏览器，不阻塞服务启动。
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

logger = logging.getLogger("apphub.desktop")

_WINDOWS_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
_MAC_CANDIDATES = (
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
_PATH_NAMES = ("msedge", "chrome", "chromium", "google-chrome", "microsoft-edge")


def find_app_browser() -> str | None:
    """找可用于 `--app` 的 Chromium 内核浏览器；找不到返回 None。"""
    explicit = os.environ.get("APPHUB_BROWSER", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    candidates = list(_WINDOWS_CANDIDATES if os.name == "nt" else _MAC_CANDIDATES)
    for raw in candidates:
        path = Path(raw)
        if path.is_file():
            return str(path)
    for name in _PATH_NAMES:
        exe = shutil.which(name)
        if exe:
            return exe
    return None


def local_console_url(bind_host: str, bind_port: int) -> str:
    """桌面窗口访问地址：监听 0.0.0.0/:: 时改走本机回环，避免 Windows 上打不开 0.0.0.0。"""
    host = (bind_host or "").strip()
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{bind_port}/"


def build_window_args(url: str, profile_dir: Path, *, window_size: str = "1280,800") -> list[str]:
    return [
        f"--app={url}",
        f"--window-size={window_size}",
        f"--user-data-dir={Path(profile_dir)}",
        "--no-first-run",
    ]


def wait_port(host: str, port: int, *, timeout: float = 20.0, interval: float = 0.2) -> bool:
    """等待控制台端口开始监听；只做 TCP 探测，不依赖鉴权接口。"""
    deadline = time.monotonic() + max(0.1, float(timeout))
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, int(port)), timeout=0.5):
                return True
        except OSError:
            time.sleep(interval)
    return False


def open_window(url: str, home: Path, *, profile_dir: Path | None = None) -> dict:
    """启动桌面窗口；返回结果字典方便测试/排障。"""
    exe = find_app_browser()
    if not exe:
        try:
            webbrowser.open(url)
            return {"opened": False, "fallback": "webbrowser", "url": url, "reason": "未找到 Edge/Chrome"}
        except Exception as exc:  # noqa: BLE001 - 打不开浏览器不能拖垮服务
            return {"opened": False, "fallback": "none", "url": url, "reason": str(exc)}
    profile = Path(profile_dir) if profile_dir else Path(home) / ".tmp" / "browser-profile"
    profile.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.Popen(  # noqa: S603 - 参数由本模块构造，URL 来自本机监听配置
            [exe, *build_window_args(url, profile)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=(os.name != "nt"),
        )
        return {"opened": True, "browser": exe, "url": url, "profile": str(profile)}
    except OSError as exc:
        logger.warning("桌面窗口启动失败，降级系统默认浏览器：%s", exc)
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
        return {"opened": False, "fallback": "webbrowser", "url": url, "reason": str(exc)}


def schedule_window_launch(
    url: str,
    home: Path,
    *,
    wait_host: str | None = None,
    wait_port_num: int | None = None,
    timeout: float = 20.0,
) -> threading.Thread:
    """后台等待服务就绪后再开窗，避免阻塞 uvicorn 启动。"""
    if wait_host is None:
        parsed_host = urllib.parse.urlparse(url).hostname or "127.0.0.1"
        # 监听地址是通配地址时，窗口通过回环访问；探测也走回环。
        wait_host = "127.0.0.1" if parsed_host in ("0.0.0.0", "::") else parsed_host
    port = wait_port_num
    if port is None:
        try:
            port = int(url.rsplit(":", 1)[1].strip("/"))
        except (IndexError, ValueError):
            port = None

    def _run() -> None:
        if port is not None and not wait_port(wait_host, port, timeout=timeout):
            logger.warning("等待端口 %s 超时，未打开桌面窗口：%s", port, url)
            return
        result = open_window(url, home)
        if result.get("opened"):
            logger.info("桌面窗口已启动：%s（%s）", result.get("browser"), result.get("url"))
        else:
            logger.warning("桌面窗口未使用 Edge/Chrome 打开，已降级：%s", result.get("reason") or result)

    thread = threading.Thread(target=_run, name="apphub-desktop-launch", daemon=True)
    thread.start()
    return thread
