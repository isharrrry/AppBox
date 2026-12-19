"""被管进程的日志按「进程启动那天」分文件；`tail` 只读最新那天并报出读到的是哪个文件。"""

import os
import sys
import time

import pytest

from apphub_services_lib.outbound.platform import make_platform
from apphub_services_lib.outbound.process import ProcessSupervisor
from apphub.application.shared.models import ModeSpec


def _spec(tmp_path) -> ModeSpec:
    script = tmp_path / "hello.py"
    script.write_text("print('hi')\n", encoding="utf-8")
    return ModeSpec(
        key="run",
        label="运行",
        cwd=str(tmp_path),
        cmd=f'"{sys.executable}" "{script}"',
        ports=(),
    )


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _wait_exit(supervisor: ProcessSupervisor, service_id: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if supervisor.poll(service_id) is not None:
            return
        time.sleep(0.05)
    pytest.fail("子进程没有在超时前退出")


def _logs(tmp_path, *names: str):
    directory = tmp_path / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text(name, encoding="utf-8")
    return directory


def test_log_file_name_carries_start_date(tmp_path):
    supervisor = ProcessSupervisor(make_platform(), tmp_path / "logs")
    try:
        child, spawned = supervisor.start("hello", _spec(tmp_path))
        assert spawned is True
        assert child.log_path.parent == tmp_path / "logs"
        assert child.log_path.name == f"hello-run-{_today()}.log"
        assert child.log_path.is_file()

        path, text = supervisor.tail("hello")
        assert path == str(child.log_path)
        assert "启动：" in text
    finally:
        supervisor.stop("hello", grace_s=1.0)


def test_restart_on_the_same_day_reuses_the_same_file(tmp_path):
    supervisor = ProcessSupervisor(make_platform(), tmp_path / "logs")
    try:
        supervisor.start("hello", _spec(tmp_path))
        _wait_exit(supervisor, "hello")
        child, spawned = supervisor.start("hello", _spec(tmp_path))
        assert spawned is True

        assert [item.name for item in (tmp_path / "logs").glob("hello-run-*.log")] == [
            f"hello-run-{_today()}.log"
        ]
        path, text = supervisor.tail("hello")
        assert path == str(child.log_path)
        assert "启动：" in text
        assert "重新拉起：" in text
    finally:
        supervisor.stop("hello", grace_s=1.0)


def test_running_across_midnight_keeps_one_file(tmp_path, monkeypatch):
    supervisor = ProcessSupervisor(make_platform(), tmp_path / "logs")
    try:
        monkeypatch.setattr(ProcessSupervisor, "_log_date", lambda self: "2024-03-01")
        supervisor.start("hello", _spec(tmp_path))
        _wait_exit(supervisor, "hello")

        monkeypatch.setattr(ProcessSupervisor, "_log_date", lambda self: "2024-03-02")
        child, _ = supervisor.start("hello", _spec(tmp_path))
        assert child.log_path.name == "hello-run-2024-03-02.log"
        assert sorted(item.name for item in (tmp_path / "logs").glob("hello-run-*.log")) == [
            "hello-run-2024-03-01.log",
            "hello-run-2024-03-02.log",
        ]

        path, _ = supervisor.tail("hello")
        assert path == str(child.log_path)
    finally:
        supervisor.stop("hello", grace_s=1.0)

    path, text = supervisor.tail("hello")
    assert path == str(tmp_path / "logs" / "hello-run-2024-03-02.log")
    assert "启动：" in text


def test_tail_prefers_newest_date_over_newer_mtime(tmp_path):
    logs = _logs(tmp_path, "hello-run-2024-03-01.log", "hello-run-2024-03-02.log")
    os.utime(logs / "hello-run-2024-03-01.log", (time.time(), time.time()))

    path, text = ProcessSupervisor(make_platform(), logs).tail("hello")

    assert path == str(logs / "hello-run-2024-03-02.log")
    assert "hello-run-2024-03-02.log" in text


def test_legacy_undated_log_is_still_readable(tmp_path):
    logs = _logs(tmp_path, "hello-run.log")

    path, text = ProcessSupervisor(make_platform(), logs).tail("hello")

    assert path == str(logs / "hello-run.log")
    assert "hello-run.log" in text


def test_tail_without_any_log_file_returns_empty(tmp_path):
    assert ProcessSupervisor(make_platform(), tmp_path / "logs").tail("hello") == ("", "")
