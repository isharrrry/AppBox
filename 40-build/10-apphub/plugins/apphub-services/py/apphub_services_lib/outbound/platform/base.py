"""平台端口：进程控制与端口枚举的抽象。

用例层只认这三个 Protocol；Windows / Linux 的差别在 adapters/platform/ 里各自落地。
新增平台（例如未来的 RT Linux 交叉验证机）只需再写一个实现并在 factory 注册。
"""

from typing import Protocol

from apphub.application.shared.models import ListeningPort

# 端口记录结构属于用例层（application/models），本层只负责填充。
PortEntry = ListeningPort


class PortSource(Protocol):
    """枚举本机正在监听的 TCP 端口。"""

    def list_listening(self) -> list[PortEntry]:
        ...


class ProcessControl(Protocol):
    """按 PID 观察与终止进程。"""

    # 该平台能否「先温和再升级」。Windows 上对无窗口的控制台程序没有等价信号，
    # 只能强杀；调用方据此决定要不要留宽限期（留也只会空耗）。
    graceful_supported: bool

    def is_alive(self, pid: int) -> bool:
        ...

    def descendant_pids(self, pid: int) -> set[int]:
        """`pid` 的整棵进程树（含自身）。

        就绪判定必须用它而不是 PID 相等：`dotnet run` 真正监听端口的是
        cmd → dotnet → apphost 链上的孙进程，直接子进程的 PID 永远不会出现在
        端口表里。"""

    def terminate_tree(self, pid: int, *, force: bool) -> bool:
        """先温和、再升级由调用方决定；`force=True` 直接强杀进程树。"""

    def name_of(self, pid: int) -> str:
        ...

    def start_time_of(self, pid: int) -> float | None:
        """进程创建时刻（unix 秒）；读不到返回 None。

        唯一用途是**挡 PID 复用**：重启控制台后要把「上次运行拉起的进程」认领回来，
        只验「PID 还活着」不够——那个进程可能早退了，PID 被系统分给了别人。
        """


class Platform(Protocol):
    """一个平台需要提供的东西，三件：怎么起、怎么杀、怎么列端口。"""

    name: str

    def build_command(self, cmd: str) -> str | list[str]:
        """把配置里的一行命令变成 Popen 能吃的形式。

        Windows 返回**整串**（`cmd /d /s /c ...`）：交给 CreateProcess 原样解析，
        避免 subprocess 把命令内部的引号转义成 `\\"` 导致 cmd 不认。
        Unix 返回 argv 列表（`/bin/sh -lc`）。
        """

    def spawn_kwargs(self) -> dict:
        """`subprocess.Popen` 的平台相关参数：新进程组、创建标志等。"""

    @property
    def ports(self) -> PortSource:
        ...

    @property
    def processes(self) -> ProcessControl:
        ...

    def focus_window(self, pid: int) -> bool:
        """把该进程拥有的顶层窗口切到前台。找不到窗口返回 False。"""

    def open_url(self, url: str) -> bool:
        """用系统默认浏览器打开链接。成功发起返回 True。"""
