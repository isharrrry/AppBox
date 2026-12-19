"""聚焦窗口与打开链接：成功返回 True，失败一律 False，绝不把异常抛给 HTTP 层。"""

import os
import subprocess
import sys

import pytest

from apphub_services_lib.outbound.platform.linux import UnixPlatform
from apphub_services_lib.outbound.platform.windows import WindowsPlatform

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="只在 Windows 上演窗口 API")


def test_unix_focus_window_honestly_returns_false():
    assert UnixPlatform().focus_window(1234) is False


def test_unix_open_url_returns_false_when_xdg_open_missing(monkeypatch):
    def _missing(*_args, **_kwargs):
        raise FileNotFoundError("xdg-open 不存在")

    monkeypatch.setattr(subprocess, "Popen", _missing)

    assert UnixPlatform().open_url("http://127.0.0.1:5100/") is False


def test_unix_open_url_hands_the_url_to_xdg_open(monkeypatch):
    seen: dict[str, object] = {}

    def _spawn(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(subprocess, "Popen", _spawn)

    assert UnixPlatform().open_url("http://127.0.0.1:5100/") is True
    assert seen["argv"] == ["xdg-open", "http://127.0.0.1:5100/"]
    assert seen["kwargs"]["stderr"] == subprocess.DEVNULL


@windows_only
def test_windows_focus_window_without_a_window_returns_false():
    assert WindowsPlatform().focus_window(0) is False

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        assert WindowsPlatform().focus_window(sleeper.pid) is False
    finally:
        sleeper.kill()
        sleeper.wait(timeout=10)


@windows_only
def test_windows_focus_window_swallows_errors(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise OSError("EnumWindows 不可用")

    monkeypatch.setattr("apphub_services_lib.outbound.platform.windows._first_window", _boom)

    assert WindowsPlatform().focus_window(1) is False


@windows_only
def test_windows_open_url_swallows_errors(monkeypatch):
    def _boom(_url):
        raise OSError("没有关联的处理程序")

    monkeypatch.setattr(os, "startfile", _boom, raising=False)

    assert WindowsPlatform().open_url("http://127.0.0.1:5100/") is False
