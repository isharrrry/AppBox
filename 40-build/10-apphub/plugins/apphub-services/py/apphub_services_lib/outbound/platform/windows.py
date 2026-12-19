"""Windows 平台适配。

三件事都不引第三方库：
- 列端口：`netstat -ano`（不带 `-p`，一次拿到 IPv4 与 IPv6 两族），PID→进程名用 `tasklist`
  批量缓存，`tasklist` 没给出的再走 `QueryFullProcessImageNameW` 兜底（见 `_image_name`）；
- 判存活：`OpenProcess` + `GetExitCodeProcess`（`os.kill(pid, 0)` 在 Windows 上不可靠）；
- 杀进程树：`taskkill /PID x /T /F`。

进程树是必须的：`dotnet run`、`cmd /c ...` 都会派生真正干活的子进程，
只杀父进程会留下占着端口的孤儿。

**为什么不用「温和终止」**：`taskkill /T` 不带 `/F` 只能给有窗口的进程发 WM_CLOSE，
控制台程序（python / node / cmd）收到的是 rc=128「This process can only be terminated
forcefully」而**继续存活**。留宽限期只会白等，所以这里一律强杀，`graceful_supported=False`
让用例层跳过宽限期。
"""

import ctypes
import csv
import io
import os
import re
import subprocess
import time

from .base import PortEntry

# Win32 常量：只查状态，不开权限，避免对系统进程报错。
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_STILL_ACTIVE = 259

# 1601-01-01 → 1970-01-01 的 100 ns 计数：FILETIME 与 unix 时间的纪元差。
_FILETIME_UNIX_EPOCH = 116444736000000000

# `tasklist` 缓存时长：端口页一秒一刷也没必要每次都拉起一个进程。
_NAME_TTL_S = 10.0

# `QueryFullProcessImageNameW` 的输出缓冲区：32768 个 WCHAR 是 Windows 给路径留的上限。
_IMAGE_NAME_MAX = 32768

_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = 2**64 - 1

_SW_RESTORE = 9

# 窗口回调：HWND 一律走 void*。声明成默认的 c_int 会在 64 位下把句柄截断成
# 负的 32 位整数，后续 SetForegroundWindow 拿到的是一个不存在的窗口。
# 非 Windows 平台没有 WINFUNCTYPE；做成条件定义，避免跨平台 import 本模块时崩溃。
_WNDENUMPROC = (
    ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    if hasattr(ctypes, "WINFUNCTYPE")
    else None
)


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_ulong),
        ("cntUsage", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", ctypes.c_ulong),
        ("cntThreads", ctypes.c_ulong),
        ("th32ParentProcessID", ctypes.c_ulong),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_ulong),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _process_table() -> dict[int, int]:
    """pid → ppid 全表（Toolhelp 快照）；失败返回空表，调用方退化为「只认自身 pid」。"""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_ulong, ctypes.c_ulong]
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        return {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        table: dict[int, int] = {}
        ok = kernel32.Process32FirstW(ctypes.c_void_p(snapshot), ctypes.byref(entry))
        while ok:
            table[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            ok = kernel32.Process32NextW(ctypes.c_void_p(snapshot), ctypes.byref(entry))
        return table
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(snapshot))


def _image_name(pid: int) -> str:
    """按 PID 取可执行文件名，取不到返回空串。

    **为什么单靠 `tasklist` 不够**：它只列出「本进程看得见」的进程。实测在一个受限会话里
    `tasklist /FO CSV /NH` 只回 29 行（同一台机器上有 200+ 进程），于是 54 条监听端口里
    47 条的进程名都成了 `Unknown`——端口页上一整列「—」，用户根本认不出这些端口是谁占的。

    这条 API 走内核句柄：`PROCESS_QUERY_LIMITED_INFORMATION` 拿得到句柄就能读路径，
    实测 sshd / node / svchost / clash 全部可读；只有 System(4) 这类受保护进程给空串。

    只返回文件名不返回完整路径：整行显示 `C:\\Program Files\\nodejs\\node.exe` 会把「进程名」
    这一列撑爆，而判读「这是 node」用不到路径。
    """
    if pid <= 0:
        return ""
    try:
        kernel32 = ctypes.windll.kernel32
        # 句柄一律按 void* 声明：默认 c_int 会在 64 位上把句柄截断成负数。
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            buffer = ctypes.create_unicode_buffer(_IMAGE_NAME_MAX)
            size = ctypes.c_ulong(_IMAGE_NAME_MAX)
            if not kernel32.QueryFullProcessImageNameW(
                ctypes.c_void_p(handle), 0, buffer, ctypes.byref(size)
            ):
                return ""
            return os.path.basename(buffer.value)
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        # 进程恰好在这中间退出、或句柄被策略拦下——都只是「这个名字读不到」，不该炸整次扫描。
        return ""


def _process_start_time(pid: int) -> float | None:
    """按 PID 取进程创建时刻（unix 秒），取不到返回 None。

    只有一个用途：**挡 PID 复用**。重启控制台后要认领「上次运行拉起的进程」，
    「PID 还活着」不足以证明是同一个进程——那个进程可能早退出了，PID 被系统
    分给了别人，认领过来就会对着一个不相干的进程显示「运行中」，停止时还会杀掉它。
    创建时刻对得上才认。

    `GetProcessTimes` 回的是 FILETIME（自 1601-01-01 起的 100 ns 计数），
    减掉两个纪元的差值再除 10^7 就是 unix 秒。
    """
    if pid <= 0:
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
        kernel32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
        ]
        kernel32.GetProcessTimes.restype = ctypes.c_bool
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            created = ctypes.c_uint64()
            exited = ctypes.c_uint64()
            kernel = ctypes.c_uint64()
            user = ctypes.c_uint64()
            ok = kernel32.GetProcessTimes(
                ctypes.c_void_p(handle),
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            )
            if not ok or not created.value:
                return None
            return (created.value - _FILETIME_UNIX_EPOCH) / 10_000_000
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        # 进程恰好退出、或受保护进程不给句柄：只是「读不到创建时刻」，不该炸整轮。
        return None


def _user32():
    """声明参数类型后的 user32：缺 argtypes 时 64 位句柄会被截断。"""
    user32 = ctypes.windll.user32
    user32.EnumWindows.argtypes = [_WNDENUMPROC, ctypes.c_void_p]
    user32.EnumWindows.restype = ctypes.c_bool
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_bool
    user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.ShowWindow.restype = ctypes.c_bool
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.SetForegroundWindow.restype = ctypes.c_bool
    user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
    user32.BringWindowToTop.restype = ctypes.c_bool
    user32.AttachThreadInput.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_bool]
    user32.AttachThreadInput.restype = ctypes.c_bool
    ctypes.windll.kernel32.GetCurrentThreadId.restype = ctypes.c_ulong
    return user32


def _first_window(user32, pid: int) -> int:
    """该 pid 第一个「可见且有标题」的顶层窗口；没有返回 0。

    一个大进程常有多个顶层窗口，这里没有更好的挑法，取 EnumWindows 先到的那个。
    """
    found: list[int] = []

    def _visit(hwnd, _lparam) -> bool:
        owner = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid:
            return True
        if not user32.IsWindowVisible(hwnd) or user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        found.append(hwnd or 0)
        return False

    callback = _WNDENUMPROC(_visit)
    user32.EnumWindows(callback, None)
    return found[0] if found else 0


def _force_foreground(user32, hwnd: int) -> bool:
    """`SetForegroundWindow` 被前台锁拒绝后的退路。

    系统只允许「当前前台进程」或刚收到用户输入的进程抢前台，否则静默返回 0。
    官方绕过方式是临时把本线程挂到前台线程的输入队列上（AttachThreadInput），
    抢完再摘掉 —— 不摘会让两个线程共享输入状态。
    """
    foreground = user32.GetForegroundWindow() or 0
    fore_thread = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    current_thread = ctypes.windll.kernel32.GetCurrentThreadId()
    if not fore_thread or fore_thread == current_thread:
        return False
    attached = False
    try:
        attached = bool(user32.AttachThreadInput(current_thread, fore_thread, True))
        user32.BringWindowToTop(hwnd)
        return bool(user32.SetForegroundWindow(hwnd))
    finally:
        if attached:
            user32.AttachThreadInput(current_thread, fore_thread, False)


class WindowsPortSource:
    """netstat 解析器。只认 LISTENING 的 TCP 行，不认 UDP。"""

    _LINE = re.compile(r"^\s*TCP\s+(\S+):(\d+)\s+(\S+):(\d+)\s+(\S+)\s+(\d+)\s*$")

    def __init__(self, processes: "WindowsProcessControl | None" = None) -> None:
        # 共用同一个 ProcessControl，`tasklist` 的 _NAME_TTL_S 缓存才真正生效；
        # 每个来源各建一个实例会让缓存永远为空，每次扫描都新起一个 tasklist。
        self._processes = processes

    def list_listening(self) -> list[PortEntry]:
        try:
            result = subprocess.run(
                ["netstat", "-ano"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return []

        names = self._processes.names() if self._processes is not None else {}
        entries: list[PortEntry] = []
        for line in result.stdout.splitlines():
            match = self._LINE.match(line)
            if not match or match.group(5).upper() != "LISTENING":
                continue
            address, port_text, _, _, _, pid_text = match.groups()
            pid = int(pid_text)
            # `tasklist` 只列本进程看得见的进程，漏掉的（系统服务、别的会话里的）
            # 用 PID 直接问内核要名字，否则整列都是 Unknown。
            name = names.get(pid, "")
            if not name and self._processes is not None:
                name = self._processes.image_name(pid)
            entries.append(
                PortEntry(
                    port=int(port_text),
                    pid=pid,
                    process_name=name or "Unknown",
                    command="",
                    address=address,
                )
            )
        entries.sort(key=lambda item: item.port)
        return entries


class WindowsProcessControl:
    """按 PID 判活/杀进程树；进程名缓存由 `names()` 统一提供。"""

    # 控制台程序没有可投递的 WM_CLOSE，本平台不支持「先温和再升级」。
    graceful_supported = False

    def __init__(self) -> None:
        self._names: dict[int, str] = {}
        self._names_at = 0.0
        # `tasklist` 看不到的进程名（见 `_image_name`），单独缓存。
        self._images: dict[int, str] = {}
        self._images_at = 0.0

    def is_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid
        )
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    def terminate_tree(self, pid: int, *, force: bool) -> bool:
        """强杀整棵进程树；返回「进程确实不在了」而不是「命令跑过」。

        `force` 保留在签名里与 Unix 语义对齐，Windows 上无区别（见模块注释）。
        """
        if pid <= 0:
            return False
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if result.returncode == 0:
            return True
        # taskkill 把「进程不存在」打在 stderr 且可能被本地化，所以不依赖文案：
        # 直接问一次系统，进程真的没了就算幂等成功。
        return not self.is_alive(pid)

    def name_of(self, pid: int) -> str:
        """进程名：先查批量列表，查不到再向内核要。

        只查 `names()` 不够：`tasklist` 在受限会话里可能只列出十分之一进程
        （实测 205 → 29 行），于是「在跑但不监听端口」的条目在进程屏上名字空着，
        端口行却因为有 `image_name` 兜底而正常——同一个进程两处显示不一致。
        """
        name = self.names().get(pid, "")
        return name or self.image_name(pid)

    def start_time_of(self, pid: int) -> float | None:
        return _process_start_time(pid)

    def image_name(self, pid: int) -> str:
        """`names()` 没给出的进程名，用内核句柄补一次；结果缓存 `_NAME_TTL_S`。

        缓存与 `names()` **分开**：`names()` 每次刷新整体替换，兜底结果不想被它冲掉；
        但必须跟着同一个周期过期——PID 会被复用，永久缓存会报出上一个进程的名字。
        空串也缓存：对着同一个受保护进程反复 `OpenProcess` 没有意义。
        """
        if pid <= 0:
            return ""
        now = time.monotonic()
        if now - self._images_at >= _NAME_TTL_S:
            self._images.clear()
            self._images_at = now
        if pid in self._images:
            return self._images[pid]
        name = _image_name(pid)
        self._images[pid] = name
        return name

    def descendant_pids(self, pid: int) -> set[int]:
        """Toolhelp 快照拿全表，再按 parent 关系 BFS 出整棵树。"""
        if pid <= 0:
            return set()
        table = _process_table()
        children: dict[int, list[int]] = {}
        for child, parent in table.items():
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

    def names(self) -> dict[int, str]:
        """批量取 PID→进程名，`_NAME_TTL_S` 内复用。"""
        now = time.monotonic()
        if self._names and now - self._names_at < _NAME_TTL_S:
            return dict(self._names)
        try:
            result = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return dict(self._names)
        names: dict[int, str] = {}
        for row in csv.reader(io.StringIO(result.stdout)):
            if len(row) < 2:
                continue
            try:
                names[int(row[1])] = row[0]
            except (TypeError, ValueError):
                continue
        self._names, self._names_at = names, now
        return dict(names)


class WindowsPlatform:
    """Windows 组合：命令走 `cmd /c`，子进程独立进程组（Ctrl+C 不牵连本进程）。"""

    name = "windows"

    def __init__(self) -> None:
        self._processes = WindowsProcessControl()
        self._ports = WindowsPortSource(self._processes)

    def build_command(self, cmd: str) -> str:
        """`cmd /d /s /c` + 原样命令行。

        命令本身以引号开头时（`"C:\\path\\python.exe" -m http.server`）必须再包一层，
        这是 cmd 的官方形式：`cmd /d /s /c ""C:\\path\\python.exe" -m http.server"`。
        返回整串而不是 list：list 会被 subprocess 重新加引号并转义成 `\\"`。
        """
        inner = f'"{cmd}"' if cmd.startswith('"') else cmd
        return f"cmd /d /s /c {inner}"

    def spawn_kwargs(self) -> dict:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}

    @property
    def ports(self) -> WindowsPortSource:
        return self._ports

    @property
    def processes(self) -> WindowsProcessControl:
        return self._processes

    def focus_window(self, pid: int) -> bool:
        try:
            if pid <= 0:
                return False
            user32 = _user32()
            hwnd = _first_window(user32, pid)
            if not hwnd:
                return False
            user32.ShowWindow(hwnd, _SW_RESTORE)
            return bool(user32.SetForegroundWindow(hwnd)) or _force_foreground(user32, hwnd)
        except Exception:
            return False

    def open_url(self, url: str) -> bool:
        """`os.startfile` 走 ShellExecute，不阻塞、不留控制台窗口。"""
        try:
            os.startfile(url)
            return True
        except Exception:
            return False


__all__ = ["WindowsPlatform", "WindowsPortSource", "WindowsProcessControl"]
