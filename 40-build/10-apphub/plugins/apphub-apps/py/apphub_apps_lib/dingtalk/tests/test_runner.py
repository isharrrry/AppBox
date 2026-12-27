"""dws 封装：隔离环境、JSON 解析与错误分类。"""

from __future__ import annotations

import subprocess
import os
from pathlib import Path

import pytest

from apphub.application.shared.errors import CODE_REPO_AUTH, AppError
from apphub_apps_lib.dingtalk import runner as runner_mod
from apphub_apps_lib.dingtalk.runner import (
    DwsCommand,
    DwsRunner,
    extract_login_url,
    kill_process_tree,
    parse_json_output,
    resolve_dws_command,
)


def _write_fake_binary(path: Path, data: bytes = b"fake") -> Path:
    """写一个假可执行文件；POSIX 必须带执行位，否则 resolver 会（正确地）拒绝它。"""
    path.write_bytes(data)
    if os.name != "nt":
        path.chmod(0o755)
    return path


def test_isolated_env_never_points_to_system_dws(tmp_path, monkeypatch):
    monkeypatch.setenv("DWS_ACCESS_TOKEN", "should-not-leak")
    monkeypatch.setenv("DWS_TOKEN", "also-should-not-leak")
    monkeypatch.setenv("DWS_CONFIG_DIR", "/system/path")
    account_dir = tmp_path / "accounts" / "a1"
    env = DwsRunner.isolated_env(account_dir)
    assert env["DWS_CONFIG_DIR"] == str(account_dir / "dws")
    assert env["DWS_KEYCHAIN_DIR"] == str(account_dir / "keychain")
    assert env["DWS_DISABLE_KEYCHAIN"] == "1"
    assert env["DWS_NO_UPDATE_CHECK"] == "1"
    assert "DWS_ACCESS_TOKEN" not in env
    assert "DWS_TOKEN" not in env
    assert (account_dir / "dws").is_dir()
    assert (account_dir / "keychain").is_dir()


def test_parse_json_output_tolerates_leading_notice_text():
    raw = "版本检查中...\n{\"ok\": true, \"data\": {\"count\": 2}}\n"
    assert parse_json_output(raw) == {"ok": True, "data": {"count": 2}}
    assert parse_json_output("no json") is None


def test_extract_login_url():
    text = (
        "请在浏览器中完成扫码授权。\n"
        "如果浏览器未自动打开，请手动访问:\n"
        "  https://login.dingtalk.com/oauth2/auth?client_id=abc&redirect_uri=http%3A%2F%2F127.0.0.1%3A1%2Fcb\n"
        "⏳ 等待授权中...\n"
    )
    url = extract_login_url(text)
    assert url.startswith("https://login.dingtalk.com/oauth2/auth?")
    assert extract_login_url("other https://example.invalid/x") == ""


def test_ansi_color_codes_do_not_pollute_url_or_json():
    """登录 URL / JSON 前后带 ANSI 颜色时也不能把转义序列带进业务值。"""
    url = extract_login_url(
        "\x1b]8;;https://example.invalid\x07click\x1b]8;;\x07 "
        "\x1b[36mhttps://login.dingtalk.com/oauth2/auth?client_id=demo\x1b[0m\n"
    )
    assert url == "https://login.dingtalk.com/oauth2/auth?client_id=demo"
    assert parse_json_output('\x1b[33m正在检查版本\x1b[0m\n{"ok": true, "data": {}}\n') == {
        "ok": True,
        "data": {},
    }


def test_posix_non_executable_dws_and_explicit_path_do_not_fall_back(tmp_path, monkeypatch):
    binary = _write_fake_binary(tmp_path / ("dws.exe" if os.name == "nt" else "dws"))
    monkeypatch.setattr(runner_mod, "get_env", lambda key, default="": str(binary) if key == "DWS_BIN" else default)

    # 显式路径无效时只能返回未找到，不能静默回退到 DWS_BIN。
    assert resolve_dws_command(str(tmp_path / "missing")) is None

    # 显式留空时才读取 DWS_BIN。
    resolved = resolve_dws_command("")
    assert resolved is not None
    assert resolved.argv_prefix[0] == str(binary.resolve())

    # POSIX 上没有执行位的 dws 不能判为可用。
    monkeypatch.setattr(runner_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(runner_mod, "_is_executable", lambda path: False)
    assert resolve_dws_command(str(binary)) is None


def test_resolve_explicit_executable_and_wrapper_vendor(tmp_path):
    binary = _write_fake_binary(tmp_path / ("dws.exe" if os.name == "nt" else "dws"))
    command = resolve_dws_command(str(binary))
    assert command is not None
    assert command.argv_prefix == (str(binary.resolve()),)

    wrapper_dir = tmp_path / "cli-connector-packages"
    (wrapper_dir / "node_modules" / "dingtalk-workspace-cli" / "vendor").mkdir(parents=True)
    vendor = _write_fake_binary(
        wrapper_dir
        / "node_modules"
        / "dingtalk-workspace-cli"
        / "vendor"
        / ("dws.exe" if os.name == "nt" else "dws")
    )
    wrapper = wrapper_dir / ("dws.cmd" if os.name == "nt" else "dws")
    wrapper.write_text("@echo off", encoding="utf-8")
    if os.name != "nt":
        wrapper.chmod(0o755)
    resolved = resolve_dws_command(str(wrapper))
    assert resolved is not None
    assert resolved.argv_prefix == (str(vendor.resolve()),)


def test_resolve_npm_js_entry_prefers_package_vendor_binary(tmp_path, monkeypatch):
    """Linux npm 全局链接解析到 bin/dws.js 时，应优先直接调用包内 vendor 二进制。"""
    package = tmp_path / "node_modules" / "dingtalk-workspace-cli"
    js = package / "bin" / "dws.js"
    js.parent.mkdir(parents=True)
    js.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    vendor_dir = package / "vendor"
    vendor_dir.mkdir(parents=True)
    vendor = vendor_dir / ("dws.exe" if os.name == "nt" else "dws")
    vendor.write_bytes(b"fake-binary")
    if os.name != "nt":
        vendor.chmod(0o755)

    resolved = resolve_dws_command(str(js))

    assert resolved is not None
    assert resolved.argv_prefix == (str(vendor.resolve()),)


def test_resolve_npm_js_entry_falls_back_to_node_when_vendor_missing(tmp_path, monkeypatch):
    js = tmp_path / "pkg" / "bin" / "dws.js"
    js.parent.mkdir(parents=True)
    js.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    monkeypatch.setattr(runner_mod, "_node_binary", lambda *args, **kwargs: "/opt/node/bin/node")

    resolved = resolve_dws_command(str(js))

    assert resolved is not None
    assert resolved.argv_prefix == ("/opt/node/bin/node", str(js.resolve()))


def test_spawn_uses_new_session_on_posix_for_process_group_cleanup(monkeypatch):
    captured: dict = {}

    class FakeProc:
        pass

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(runner_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(runner_mod.subprocess, "Popen", fake_popen)
    runner = DwsRunner.__new__(DwsRunner)
    runner.command = DwsCommand(("dws",), "dws")
    runner.spawn(["auth", "status"], env={"DWS_CONFIG_DIR": "/tmp/isolated"})

    assert captured["kwargs"]["start_new_session"] is True
    assert "creationflags" not in captured["kwargs"]


def test_kill_process_tree_uses_process_group_on_posix(monkeypatch):
    signals: list[tuple[int, int]] = []

    class FakeProc:
        pid = 4321
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def terminate(self):
            raise AssertionError("独立进程组应优先 killpg")

    monkeypatch.setattr(runner_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(runner_mod, "_SIGKILL", 9)
    monkeypatch.setattr(runner_mod.os, "getpgid", lambda pid: 9876, raising=False)
    monkeypatch.setattr(runner_mod.os, "getpgrp", lambda: 1111, raising=False)
    monkeypatch.setattr(
        runner_mod.os,
        "killpg",
        lambda pgid, sig: signals.append((pgid, sig)),
        raising=False,
    )
    monkeypatch.setattr(runner_mod, "_process_group_alive", lambda pgid: False)

    kill_process_tree(FakeProc())

    assert signals == [(9876, runner_mod.signal.SIGTERM)]


def test_kill_process_tree_never_kills_own_group_on_posix(monkeypatch):
    class FakeProc:
        pid = 4321
        terminated = False
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def terminate(self):
            self.terminated = True

    proc = FakeProc()
    monkeypatch.setattr(runner_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(runner_mod, "_SIGKILL", 9)
    monkeypatch.setattr(runner_mod.os, "getpgid", lambda pid: 1111, raising=False)
    monkeypatch.setattr(runner_mod.os, "getpgrp", lambda: 1111, raising=False)
    monkeypatch.setattr(
        runner_mod.os,
        "killpg",
        lambda pgid, sig: (_ for _ in ()).throw(AssertionError("不能向 apphub 自身进程组发信号")),
        raising=False,
    )

    kill_process_tree(proc)

    assert proc.terminated is True


def test_kill_process_tree_escalates_sigkill_for_surviving_group(monkeypatch):
    signals: list[tuple[int, int]] = []

    class FakeProc:
        pid = 4321
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def terminate(self):
            pass

    monkeypatch.setattr(runner_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(runner_mod, "_SIGKILL", 9)
    monkeypatch.setattr(runner_mod, "_KILL_GRACE_S", 0.01)
    monkeypatch.setattr(runner_mod.os, "getpgid", lambda pid: 9876, raising=False)
    monkeypatch.setattr(runner_mod.os, "getpgrp", lambda: 1111, raising=False)
    monkeypatch.setattr(
        runner_mod.os,
        "killpg",
        lambda pgid, sig: signals.append((pgid, sig)),
        raising=False,
    )
    # 父进程已退出，但组内仍有子进程；SIGKILL 之后才清空。
    monkeypatch.setattr(
        runner_mod,
        "_process_group_alive",
        lambda pgid: not any(sig == 9 for _, sig in signals),
    )

    kill_process_tree(FakeProc())

    assert signals[0] == (9876, runner_mod.signal.SIGTERM)
    assert signals[-1] == (9876, 9)


def test_run_json_passes_isolated_env_and_maps_auth_error(tmp_path, monkeypatch):
    binary = _write_fake_binary(tmp_path / "dws")
    runner = DwsRunner(str(binary))
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout='{"ok":false,"error":{"subtype":"business_error","upstream_code":"forbidden.accessDenied","message":"您没有权限访问该文件"}}',
            stderr="",
        )

    monkeypatch.setattr("apphub_apps_lib.dingtalk.runner.subprocess.run", fake_run)
    env = runner.isolated_env(tmp_path / "acc")
    with pytest.raises(AppError) as info:
        runner.run_json(["drive", "+inspect", "--node", "x"], env=env)
    assert info.value.code == CODE_REPO_AUTH
    assert "--format" in captured["argv"]
    assert captured["env"]["DWS_CONFIG_DIR"].endswith("acc\\dws") or captured["env"]["DWS_CONFIG_DIR"].endswith("acc/dws")


def test_run_json_timeout_maps_to_app_error(tmp_path, monkeypatch):
    binary = _write_fake_binary(tmp_path / "dws")
    runner = DwsRunner(str(binary))

    def fake_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr("apphub_apps_lib.dingtalk.runner.subprocess.run", fake_run)
    with pytest.raises(AppError) as info:
        runner.run_json(["auth", "status"], env=runner.isolated_env(tmp_path / "acc"), timeout=1)
    assert "超时" in info.value.message


def test_run_json_explicitly_decodes_dws_output_as_utf8(tmp_path, monkeypatch):
    """Windows 默认 GBK 会把 dws 的 UTF-8 中文解码成乱码，必须显式指定 utf-8。"""

    binary = _write_fake_binary(tmp_path / "dws")
    runner = DwsRunner(str(binary))
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout='{"ok": true, "data": {"name": "示例知识库"}}',
            stderr="",
        )

    monkeypatch.setattr("apphub_apps_lib.dingtalk.runner.subprocess.run", fake_run)
    payload = runner.run_json(
        ["wiki", "space", "list", "--type", "orgWikiSpace"],
        env=runner.isolated_env(tmp_path / "acc"),
    )
    assert payload["data"]["name"] == "示例知识库"
    assert captured.get("encoding") == "utf-8"
    assert captured.get("text") is True
