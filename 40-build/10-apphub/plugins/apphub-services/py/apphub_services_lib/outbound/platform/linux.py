"""Unix 平台适配（Linux / macOS）。

- 列端口：优先 `ss -tlnp`，没有就回退 `lsof -iTCP -sTCP:LISTEN -P -n`；
  非 root 时 `ss` 看不到别人的 PID，此时保留端口记录、PID 记 0。
- 判存活：`os.kill(pid, 0)`。
- 杀进程树：本工具的 Popen 都用 `start_new_session=True` 起，进程组首进程即 pid，
  因此 `killpg(pgid)` 一次带走整棵树（`dotnet run` 的子进程不会漏）。
"""

import os
import signal
import subprocess

from .base import PortEntry

_SUBPROCESS_TIMEOUT_S = 10


def _run(argv: list[str]) -> str:
    """跑一条只读命令；失败或超时一律返回空串，调用方回退下一种工具。"""
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=_SUBPROCESS_TIMEOUT_S
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _boot_time() -> float | None:
    """开机时刻（unix 秒），来自 `/proc/stat` 的 `btime` 行；读不到返回 None。"""
    try:
        with open("/proc/stat", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, IndexError, ValueError):
        return None
    return None


def _clk_tck() -> float:
    """每秒的时钟 tick（`starttime` 的单位）；取不到按 Linux 的缺省 100。"""
    try:
        value = os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        return 100.0
    return float(value) if value and value > 0 else 100.0



class UnixPortSource:
    """ss 优先、lsof 回退；两种输出解析成同一个 PortEntry。"""

    def list_listening(self) -> list[PortEntry]:
        entries = self._from_ss(_run(["ss", "-tlnp"]))
        if entries:
            return entries
        return self._from_lsof(_run(["lsof", "-iTCP", "-sTCP:LISTEN", "-P", "-n"]))

    def _from_ss(self, output: str) -> list[PortEntry]:
        entries: list[PortEntry] = []
        seen: set[tuple[int, int]] = set()
        for line in output.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 4:
                continue
            address, port = self._split_address(parts[3])
            if port == 0:
                continue
            users = self._parse_users(" ".join(parts[5:])) if len(parts) >= 6 else []
            if not users:
                if (port, 0) not in seen:
                    seen.add((port, 0))
                    entries.append(
                        PortEntry(port=port, pid=0, process_name="Unknown", command="", address=address)
                    )
                continue
            for name, pid in users:
                if (port, pid) in seen:
                    continue
                seen.add((port, pid))
                entries.append(
                    PortEntry(port=port, pid=pid, process_name=name, command="", address=address)
                )
        entries.sort(key=lambda item: item.port)
        return entries

    def _from_lsof(self, output: str) -> list[PortEntry]:
        entries: list[PortEntry] = []
        seen: set[tuple[int, int]] = set()
        for line in output.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 9:
                continue
            name = parts[0]
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            address, port = self._split_address(parts[8])
            if port == 0 or (port, pid) in seen:
                continue
            seen.add((port, pid))
            entries.append(
                PortEntry(port=port, pid=pid, process_name=name, command="", address=address)
            )
        entries.sort(key=lambda item: item.port)
        return entries

    @staticmethod
    def _split_address(text: str) -> tuple[str, int]:
        """`0.0.0.0:5085`、`[::]:5085`、`*:5085` 都拆成 (address, port)。"""
        bracket = text.rfind("]")
        colon = text.rfind(":")
        if colon <= 0:
            return text, 0
        address = text[:colon] or "*"
        try:
            return address, int(text[colon + 1 :])
        except ValueError:
            return address, 0

    @staticmethod
    def _parse_users(text: str) -> list[tuple[str, int]]:
        """解析 `users:(("python",pid=1234,fd=7),...)`。"""
        marker = "users:("
        start = text.find(marker)
        if start < 0:
            return []
        body = text[start + len(marker) :]
        body = body.rstrip(")")
        users: list[tuple[str, int]] = []
        for chunk in body.split("),("):
            clean = chunk.lstrip("(").rstrip(")")
            fields = clean.split(",")
            if len(fields) < 2:
                continue
            name = fields[0].strip('"')
            pid_field = fields[1].strip()
            if pid_field.startswith("pid="):
                try:
                    users.append((name, int(pid_field[4:])))
                except ValueError:
                    continue
        return users


class UnixProcessControl:
    """POSIX 信号语义：先 SIGTERM，升级 SIGKILL 由用例层决定。"""

    # SIGTERM 对控制台程序有效，可以留宽限期等它自己退。
    graceful_supported = True

    def is_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        # Linux 上已退出但父进程尚未回收的进程是僵尸（state=Z / X）：
        # `kill(pid, 0)` 对僵尸仍会成功；若把它判活，停止流程会一直等不到退出，
        # 认领来的进程也会「停不掉」。先看 /proc 状态，没有 /proc 的环境再回退。
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
                state = handle.read().rsplit(")", 1)[1].split()[0]
            if state in ("Z", "X"):
                return False
        except (OSError, IndexError):
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # 存在但属于别人
        return True

    def terminate_tree(self, pid: int, *, force: bool) -> bool:
        if pid <= 0:
            return False
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return True
        # 防自杀：进程组首进程若与本进程同组（调试/直跑时可能发生），
        # killpg 会把看门狗线程自己一起带走，此时退化为只杀目标 pid。
        if pgid == os.getpgrp():
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            return True
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return True

    def name_of(self, pid: int) -> str:
        try:
            return open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace").read().strip()
        except OSError:
            return ""

    def start_time_of(self, pid: int) -> float | None:
        """进程创建时刻（unix 秒）；读不到返回 None。

        用途只有「挡 PID 复用」（认领重启前拉起的进程时要确认是同一个）。

        `/proc/<pid>/stat` 的第 22 字段 `starttime` 是**开机以来的时钟 tick**，
        换算成 unix 秒要加上开机时刻 `btime`（在 `/proc/stat` 里）。字段切分不能
        按空白直接 split：comm 里可以有空格和括号，必须以**最后一个** `)` 为界。
        """
        if pid <= 0:
            return None
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
                tail = handle.read().rsplit(")", 1)[1].split()
            ticks = int(tail[19])
        except (OSError, IndexError, ValueError):
            return None
        boot = _boot_time()
        if boot is None:
            return None
        return boot + ticks / _clk_tck()

    def descendant_pids(self, pid: int) -> set[int]:
        """读 /proc/*/stat 的 ppid 列，BFS 出整棵树。"""
        if pid <= 0:
            return set()
        try:
            names = os.listdir("/proc")
        except OSError:
            # macOS 没有 /proc：退化为只认自身，不让上层 500。
            return {pid}
        parents: dict[int, int] = {}
        for name in names:
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as handle:
                    rest = handle.read().rsplit(")", 1)[1].split()
                # 僵尸进程已经退出，只是还挂在进程表里；当成「树还活着」会无限等待。
                if rest[0] in ("Z", "X"):
                    continue
                parents[int(name)] = int(rest[1])
            except (OSError, ValueError, IndexError):
                continue
        children: dict[int, list[int]] = {}
        for child, parent in parents.items():
            children.setdefault(parent, []).append(child)
        result: set[int] = {pid}
        queue = [pid]
        while queue:
            current = queue.pop()
            for child in children.get(current, ()):
                if child not in result:
                    result.add(child)
                    queue.append(child)
        return result


class UnixPlatform:
    """Linux / macOS 组合：命令走 `/bin/sh -lc`，子进程独立会话。"""

    name = "unix"

    def __init__(self) -> None:
        self._ports = UnixPortSource()
        self._processes = UnixProcessControl()

    def build_command(self, cmd: str) -> list[str]:
        return ["/bin/sh", "-lc", cmd]

    def spawn_kwargs(self) -> dict:
        return {"start_new_session": True}

    @property
    def ports(self) -> UnixPortSource:
        return self._ports

    @property
    def processes(self) -> UnixProcessControl:
        return self._processes

    def focus_window(self, pid: int) -> bool:
        """Linux 下未实现，恒返回 False。

        X11 要 Xlib，Wayland 连「枚举别人的窗口」都不给；实用做法是调
        wmctrl / xdotool，但那是外部命令、要额外装包，按零第三方依赖的约束放弃。
        如实返回 False，不假装成功。
        """
        return False

    def open_url(self, url: str) -> bool:
        """交给桌面环境的 `xdg-open`；没装或没有图形会话时返回 False。"""
        try:
            subprocess.Popen(
                ["xdg-open", url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            return False
        return True


__all__ = ["UnixPlatform", "UnixPortSource", "UnixProcessControl"]
