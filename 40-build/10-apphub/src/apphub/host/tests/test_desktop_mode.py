"""桌面窗口模式：参数默认值、地址推导、Edge/Chrome 启动与降级。"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from apphub.cli import build_parser
from apphub.host import desktop
from apphub.host.main import parse_args


def test_cli_serve_defaults_to_browser_and_accepts_window_aliases():
    parser = build_parser()
    default = parser.parse_args(["serve"])
    assert default.mode == "browser"
    assert default.desktop is False
    assert parser.parse_args(["serve", "--mode", "window"]).mode == "window"
    assert parser.parse_args(["serve", "--desktop"]).desktop is True
    # 全局参数放在 subcommand 前面也不能被 serve 默认值覆盖
    assert parser.parse_args(["--mode", "window", "serve"]).mode == "window"
    assert parser.parse_args(["--desktop", "serve"]).desktop is True
    # 也支持不带子命令的最短写法
    assert parser.parse_args(["--mode", "window"]).mode == "window"
    assert parser.parse_args(["--desktop"]).desktop is True


def test_host_main_defaults_to_browser_and_accepts_desktop():
    assert parse_args([]).mode == "browser"
    assert parse_args(["--mode", "window"]).mode == "window"
    assert parse_args(["--desktop"]).desktop is True


def test_local_console_url_maps_wildcard_bind_to_loopback():
    assert desktop.local_console_url("0.0.0.0", 5100) == "http://127.0.0.1:5100/"
    assert desktop.local_console_url("::", 5100) == "http://127.0.0.1:5100/"
    assert desktop.local_console_url("127.0.0.1", 5200) == "http://127.0.0.1:5200/"


def test_build_window_args_uses_app_mode_and_isolated_profile(tmp_path):
    args = desktop.build_window_args("http://127.0.0.1:5100/", tmp_path / "profile")
    assert "--app=http://127.0.0.1:5100/" in args
    assert "--window-size=1280,800" in args
    assert any(item.startswith("--user-data-dir=") for item in args)
    assert "--no-first-run" in args


def test_find_app_browser_prefers_explicit_path(tmp_path, monkeypatch):
    fake = tmp_path / "msedge.exe"
    fake.write_text("", encoding="utf-8")
    monkeypatch.setenv("APPHUB_BROWSER", str(fake))
    assert desktop.find_app_browser() == str(fake)


def test_open_window_starts_app_mode_without_blocking(tmp_path, monkeypatch):
    calls = []

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(desktop, "find_app_browser", lambda: r"C:\Edge\msedge.exe")
    monkeypatch.setattr(desktop.subprocess, "Popen", fake_popen)
    result = desktop.open_window("http://127.0.0.1:5100/", tmp_path)
    assert result["opened"] is True
    assert calls and calls[0][0][0] == r"C:\Edge\msedge.exe"
    assert "--app=http://127.0.0.1:5100/" in calls[0][0]
    assert (tmp_path / ".tmp" / "browser-profile").is_dir()


def test_open_window_falls_back_to_default_browser(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(desktop, "find_app_browser", lambda: None)
    monkeypatch.setattr(desktop.webbrowser, "open", lambda url: opened.append(url) or True)
    result = desktop.open_window("http://127.0.0.1:5100/", tmp_path)
    assert result["opened"] is False
    assert result["fallback"] == "webbrowser"
    assert opened == ["http://127.0.0.1:5100/"]


def test_schedule_window_launch_waits_for_port_then_opens(tmp_path, monkeypatch):
    events = []
    done = threading.Event()

    monkeypatch.setattr(desktop, "wait_port", lambda host, port, timeout=20.0: True)

    def fake_open(url, home):
        events.append(("open", url, home))
        done.set()
        return {"opened": True, "url": url}

    monkeypatch.setattr(desktop, "open_window", fake_open)
    thread = desktop.schedule_window_launch("http://127.0.0.1:5100/", tmp_path, wait_port_num=5100)
    assert done.wait(2.0)
    thread.join(2.0)
    assert events == [("open", "http://127.0.0.1:5100/", tmp_path)]
