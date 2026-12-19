"""应用和服务共享的图标提取不能并发冷启动 Windows Shell。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from time import sleep

from apphub.adapters.outbound import exe_icon


def test_cold_icon_requests_serialize_and_reuse_success(monkeypatch):
    gate = Barrier(4)
    extracting = Lock()
    calls = []

    def extract(path):
        assert extracting.acquire(blocking=False), "Shell 图标提取发生并发"
        try:
            calls.append(path)
            sleep(0.02)
            return path.encode()
        finally:
            extracting.release()

    def request(path):
        gate.wait(timeout=5)
        return exe_icon.icon_for_cmd(path)

    monkeypatch.setattr(exe_icon, "_ICON_CACHE", {})
    monkeypatch.setattr(exe_icon, "resolve_program", lambda cmd, cwd: cmd)
    monkeypatch.setattr(exe_icon, "_icon_to_png", extract)
    paths = ["a.exe", "b.exe"] * 2
    with ThreadPoolExecutor(max_workers=4) as workers:
        assert list(workers.map(request, paths)) == [path.encode() for path in paths]
    assert sorted(calls) == ["a.exe", "b.exe"]
