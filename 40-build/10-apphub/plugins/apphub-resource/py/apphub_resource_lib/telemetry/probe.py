r"""零依赖资源采集：CPU 使用率、内存、磁盘、GPU、网络。

不引 `psutil`（不在 pyproject 依赖里）：Windows 走 `ctypes`（`GetSystemTimes` /
`GlobalMemoryStatusEx` / `iphlpapi.GetIfTable2`），Linux 读 `/proc` 与 `/sys`。取不到的项给
`None`，不编造数字 —— api-server 允许这些字段为 null。

CPU 与网络都靠两次采样算增量：第一次只有基线（`usage_percent` / `rx_mbps` / `tx_mbps`
为 `None`），第二次起才有值。

各字段在哪些平台能拿到、拿不到是什么：
  - `cpu` / `mem` / `disk`：三平台都有（Windows 走 kernel32，Linux 读 /proc，其它平台 `None`）。
    其中 `disk` 除主分区容量外还带 `partitions`（各挂载点）与 `io`（读写速率）：
    Linux 读 `/proc/diskstats` 的累计字节，Windows 用 PDH 性能计数器
    `\PhysicalDisk(_Total)\Disk {Read,Write} Bytes/sec`（两者都是首次采样只给基线）。
  - `net`：Windows 走 `iphlpapi.GetIfTable2`，Linux 读 `/proc/net/dev`；取「主用网卡」的
    累计收发字节再算速率，并带上该网卡的出站 IPv4（`ip`）。
    **首次采样、换了一块网卡、或一块已连上的网卡都没有 → `None`**。
  - `gpu`：Windows 走 NVML（ctypes 直调 `libnvidia-ml`，能拿到 MIG 切分后**每个实例**的显存；
    实例级利用率驱动不支持，给 `None`），NVML 不可用时退 `nvidia-smi`；Linux 先读 amdgpu 的
    sysfs 计数，再退 `nvidia-smi`（不用 NVML，原因见 `_gpu()` 注释）。都拿不到是 `None`。
    `None` 的含义是「本机没采到」，不是 0 —— 界面上照此显示。
    有 nvidia-smi 的机器另有一个后台采样线程（`start_gpu_util_sampler`）：每秒采一次
    利用率，对外多给「近 10 秒最高值」，避免短请求落在两次页面轮询之间被看成一直 0%。
"""

import ctypes
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger("apphub.resource_probe")

# 上一次的 CPU 计数，用于算增量；模块级缓存即可（一个进程只采一份）。
_cpu_last: dict[str, float] = {}
# 上一次的网络计数，同上；换网卡时整条基线作废。
_net_last: dict[str, tuple] = {}

# Windows 的 IF_OPER_STATUS_UP / IF_TYPE_SOFTWARE_LOOPBACK（ipifcons.h）。
_IF_OPER_STATUS_UP = 1
_IF_TYPE_SOFTWARE_LOOPBACK = 24

# nvidia-smi 是「尽力采集」：找不到命令就放弃，超时两秒不再等。
_NVIDIA_SMI_QUERY = [
    "--query-gpu=name,utilization.gpu,memory.used,memory.total",
    "--format=csv,noheader,nounits",
]
_NVIDIA_SMI_TIMEOUT_S = 2.0

# Linux 的 GPU 计数入口；做成参数是为了单测能塞一棵假 sysfs 树。
_DRM_ROOT = Path("/sys/class/drm")

# NVML：ctypes 直调 libnvidia-ml。`nvidia-smi` 把 MIG 实例的显存记在父卡上，
# 只有 NVML 能按实例拿到 `used/total`（实例级利用率驱动仍不支持）。
_NVML_LIBS = (
    "libnvidia-ml.so.1",
    "libnvidia-ml.so",
    "nvml.dll",
    r"C:\Windows\System32\nvml.dll",
    r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll",
)
_MAX_MIG_INSTANCES = 8

# GPU 利用率的滚动窗口：nvidia-smi 报的是「过去约 1 秒」的瞬时值（空闲时就是 0）；
# 页面每 5 秒才拉一次 /api/resource，短请求很容易落在两次采样之间，看起来像
# 「明明显存占着、利用率永远是 0%」。后台每秒采一次、保留近 N 秒窗口，对外同时
# 给瞬时值（util_percent）与窗口内最高值（util_recent_max）。
_GPU_UTIL_WINDOW_S = 10.0
_GPU_UTIL_SAMPLE_S = 1.0
# 样本列表 (monotonic 秒, 利用率%)；由 `_gpu_util_lock` 保护。
_gpu_util_samples: list[tuple[float, float]] = []
_gpu_util_lock = threading.Lock()
_gpu_util_state: dict[str, object] = {"started": False, "stop": None}


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


class _NvmlUtilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMigMode(ctypes.Structure):
    _fields_ = [("current", ctypes.c_uint), ("pending", ctypes.c_uint)]


# NVML 只加载一次：不可用时也别每轮采样都重试 dlopen。
_nvml_cache: dict[str, object] = {"lib": None, "loaded": False}


def snapshot(repo_root: Path) -> dict:
    """一次完整采集；任何一项失败都退化为 `None`，不抛出。

    各字段的平台口径见模块 docstring：`cpu` / `mem` / `disk` 三平台都有；`net` 只有
    Windows（iphlpapi）与 Linux（/proc/net/dev）采得到，且**首次采样速率是 `None`**；
    `gpu` 只在这台机器能读到 `nvidia-smi` 或 amdgpu 的 sysfs 计数时才有值。
    采不到就是 `None` —— 界面按「未采集」显示，不是 0。
    """
    return {
        "cpu": _safe(_cpu),
        "mem": _safe(_mem),
        "disk": _safe(lambda: _disk(repo_root)),
        "gpu": _safe(_gpu),
        "net": _safe(_net),
    }


def _safe(fn):
    try:
        return fn()
    except Exception:  # 采集失败不该让上报线程挂掉
        return None


def _now() -> float:
    """单独一层是为了单测能换时钟：不 sleep 也能验速率。"""
    return time.monotonic()


# ------------------------------------------------------------------ CPU


def _cpu() -> dict:
    data: dict = {"cores": os.cpu_count() or 0}
    # 逻辑线程数（os.cpu_count）在开超线程时是物理核的 2 倍；Linux 另给物理核数，
    # 界面才能写成「20 核 40 线程」而不是把 40 线程说成 40 核。
    if sys.platform != "win32":
        physical = _safe(_unix_physical_cores)
        if physical:
            data["physical_cores"] = physical
    usage = _cpu_usage()
    if usage is not None:
        data["usage_percent"] = usage
    return data


def _unix_physical_cores() -> int | None:
    """物理核数：Linux `/proc/cpuinfo` 里不同的 (physical id, core id) 组合数。

    `os.cpu_count()` 是逻辑线程数（超线程开启时是物理核的 2 倍）；
    取不到（非 x86 / 字段缺失）返回 `None`，界面回退成只写线程数。
    """
    text = _read_text("/proc/cpuinfo")
    if not text:
        return None
    cores: set[tuple[str, str]] = set()
    physical_id = core_id = ""
    for line in text.splitlines() + [""]:
        if not line.strip():
            if physical_id and core_id:
                cores.add((physical_id, core_id))
            physical_id = core_id = ""
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key = key.strip()
        if key == "physical id":
            physical_id = value.strip()
        elif key == "core id":
            core_id = value.strip()
    return len(cores) or None


def _cpu_usage() -> float | None:
    try:
        if sys.platform == "win32":
            idle, total = _windows_cpu_times()
        else:
            idle, total = _unix_cpu_times()
    except Exception:
        return None
    if not total:
        return None
    last = _cpu_last.get("snapshot")
    _cpu_last["snapshot"] = (idle, total)
    if last is None:
        return None  # 首次无法算增量
    idle_delta = idle - last[0]
    total_delta = total - last[1]
    if total_delta <= 0:
        return None
    return round(max(0.0, min(100.0, 100.0 * (1.0 - idle_delta / total_delta))), 1)


def _windows_cpu_times() -> tuple[float, float]:
    idle = ctypes.c_ulonglong()
    kernel = ctypes.c_ulonglong()
    user = ctypes.c_ulonglong()
    if not ctypes.windll.kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    ):
        raise OSError("GetSystemTimes 失败")
    # kernel 含 idle，所以总时间 = kernel + user。
    return float(idle.value), float(kernel.value + user.value)


def _unix_cpu_times() -> tuple[float, float]:
    with open("/proc/stat", encoding="utf-8") as handle:
        fields = handle.readline().split()
    values = [int(item) for item in fields[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)  # idle + iowait
    return float(idle), float(sum(values))


# ------------------------------------------------------------------ 内存


def _mem() -> dict | None:
    if sys.platform == "win32":
        return _windows_mem()
    return _unix_mem()


def _windows_mem() -> dict | None:
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        return None
    total = int(stat.ullTotalPhys)
    avail = int(stat.ullAvailPhys)
    return {
        "total_mb": round(total / 1048576),
        "avail_mb": round(avail / 1048576),
        "used_percent": int(stat.dwMemoryLoad),
    }


def _unix_mem() -> dict | None:
    values: dict[str, int] = {}
    with open("/proc/meminfo", encoding="utf-8") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            fields = rest.split()
            if fields:
                values[key] = int(fields[0])  # kB
    total = values.get("MemTotal")
    avail = values.get("MemAvailable", values.get("MemFree"))
    if not total or avail is None:
        return None
    return {
        "total_mb": round(total / 1024),
        "avail_mb": round(avail / 1024),
        "used_percent": round(100.0 * (total - avail) / total),
    }


# ------------------------------------------------------------------ 磁盘


def _disk(path: Path) -> dict | None:
    """清单所在盘为「主分区」，另附全部分区与读写速率。

    三层结构，老界面只认第一层，所以向后兼容：
      - 主分区：`total_gb` / `used_gb` / `used_percent` + `mount`（清单所在挂载点）
      - `partitions`：本机各真实分区的用量（Linux 读 /proc/mounts，Windows 遍历盘符）；
        拿不到就省略这一项，前端按「只有主分区」降级
      - `io`：两次采样算出的读写速率（MB/s）；首次采样与 Windows 为 `None`
    """
    target = Path(path)
    while not target.exists() and target.parent != target:
        target = target.parent
    usage = shutil.disk_usage(str(target))
    data = {
        "total_gb": round(usage.total / 1073741824, 1),
        "used_gb": round(usage.used / 1073741824, 1),
        "used_percent": round(100.0 * usage.used / usage.total) if usage.total else 0,
        "mount": _mount_of(target),
    }
    partitions = _safe(_collect_partitions)
    if partitions:
        rows, total = partitions
        data["partitions"] = _ensure_mount(rows, data["mount"], usage)
        # 截断会让「另有 N 个分区」失真，把真实总数一起报出去。
        data["partitions_total"] = total
    io = _safe(_disk_io)
    if io is not None:
        data["io"] = io
    return data


def _ensure_mount(rows: list[dict], mount: str, usage) -> list[dict]:
    """截断按容量降序，主分区可能被挤出；它必须在列表里，否则合计会漏掉它。"""
    if any(row.get("mount") == mount for row in rows):
        return rows
    main = _partition_row(mount, usage)
    trimmed = rows[: _MAX_PARTITIONS - 1]
    return sorted([main, *trimmed], key=lambda item: -(item["total_gb"] or 0))


#: 心跳里分区行的硬上限：只作防御（挂载表异常时别把 payload 撑爆），
#: 正常机器有多少就报多少 —— 界面按上报内容全量展示，不做「另有 N 个」截断。
_MAX_PARTITIONS = 64
#: 已用百分比到这里就算「快满」：截断时优先保留，否则最该报警的分区会被能力排序挤掉
_HOT_PERCENT = 90
#: 虚拟块设备不计入读写速率：loop/zram 会把同一份 IO 重复记账
_SKIP_BLOCK_PREFIXES = ("loop", "ram", "zram", "sr")
#: 上一次的整盘累计读写字节，用于算增量
_disk_io_last: dict[str, tuple] = {}

#: 速率采样最小窗口（秒）。页面 5 秒轮询 + 上报线程 + 手动刷新会让相邻两次采样挨得很近，
#: 0.1 秒的窗口会把一次突发放大成尖峰；窗口不足时沿用上一次速率，且不移动基线。
_RATE_MIN_WINDOW_S = 2.0


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _mount_of(target: Path) -> str:
    """target 所属挂载点；Linux 取最长匹配，Windows 取盘符。"""
    resolved = str(target.resolve())
    if sys.platform == "win32":
        return resolved[:2].upper() + "\\"
    for mount, _device in _mount_points():
        if resolved == mount or resolved.startswith(mount.rstrip("/") + "/"):
            return mount
    return "/"


def _mount_points() -> list[tuple[str, str]]:
    """(挂载点, 设备) 列表，按挂载点长度降序，便于最长匹配。"""
    if sys.platform == "win32":
        rows: list[tuple[str, str]] = [(f"{letter}:\\", f"{letter}:") for letter in _windows_drives()]
    else:
        rows = _parse_proc_mounts(_read_text("/proc/mounts"))
    return sorted(rows, key=lambda item: -len(item[0]))


def _parse_proc_mounts(text: str) -> list[tuple[str, str]]:
    """`/proc/mounts` → (挂载点, 设备)，只保留真实块设备，去重。

    tmpfs / proc / overlay 这些没有独立容量，收进来只会让「分区」列表变成噪音；
    snap 的 squashfs 走 `/dev/loop*` 也一样 —— 它们是只读镜像，不是分区。
    """
    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        device, mount = fields[0], fields[1].replace("\\040", " ")
        if not device.startswith("/dev/") or device.startswith(("/dev/loop", "/dev/ram")):
            continue
        if mount in seen:
            continue
        seen.add(mount)
        rows.append((mount, device))
    return rows


def _windows_drives() -> list[str]:
    """有卷的盘符（`GetLogicalDrives` 位图）。"""
    bitmask = ctypes.windll.kernel32.GetLogicalDrives()
    return [chr(ord("A") + index) for index in range(26) if bitmask & (1 << index)]


def _partitions() -> list[dict] | None:
    """兼容旧调用：只要截断后的行。"""
    result = _collect_partitions()
    return None if result is None else result[0]


def _rank_partitions(rows: list[dict]) -> list[dict]:
    """排序：快满的优先，其余按容量降序。

    截断取前 N 个时，容量最小但已用 95% 的分区如果按容量排会被挤掉 —— 而它恰恰是
    最该出现在界面上、最该触发告警的那个。
    """
    rows.sort(
        key=lambda item: (
            1 if (item["used_percent"] or 0) >= _HOT_PERCENT else 0,
            item["total_gb"] or 0,
        ),
        reverse=True,
    )
    return rows


def _collect_partitions() -> tuple[list[dict], int] | None:
    """本机各真实分区的用量（截断后）与真实总数；一个都拿不到返回 `None`。

    截断时**快满的分区优先**：超过上限的机器上，容量最小但已用 95% 的分区如果被
    容量排序挤出列表，界面既看不到它、也不会告警 —— 而那恰恰是最该报警的。
    """
    rows: list[dict] = []
    if sys.platform == "win32":
        for letter in _windows_drives():
            root = f"{letter}:\\"
            try:
                usage = shutil.disk_usage(root)
            except OSError:
                continue
            if usage.total:
                rows.append(_partition_row(root, usage))
    else:
        for mount, device in _parse_proc_mounts(_read_text("/proc/mounts")):
            try:
                usage = shutil.disk_usage(mount)
            except OSError:
                continue
            if not usage.total:
                continue
            row = _partition_row(mount, usage)
            row["device"] = device
            rows.append(row)
    if not rows:
        return None
    return _rank_partitions(rows)[:_MAX_PARTITIONS], len(rows)


def _partition_row(mount: str, usage) -> dict:
    return {
        "mount": mount,
        "total_gb": round(usage.total / 1073741824, 1),
        "used_gb": round(usage.used / 1073741824, 1),
        "used_percent": round(100.0 * usage.used / usage.total) if usage.total else 0,
    }


def _disk_io() -> dict | None:
    """整盘读写速率（MB/s）。Windows 走 PDH 性能计数器，其它平台读 /proc/diskstats。"""
    if sys.platform == "win32":
        return _windows_disk_io()
    return _disk_rate(_unix_disk_counters())


#: PDH 计数器本身就是「每秒字节」，不需要算差值；但首次 collect 没有参照区间。
_PDH_FMT_DOUBLE = 0x00000200
#: `PDH_FMT_COUNTERVALUE.CStatus` 的「值有效」（pdhmsg.h）。
_PDH_CSTATUS_VALID_DATA = 0x00000000
#: 每个进程只开一份查询：重复开会各自维护基线，速率会互相干扰。
_pdh_state: dict = {}
_pdh_lock = threading.Lock()


class _PdhCounterValue(ctypes.Structure):
    """`PDH_FMT_COUNTERVALUE`：DWORD 状态 + double 值（对齐后 16 字节）。"""

    _fields_ = [("CStatus", ctypes.c_uint32), ("doubleValue", ctypes.c_double)]


def _windows_disk_io() -> dict | None:
    """`\\PhysicalDisk(_Total)\\Disk {Read,Write} Bytes/sec`。

    为什么用 PDH 而不是 `IOCTL_DISK_PERFORMANCE`：后者要打开 `\\\\.\\PhysicalDrive0`，
    普通用户拿不到；PDH 计数器不需要提权。`PdhAddEnglishCounterW` 让中文 Windows
    也能按英文计数器名找到它。

    首次调用只建基线（速率给 `None`，不拿 0 冒充「没有 IO」），之后每次 collect
    返回「自上次 collect 以来的平均速率」。
    """
    with _pdh_lock:
        if not _pdh_open():
            return None
        pdh = _pdh_state["pdh"]
        if pdh.PdhCollectQueryData(_pdh_state["query"]) != 0:
            return None
        now = _now()
        last = _pdh_state.get("last")
        _pdh_state["last"] = now
        baseline = {"read_mbps": None, "write_mbps": None, "window_s": 0.0}
        if last is None:
            return baseline
        elapsed = now - last
        if elapsed <= 0:
            return baseline
        read_bps = _pdh_value(_pdh_state["read"])
        write_bps = _pdh_value(_pdh_state["write"])
        if read_bps is None or write_bps is None:
            return baseline
        return {
            "read_mbps": round(read_bps / 1048576.0, 3),
            "write_mbps": round(write_bps / 1048576.0, 3),
            "window_s": round(elapsed, 1),
        }


def _pdh_open() -> bool:
    """打开查询并绑定两个计数器；失败只试一次，之后直接返回 False。"""
    if _pdh_state.get("failed"):
        return False
    if _pdh_state.get("query"):
        return True
    try:
        pdh = ctypes.WinDLL("pdh.dll", use_last_error=True)
        pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
        pdh.PdhOpenQueryW.restype = ctypes.c_long
        pdh.PdhAddEnglishCounterW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        pdh.PdhAddEnglishCounterW.restype = ctypes.c_long
        pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
        pdh.PdhCollectQueryData.restype = ctypes.c_long
        pdh.PdhGetFormattedCounterValue.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(_PdhCounterValue),
        ]
        pdh.PdhGetFormattedCounterValue.restype = ctypes.c_long

        query = ctypes.c_void_p()
        if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
            raise OSError("PdhOpenQueryW 失败")
        counters = {}
        for key, path in (
            ("read", r"\PhysicalDisk(_Total)\Disk Read Bytes/sec"),
            ("write", r"\PhysicalDisk(_Total)\Disk Write Bytes/sec"),
        ):
            handle = ctypes.c_void_p()
            if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(handle)) != 0:
                raise OSError(f"绑定计数器失败：{path}")
            counters[key] = handle
    except (OSError, AttributeError) as exc:
        logger.info("Windows 磁盘计数器不可用：%s", exc)
        _pdh_state["failed"] = True
        return False
    _pdh_state.update({"pdh": pdh, "query": query, **counters})
    return True


def _pdh_value(handle) -> float | None:
    """取一个计数器的双精度值（字节/秒）；状态无效或负数都返回 `None`。"""
    value = _PdhCounterValue()
    status = ctypes.c_uint32(0)
    rc = _pdh_state["pdh"].PdhGetFormattedCounterValue(
        handle, _PDH_FMT_DOUBLE, ctypes.byref(status), ctypes.byref(value)
    )
    if rc != 0 or value.CStatus != _PDH_CSTATUS_VALID_DATA:
        return None
    if value.doubleValue < 0:
        return None
    return value.doubleValue


def _disk_rate(counters: tuple[int, int] | None) -> dict | None:
    """两次采样的差值 ÷ 间隔；首次与计数器倒退只记基线，速率给 `None`。

    相邻采样间隔小于 `_RATE_MIN_WINDOW_S`（多客户端轮询/手动刷新）时沿用上一次速率，
    且不移动基线，等下一次在足够长的区间上重算。
    """
    if counters is None:
        return None
    read_bytes, write_bytes = counters
    now = _now()
    last = _disk_io_last.get("sample")
    baseline = {"read_mbps": None, "write_mbps": None, "window_s": 0.0}
    if last is not None:
        prev_elapsed = now - last[2]
        if 0 < prev_elapsed < _RATE_MIN_WINDOW_S:
            cached = _disk_io_last.get("rate")
            if cached is not None:
                return dict(cached)
            # 还没有足够长的基线窗口（首采后 0.1 秒又来一次）：仍按空基线返回，
            # 且不移动基线，避免把瞬时抖动算成一个假的短窗口尖峰。
            return baseline
    _disk_io_last["sample"] = (read_bytes, write_bytes, now)
    if last is None:
        _disk_io_last.pop("rate", None)
        return baseline
    elapsed = now - last[2]
    if elapsed <= 0:
        return baseline
    delta_read = read_bytes - last[0]
    delta_write = write_bytes - last[1]
    if delta_read < 0 or delta_write < 0:
        _disk_io_last.pop("rate", None)
        return baseline
    rate = {
        "read_mbps": round(delta_read / 1048576.0 / elapsed, 3),
        "write_mbps": round(delta_write / 1048576.0 / elapsed, 3),
        "window_s": round(elapsed, 1),
    }
    _disk_io_last["rate"] = rate
    return dict(rate)


def _unix_disk_counters() -> tuple[int, int] | None:
    """整盘累计读写字节：`/proc/diskstats` × 512 B/扇区。"""
    names = _whole_disk_names()
    if not names:
        return None
    return _parse_diskstats(_read_text("/proc/diskstats"), names)


def _whole_disk_names() -> set[str]:
    try:
        return {
            name
            for name in os.listdir("/sys/block")
            if not name.startswith(_SKIP_BLOCK_PREFIXES)
        }
    except OSError:
        return set()


def _parse_diskstats(text: str, names: set[str]) -> tuple[int, int] | None:
    """只统计 `names`（整盘）；分区行与它们无关，跳过就不会重复计数。"""
    read_bytes = 0
    write_bytes = 0
    found = False
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 10 or fields[2] not in names:
            continue
        try:
            read_bytes += int(fields[5]) * 512
            write_bytes += int(fields[9]) * 512
        except ValueError:
            continue
        found = True
    return (read_bytes, write_bytes) if found else None


# ------------------------------------------------------------------ 网络


def _net() -> dict | None:
    """主用网卡的收发速率（MB/s）。

    只有一块网卡时它就是全部；多网卡时只报用得最多的那块，见 `_pick_primary`。
    首次采样只记基线：`rx_mbps` / `tx_mbps` 给 `None`，不拿 0 冒充「没有流量」。
    """
    entries = _net_counters()
    primary = _pick_primary(entries)
    if primary is None:
        return None
    rate = _net_rate(primary["iface"], primary["rx"], primary["tx"])
    return {
        "iface": primary["iface"],
        # 出站 IPv4：运维要能一眼对上是哪台机器，不用去翻清单或交换机。
        "ip": _local_ip(),
        "rx_mbps": rate["rx_mbps"],
        "tx_mbps": rate["tx_mbps"],
        "window_s": rate["window_s"],
        # 累计量给出来是为了能判断这块网卡是刚起来还是跑了很久（速率单看会误判）。
        "rx_mb": round(primary["rx"] / 1048576, 1),
        "tx_mb": round(primary["tx"] / 1048576, 1),
    }


def _local_ip() -> str:
    """主用网卡的出站 IPv4。

    UDP `connect` 只做路由选择、不真的发包；对端用 TEST-NET-1（保留地址），
    没有外网也能拿到内网地址。全失败时退回主机名解析，再失败给空串。
    """
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("192.0.2.1", 9))
        return sock.getsockname()[0]
    except OSError:
        pass
    finally:
        if sock is not None:
            sock.close()
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return ""


def _net_counters() -> list[dict]:
    """所有网卡的累计收发字节：Windows 用 GetIfTable2，其它平台读 /proc/net/dev。"""
    if sys.platform == "win32":
        return _windows_net_counters()
    return _unix_net_counters()


def _pick_primary(entries: list[dict]) -> dict | None:
    """主用网卡 = 已连上、非环回、累计收发字节最多的一块。

    为什么不把全部网卡加起来：Windows 的 NDIS 轻量筛选器会为同一块物理网卡再挂几条
    「-WFP / -QoS / -VirtualBox NDIS-0000」的虚拟实例，计数器与母卡一模一样，加起来
    等于把同一份流量重复记账。同等量级时取名字最短的那条（母卡名比筛选器名短），
    免得把速率记到某个筛选器头上。
    """
    usable = [item for item in entries if item.get("usable", True) and item.get("iface")]
    if not usable:
        return None
    return min(usable, key=lambda item: (-(item["rx"] + item["tx"]), len(item["iface"])))


def _net_rate(iface: str, rx: int, tx: int) -> dict:
    """两次采样的差值 ÷ 间隔。首次或换了网卡只记基线，速率给 `None`。

    与 `_disk_rate` 同一条最小窗口规则：间隔 < `_RATE_MIN_WINDOW_S` 时沿用上一次速率。
    """
    first = {"rx_mbps": None, "tx_mbps": None, "window_s": 0.0}
    now = _now()
    last = _net_last.get("sample")
    if last is not None and last[0] == iface:
        prev_elapsed = now - last[3]
        if 0 < prev_elapsed < _RATE_MIN_WINDOW_S:
            cached = _net_last.get("rate")
            if cached is not None:
                return dict(cached)
            # 与 _disk_rate 同口径：没有上一次速率可沿用时不移动基线。
            return first
    _net_last["sample"] = (iface, rx, tx, now)
    if last is None or last[0] != iface:
        _net_last.pop("rate", None)
        return first
    elapsed = now - last[3]
    if elapsed <= 0:
        return first
    delta_rx = rx - last[1]
    delta_tx = tx - last[2]
    # 计数器本该只增不减；真出现倒退（驱动重装、32 位老接口回绕）就当基线重来，
    # 不能算出负速率，也不能报一个假的 0。
    if delta_rx < 0 or delta_tx < 0:
        _net_last.pop("rate", None)
        return first
    rate = {
        "rx_mbps": round(delta_rx / 1048576.0 / elapsed, 3),
        "tx_mbps": round(delta_tx / 1048576.0 / elapsed, 3),
        "window_s": round(elapsed, 1),
    }
    _net_last["rate"] = rate
    return dict(rate)


def _windows_net_counters() -> list[dict]:
    """`GetIfTable2` 的累计收发字节。

    结构体按文档字段顺序定义，**末尾那 8 字节填充是必须的**：实测
    `sizeof(MIB_IF_ROW2)` 是 1352 而不是按字段算出来的 1344，少了它从第二行起全部
    错位（表现为厂商名变乱码、计数器变成天文数字）。1352 也已用一次真实枚举验证过：
    53 条网卡的名字、MTU、操作状态全部合理。
    """

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class MIB_IF_ROW2(ctypes.Structure):
        _fields_ = [
            ("InterfaceLuid", ctypes.c_uint64),
            ("InterfaceIndex", ctypes.c_uint32),
            ("InterfaceGuid", GUID),
            # IF_MAX_STRING_SIZE + 1 = 257 个 WCHAR
            ("Alias", ctypes.c_wchar * 257),
            ("Description", ctypes.c_wchar * 257),
            ("PhysicalAddressLength", ctypes.c_uint32),
            ("PhysicalAddress", ctypes.c_ubyte * 32),
            ("PermanentPhysicalAddress", ctypes.c_ubyte * 32),
            ("Mtu", ctypes.c_uint32),
            ("Type", ctypes.c_uint32),
            ("TunnelType", ctypes.c_uint32),
            ("MediaType", ctypes.c_uint32),
            ("PhysicalMediumType", ctypes.c_uint32),
            ("AccessType", ctypes.c_uint32),
            ("DirectionType", ctypes.c_uint32),
            # 8 个 BOOLEAN 位域合成 1 字节，只看操作状态就够了，不拆位
            ("InterfaceAndOperStatusFlags", ctypes.c_ubyte),
            ("OperStatus", ctypes.c_uint32),
            ("AdminStatus", ctypes.c_uint32),
            ("MediaConnectState", ctypes.c_uint32),
            ("NetworkGuid", GUID),
            ("CompartmentId", ctypes.c_uint32),
            ("TransmitLinkSpeed", ctypes.c_uint64),
            ("ReceiveLinkSpeed", ctypes.c_uint64),
            ("InOctets", ctypes.c_uint64),
            ("OutOctets", ctypes.c_uint64),
            ("InUcastPkts", ctypes.c_uint64),
            ("InNUcastPkts", ctypes.c_uint64),
            ("InDiscards", ctypes.c_uint64),
            ("InErrors", ctypes.c_uint64),
            ("InUnknownProtos", ctypes.c_uint64),
            ("InUcastOctets", ctypes.c_uint64),
            ("InMulticastOctets", ctypes.c_uint64),
            ("InBroadcastOctets", ctypes.c_uint64),
            ("OutUcastOctets", ctypes.c_uint64),
            ("OutMulticastOctets", ctypes.c_uint64),
            ("OutBroadcastOctets", ctypes.c_uint64),
            ("OutUcastPkts", ctypes.c_uint64),
            ("OutNUcastPkts", ctypes.c_uint64),
            ("OutDiscards", ctypes.c_uint64),
            ("OutErrors", ctypes.c_uint64),
            ("TailPadding", ctypes.c_uint64),
        ]

    iphlpapi = ctypes.WinDLL("iphlpapi")
    iphlpapi.GetIfTable2.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    iphlpapi.GetIfTable2.restype = ctypes.c_uint32
    iphlpapi.FreeMibTable.argtypes = [ctypes.c_void_p]
    iphlpapi.FreeMibTable.restype = None

    table = ctypes.c_void_p()
    if iphlpapi.GetIfTable2(ctypes.byref(table)) != 0 or not table.value:
        raise OSError("GetIfTable2 失败")
    try:
        count = ctypes.c_uint32.from_address(table.value).value
        # 头部只有 NumEntries 一个字段，但行按 8 字节对齐，所以表体从偏移 8 开始。
        rows = (MIB_IF_ROW2 * count).from_address(table.value + 8)
        return [
            {
                "iface": row.Alias,
                "rx": int(row.InOctets),
                "tx": int(row.OutOctets),
                "usable": row.OperStatus == _IF_OPER_STATUS_UP
                and row.Type != _IF_TYPE_SOFTWARE_LOOPBACK,
            }
            for row in rows
        ]
    finally:
        iphlpapi.FreeMibTable(table)


def _unix_net_counters() -> list[dict]:
    with open("/proc/net/dev", encoding="utf-8") as handle:
        return _parse_proc_net_dev(handle.read())


def _parse_proc_net_dev(text: str) -> list[dict]:
    """`/proc/net/dev` → 网卡计数。

    前两行是表头；之后每行 `iface: 收字节 收包 ... 发字节 ...`，冒号后第 1 段是收字节、
    第 9 段是发字节。字段数不足的行（内核新加格式或半行）直接跳过，不猜。
    """
    entries: list[dict] = []
    for line in text.splitlines():
        name, sep, rest = line.partition(":")
        if not sep:
            continue
        fields = rest.split()
        if len(fields) < 16:
            continue
        try:
            rx, tx = int(fields[0]), int(fields[8])
        except ValueError:
            continue
        iface = name.strip()
        entries.append({"iface": iface, "rx": rx, "tx": tx, "usable": iface != "lo"})
    return entries


# ------------------------------------------------------------------ GPU


def start_gpu_util_sampler() -> None:
    """启动后台 GPU 利用率采样线程（有 nvidia-smi 的机器；其它情况安静跳过）。

    为什么要有后台线程：`utilization.gpu` 是「过去约 1 秒有没有 kernel 在跑」的瞬时值，
    模型加载后空闲时就是 0%；而 /api/resource 是页面 5 秒拉一次，一次几百毫秒到几秒的
    请求很容易落在两次采样之间。后台每秒采一次、保留近 10 秒窗口，界面就能同时给出
    「此刻」与「近 10 秒最高」，把「显存常驻 ≠ 正在计算」和「刚刚用过一次」区分开。
    """
    if not shutil.which("nvidia-smi"):
        return
    with _gpu_util_lock:
        if _gpu_util_state["started"]:
            return
        stop = threading.Event()
        _gpu_util_state["started"] = True
        _gpu_util_state["stop"] = stop
    threading.Thread(
        target=_gpu_util_loop, args=(stop,), name="apphub-gpu-util", daemon=True
    ).start()


def stop_gpu_util_sampler() -> None:
    """停掉后台 GPU 利用率采样线程；幂等（未启动时调用也不抛错）。"""
    with _gpu_util_lock:
        stop = _gpu_util_state.get("stop")
        if isinstance(stop, threading.Event):
            stop.set()
        _gpu_util_state["started"] = False
        _gpu_util_state["stop"] = None


def _gpu_util_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            _record_gpu_util(_query_nvidia_smi_util())
        except Exception:  # noqa: BLE001 - 后台采样失败不能把线程打死
            logger.debug("GPU 利用率后台采样失败", exc_info=True)
        stop.wait(_GPU_UTIL_SAMPLE_S)


def _query_nvidia_smi_util() -> float | None:
    """只查利用率的轻量 nvidia-smi 调用（后台线程每秒一次用）。"""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        done = subprocess.run(
            [exe, "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_NVIDIA_SMI_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    line = next((item.strip() for item in done.stdout.splitlines() if item.strip()), "")
    return _to_float(line)


def _record_gpu_util(util: float | None) -> float | None:
    """记一条利用率样本，返回近 _GPU_UTIL_WINDOW_S 秒内的最高值；没有样本给 None。"""
    now = _now()
    with _gpu_util_lock:
        if util is not None:
            _gpu_util_samples.append((now, float(util)))
        cutoff = now - _GPU_UTIL_WINDOW_S
        while _gpu_util_samples and _gpu_util_samples[0][0] < cutoff:
            _gpu_util_samples.pop(0)
        if not _gpu_util_samples:
            return None
        return max(value for _, value in _gpu_util_samples)


def _gpu() -> dict | None:
    """GPU 名称、利用率与显存；MIG 切分时附每个实例的用量。

    顺序：Linux 走 amdgpu sysfs → `nvidia-smi` 子进程；Windows 走 NVML → `nvidia-smi`。
    **Linux 不用 NVML**：驱动 595 下 `nvmlInit_v2()` 会在 apphub 主进程里打开
    `/dev/nvidia0` 并加载 `libcuda`，导致 `nvidia-smi -mig 1` 报「in use by another
    client」、`--gpu-reset` 失败——MIG 切换必须保证控制台本身不持有 GPU 句柄。
    `nvidia-smi` 子进程查完即退，拿不到 MIG 实例级显存但不影响整卡监控。
    **尽力采集，拿不到返回 `None`，不编数字。**
    """
    if sys.platform != "win32":
        gpu = _try_gpu(_gpu_sysfs, "sysfs")
        if gpu is not None:
            return gpu
        return _try_gpu(_gpu_nvidia_smi, "nvidia-smi")
    gpu = _try_gpu(_gpu_nvml, "nvml")
    if gpu is not None:
        return gpu
    return _try_gpu(_gpu_nvidia_smi, "nvidia-smi")


def _nvml():
    """加载并初始化 NVML；不可用返回 `None`（结果缓存，不反复 dlopen）。"""
    if _nvml_cache["loaded"]:
        return _nvml_cache["lib"]
    _nvml_cache["loaded"] = True
    for name in _NVML_LIBS:
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        try:
            if lib.nvmlInit_v2() != 0:
                continue
        except AttributeError:
            continue
        _nvml_cache["lib"] = lib
        break
    return _nvml_cache["lib"]


def _gpu_nvml() -> dict | None:
    """取第一块卡的利用率、显存；启用 MIG 时再逐个实例取显存。"""
    lib = _nvml()
    if lib is None:
        return None
    count = ctypes.c_uint(0)
    if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0 or count.value == 0:
        return None
    handle = ctypes.c_void_p()
    if lib.nvmlDeviceGetHandleByIndex_v2(ctypes.c_uint(0), ctypes.byref(handle)) != 0:
        return None
    name = _nvml_name(lib, handle)
    if not name:
        return None
    memory = _NvmlMemory()
    mem_ok = lib.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(memory)) == 0
    utilization = _NvmlUtilization()
    util_ok = lib.nvmlDeviceGetUtilizationRates(handle, ctypes.byref(utilization)) == 0
    mode = _NvmlMigMode()
    mig_ok = lib.nvmlDeviceGetMigMode(handle, ctypes.byref(mode)) == 0
    data = {
        "name": name,
        "util_percent": float(utilization.gpu) if util_ok else None,
        "mem_used_mb": round(memory.used / 1048576) if mem_ok else None,
        "mem_total_mb": round(memory.total / 1048576) if mem_ok else None,
        "source": "nvml",
    }
    if mig_ok and mode.current == 1:
        instances = _nvml_mig_instances(lib, handle)
        if instances:
            data["instances"] = instances
    return data


def _nvml_mig_instances(lib, parent) -> list[dict]:
    """MIG 切分后每个实例的显存用量；实例级利用率驱动不支持，给 `None`。"""
    rows: list[dict] = []
    index = 0
    while index < _MAX_MIG_INSTANCES:
        mig = ctypes.c_void_p()
        rc = lib.nvmlDeviceGetMigDeviceHandleByIndex(
            parent, ctypes.c_uint(index), ctypes.byref(mig)
        )
        if rc != 0:
            break
        memory = _NvmlMemory()
        mem_ok = lib.nvmlDeviceGetMemoryInfo(mig, ctypes.byref(memory)) == 0
        utilization = _NvmlUtilization()
        util_ok = lib.nvmlDeviceGetUtilizationRates(mig, ctypes.byref(utilization)) == 0
        rows.append(
            {
                "name": _short_mig_name(_nvml_name(lib, mig) or ""),
                "used_mb": round(memory.used / 1048576) if mem_ok else None,
                "total_mb": round(memory.total / 1048576) if mem_ok else None,
                "util_percent": float(utilization.gpu) if util_ok else None,
            }
        )
        index += 1
    return rows


def _nvml_name(lib, handle) -> str | None:
    buffer = ctypes.create_string_buffer(96)
    if lib.nvmlDeviceGetName(handle, buffer, len(buffer)) != 0:
        return None
    return buffer.value.decode("utf-8", "replace") or None


def _short_mig_name(name: str) -> str:
    """NVML 返回「NVIDIA A100-PCIE-40GB MIG 3g.20gb」，列表里只要切分型号。"""
    marker = " MIG "
    if marker in name:
        return name.rsplit(marker, 1)[1].strip()
    return name


def _try_gpu(reader, label: str) -> dict | None:
    try:
        return reader()
    except Exception as exc:  # 采集失败只记一笔，不让上报线程挂掉
        logger.debug("GPU 采集失败（%s）：%s", label, exc)
        return None


def _gpu_sysfs(root: Path | None = None) -> dict | None:
    """从 `/sys/class/drm/card*/` 读 AMD GPU 的忙率与显存。

    只有 amdgpu 这类驱动会提供 `gpu_busy_percent` 与 `mem_info_vram_*`；别的驱动
    （含 i915）没有这几个文件，那就返回 `None` 让上层去试 nvidia-smi。
    """
    base = _DRM_ROOT if root is None else Path(root)
    for card in sorted(base.glob("card[0-9]*")):
        device = card / "device"
        busy = _read_int(device / "gpu_busy_percent")
        if busy is None:
            continue
        used = _read_int(device / "mem_info_vram_used")
        total = _read_int(device / "mem_info_vram_total")
        return {
            "name": _gpu_name_from_uevent(device) or card.name,
            "util_percent": float(busy),
            "mem_used_mb": round(used / 1048576) if used is not None else None,
            "mem_total_mb": round(total / 1048576) if total is not None else None,
            "source": "sysfs",
        }
    return None


def _gpu_name_from_uevent(device: Path) -> str | None:
    """`uevent` 里没有厂商型号，只有驱动名与 PCI ID；有就拼出来，没有就算了。"""
    try:
        text = (device / "uevent").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    driver, pci_id = fields.get("DRIVER"), fields.get("PCI_ID")
    if driver and pci_id:
        return f"{driver} {pci_id}"
    return driver or None


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _gpu_nvidia_smi() -> dict | None:
    """`nvidia-smi --query-gpu=...`：找不到命令、超时、非零退出都算失败。

    成功时把这次的利用率也记进滚动窗口，并附上 `util_recent_max` / `util_window_s`
    （有窗口数据时）；直接用 `_parse_nvidia_smi` 的单测不受影响。
    """
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        done = subprocess.run(
            [exe, *_NVIDIA_SMI_QUERY],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_NVIDIA_SMI_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("nvidia-smi 调用失败：%s", exc)
        return None
    if done.returncode != 0:
        return None
    data = _parse_nvidia_smi(done.stdout)
    if data is None:
        return None
    recent_max = _record_gpu_util(data.get("util_percent"))
    if recent_max is not None:
        data["util_recent_max"] = recent_max
        data["util_window_s"] = _GPU_UTIL_WINDOW_S
    return data


def _parse_nvidia_smi(text: str) -> dict | None:
    """取第一块卡。`[N/A]` / `[Not Supported]` 一律当「没有这一项」，不当 0。"""
    for line in text.splitlines():
        fields = [item.strip() for item in line.split(",")]
        if len(fields) < 4 or not fields[0]:
            continue
        used = _to_float(fields[2])
        total = _to_float(fields[3])
        return {
            "name": fields[0],
            "util_percent": _to_float(fields[1]),
            "mem_used_mb": int(used) if used is not None else None,
            "mem_total_mb": int(total) if total is not None else None,
            "source": "nvidia-smi",
        }
    return None


def _to_float(text: str) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None
