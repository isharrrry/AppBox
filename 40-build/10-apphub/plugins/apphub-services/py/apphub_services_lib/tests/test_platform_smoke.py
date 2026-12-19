"""平台适配器冒烟：真的起一个进程、真的看得见端口、真的杀得掉。

这一步不能用假进程替代 —— `taskkill /T` 与 `killpg` 的差异、netstat/ss 的解析
只有真起一个监听端口的进程才能验证。Windows 与 Linux 都跑同一条用例。
"""

import re
import shutil
import sys
import time

import pytest

from apphub_services_lib.outbound.platform import make_platform
from apphub_services_lib.outbound.process import ProcessSupervisor
from apphub.application.shared.models import ModeSpec

PORT = 5999


def _wait(predicate, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def _listening_on(port: int) -> bool:
    platform = make_platform()
    return any(item.port == port for item in platform.ports.list_listening())


@pytest.fixture()
def free_port():
    if sys.platform != "win32" and not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("精简 Linux 环境缺少 ss/lsof，跳过依赖系统端口枚举的冒烟")
    if _listening_on(PORT):
        pytest.skip(f"{PORT} 已被占用，跳过平台冒烟（不影响其它用例）")
    return PORT


def test_spawn_port_and_terminate_roundtrip(tmp_path, free_port):
    platform = make_platform()
    supervisor = ProcessSupervisor(platform, tmp_path / "logs")
    spec = ModeSpec(
        key="api",
        label="临时 HTTP",
        cwd=str(tmp_path),
        cmd=f'"{sys.executable}" -m http.server {free_port} --bind 127.0.0.1',
        ports=(free_port,),
    )

    child, spawned = supervisor.start("smoke", spec)
    assert spawned is True
    try:
        assert _wait(lambda: _listening_on(free_port)), "拉起了但端口没被监听到"
        assert supervisor.poll("smoke") is None, "进程不该已经退出"
        assert platform.processes.is_alive(child.pid), "按 PID 判活失败"
    finally:
        assert supervisor.stop("smoke", grace_s=1.0) is True

    assert _wait(lambda: not _listening_on(free_port)), "停止后端口仍在监听（孤儿进程）"
    path, text = supervisor.tail("smoke")
    # 日志按日期分文件：<条目>-<方式>-YYYY-MM-DD.log。
    assert re.fullmatch(r".*smoke-api-\d{4}-\d{2}-\d{2}\.log", path), path


def test_unknown_pid_reports_not_alive():
    platform = make_platform()
    # Windows 上用 4 这种系统保留 PID 会被拒绝打开；Linux 上 4194304 超过 pid_max。
    assert platform.processes.is_alive(0) is False
    assert platform.processes.is_alive(-1) is False
