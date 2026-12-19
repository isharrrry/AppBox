"""测试替身：假进程 / 假端口 / 假时钟。

用例层只依赖 Protocol，所以这里不需要碰真实进程，也不需要 Windows / Linux 分支。
"""

from pathlib import Path
from types import SimpleNamespace

from apphub.application.shared.models import ListeningPort


class FakeClock:
    """可推进的单调时钟；看门狗的退避判断全靠它。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeProcesses:
    """记录拉起/停止，可编程「下一轮就退出」「停止失败」「进程树多看几个」。

    `trees` 用来模拟「真正监听端口的是孙进程」：默认只有自身 PID，
    设置后 `descendant_pids` 会把它一起返回。
    """

    def __init__(self) -> None:
        self.started: dict[str, object] = {}
        self.stopped: list[str] = []
        self.detached: list[str] = []
        self.alive: dict[str, int] = {}
        self.pending_exit: dict[str, int] = {}
        self.fail_next: dict[str, str] = {}
        # 这些条目的 stop() 会「杀不死」，用来验证用例层不谎报 stopped。
        self.fail_stop: set[str] = set()
        # 额外子孙 PID：`tree[service_id] = {5000, 5001}`
        self.trees: dict[str, set[int]] = {}
        # 重启接续：`runstate` 是「上次落盘的记录」，只有 `adopt_ok` 里的条目认领得回来。
        self.runstate: list[dict] = []
        self.adopt_ok: set[str] = set()
        # 认领回来的条目（`stop_all(keep_adopted=True)` 要放过它们）。
        self.adopted_ids: set[str] = set()
        self._next_pid = 4200

    def start(self, service_id, spec, *, extra_env=None):
        if service_id in self.fail_next:
            message = self.fail_next.pop(service_id)
            from apphub.application.shared.errors import CODE_SPAWN_FAILED, AppError

            raise AppError(CODE_SPAWN_FAILED, message)
        if service_id in self.alive:
            # 进程还在：幂等返回旧句柄，spawned=False（看门狗不会重复计数）。
            # `adopted` 必须如实带上：真实实现里接续来的句柄就是这个标记，
            # 用例层靠它决定「不许假装已拉起」。替身抹成 False 会让那条分支
            # 在测试里永不可达，等于没测。
            return self._handle(service_id, adopted=service_id in self.adopted_ids), False
        pid = self._next_pid
        self._next_pid += 1
        self.started[service_id] = spec
        self.alive[service_id] = pid
        return self._handle(service_id), True

    def stop(self, service_id, *, grace_s=5.0):
        self.stopped.append(service_id)
        if service_id in self.fail_stop:
            return False
        self.alive.pop(service_id, None)
        return True

    def detach(self, service_id):
        self.detached.append(service_id)
        if service_id not in self.alive:
            return None
        return self._handle(service_id)

    def terminate(self, child, *, grace_s=5.0):
        service_id = child.service_id
        self.stopped.append(service_id)
        if service_id in self.fail_stop:
            return False
        self.alive.pop(service_id, None)
        return True

    def poll(self, service_id):
        if service_id in self.pending_exit:
            code = self.pending_exit.pop(service_id)
            self.alive.pop(service_id, None)
            return code
        return None

    def forget(self, service_id):
        return None

    def load_runstate(self):
        """重启后读回的「上次是我拉起的那些进程」。"""
        return [dict(item) for item in self.runstate]

    def adopt(self, record):
        """认领一条记录；`adopt_ok` 之外的（进程已退 / PID 被复用）返回 None。"""
        service_id = str(record.get("service_id") or "")
        if service_id not in self.adopt_ok:
            return None
        pid = int(record.get("pid") or 0)
        if pid <= 0:
            return None
        self.alive[service_id] = pid
        self.adopted_ids.add(service_id)
        return self._handle(service_id, float(record.get("started_at") or 0.0), adopted=True)


    def descendant_pids(self, service_id):
        pid = self.alive.get(service_id)
        if not pid:
            return set()
        return {pid} | set(self.trees.get(service_id, ()))

    def stop_all(self, *, keep_adopted: bool = False):
        for service_id in list(self.alive):
            if keep_adopted and service_id in self.adopted_ids:
                continue
            self.stopped.append(service_id)
            self.alive.pop(service_id, None)

    def tail(self, service_id, *, lines=200):
        return f"logs/{service_id}.log", "fake log line"

    def _handle(self, service_id, started_at: float = 0.0, *, adopted: bool = False):
        return SimpleNamespace(
            pid=self.alive[service_id],
            log_path=Path(f"logs/{service_id}.log"),
            service_id=service_id,
            started_at=started_at,
            adopted=adopted,
        )


class FakePorts:
    """可增删的监听端口表；**同一端口允许多条**（SO_REUSEADDR 双绑定是合法场景）。"""

    def __init__(self, ports=()) -> None:
        self.entries: list[ListeningPort] = []
        for port in ports:
            self.listen(port, pid=1, name="placeholder")

    def listen(self, port: int, *, pid: int = 1, name: str = "python.exe", address="127.0.0.1") -> None:
        self.entries.append(
            ListeningPort(port=port, pid=pid, process_name=name, command="", address=address)
        )

    def unlisten(self, port: int) -> None:
        self.entries = [entry for entry in self.entries if entry.port != port]

    def list_listening(self):
        return list(self.entries)
