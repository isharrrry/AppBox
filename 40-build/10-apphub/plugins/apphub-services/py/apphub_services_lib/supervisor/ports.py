"""用例层端口：进程监督与端口枚举的最小接口。

adapters 里的 `ProcessSupervisor` 与平台 `PortSource` 结构上满足这两个 Protocol，
但用例层不 import 它们 —— 换实现（真进程 / 假进程）只改组合根。
"""

from typing import Protocol

from apphub.application.shared.models import ListeningPort, ModeSpec


class ChildHandle(Protocol):
    """拉起成功后的句柄，用例只需要 pid 与日志路径。"""

    @property
    def pid(self) -> int:
        ...

    @property
    def log_path(self) -> object:
        ...


class ProcessRunner(Protocol):
    """按条目 id 起停子进程。"""

    def start(
        self, service_id: str, spec: ModeSpec, *, extra_env: dict[str, str] | None = None
    ) -> tuple[ChildHandle, bool]:
        """返回 `(句柄, 是否真的新起了一个)`；已在跑时 `spawned=False`。"""
        ...

    def stop(self, service_id: str, *, grace_s: float = 5.0) -> bool:
        """停整棵树；返回**进程是否确已退出**。"""
        ...

    def detach(self, service_id: str) -> ChildHandle | None:
        """把句柄摘出来（不再受本表管理），供调用方在锁外慢慢终止。"""
        ...

    def terminate(self, child: ChildHandle, *, grace_s: float = 5.0) -> bool:
        """终止一个已摘出的句柄；返回**进程是否确已退出**。"""
        ...

    def poll(self, service_id: str) -> int | None:
        """已退出返回退出码（已转有符号），仍在跑返回 None。"""

    def descendant_pids(self, service_id: str) -> set[int]:
        """该条目整棵进程树；没有句柄时返回空集。"""

    def forget(self, service_id: str) -> None:
        ...

    def load_runstate(self) -> list[dict]:
        """读回上次落盘的受管进程记录（`service_id` / `mode` / `pid` / `created_at`）。

        没有落盘能力或文件读不出来时一律返回空表：**补记失败不能变成起不来**。
        """
        ...

    def adopt(self, record: dict) -> ChildHandle | None:
        """按一条记录认领「重启前拉起、现在仍活着」的进程。

        验不过（PID 不在了、创建时刻对不上）返回 `None`——宁可不认，也不能把
        一个被复用了 PID 的陌生进程当成自己的。返回的句柄与 `start()` 同形状，
        但**没有 `Popen`**：退出码无从得知。
        """
        ...

    def stop_all(self) -> None:
        """进程退出前统一收尾，不留孤儿。"""

    def tail(self, service_id: str, *, lines: int = 200) -> tuple[str, str]:
        ...


class PortProbe(Protocol):
    """枚举本机监听端口。同一端口可能有多个监听者，由用例层聚合。"""

    def list_listening(self) -> list[ListeningPort]:
        ...
