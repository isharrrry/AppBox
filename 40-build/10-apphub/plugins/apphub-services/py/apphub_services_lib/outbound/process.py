"""进程监督：拉起子进程、落日志、按 PID 停止整棵进程树。

只做「进程」这一层，不看端口也不判断就绪 —— 那是用例层的事。

三条纪律，都是被真实故障打出来的：
1. `start()` 在锁内完成「查残留 → 校验 → spawn → 落句柄」，否则并发 start 会起两份
   进程而只有一份进句柄表，另一份成为 `stop_all()` 永远碰不到的孤儿；
2. `stop()` 返回的是「进程确实不在了」，不是「命令跑过了」。判据只看
   `popen.poll()`，不信 `taskkill`/`kill` 的返回值；
3. **「谁是我拉起的」必须落盘**（见 `_persist`）。进程表在内存里，控制台一重启就空，
   于是界面上全成了「已停止」而进程还在跑 —— 状态与实际永久错位。
"""

import json
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from apphub.application.shared.errors import CODE_SPAWN_FAILED, AppError
from apphub.application.shared.models import ModeSpec

logger = logging.getLogger("apphub.process")

# 进程树缓存的存活时间：`catalog()` 一轮里 6 个条目各查一次，全表快照不该重复扫。
_TREE_TTL_S = 1.0

_SIGNED_32 = 0xFFFFFFFF

# 认领时允许的创建时刻误差（秒）：落盘取整与系统时钟精度都会带一点点抖动。
_ADOPT_CREATED_SLACK_S = 2.0

# 日志文件名尾部的日期：`<条目>-<方式>-YYYY-MM-DD.log`。
_LOG_DATE = re.compile(r"-(\d{4}-\d{2}-\d{2})\.log$")

# 落盘的记录格式版本：将来形状变了，旧文件按版本号丢弃而不是按残缺解析。
_RUNSTATE_VERSION = 1

# 结构化启动（apphub.yaml 的应用/服务）只继承这些系统变量，其余一律不传；
# 控制台自己的令牌（APPHUB_* / DEPLOYHUB_*）即使父进程有也不会泄露给应用。
_STRUCTURED_ENV_KEYS = frozenset(
    {
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "TEMP",
        "TMP",
        "COMSPEC",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LANG",
        "LC_ALL",
        "PROGRAMDATA",
        "APPDATA",
        "LOCALAPPDATA",
        "NUMBER_OF_PROCESSORS",
        "OS",
    }
)



def _signed(code: int | None) -> int | None:
    """把 Windows 的 32 位无符号退出码转成有符号。"""
    if code is None or code <= 0x7FFFFFFF:
        return code
    return code - (_SIGNED_32 + 1)


def _decode_log(raw: bytes) -> str:
    """逐行解码日志：同一个文件里可能混着两种编码。

    控制台自己写的「启动：…」是 UTF-8，而子进程若是 Windows 上的 Python，它按系统
    代码页（GBK）写 traceback，于是路径里的中文变成「ʵ��」这种半截乱码 —— 按 UTF-8
    strict 读会抛错，按 UTF-8 replace 读会得到替换字符。逐行先试 UTF-8、失败回退
    GB18030，两种行都能还原成可读文字。
    """
    lines: list[str] = []
    for chunk in raw.splitlines():
        try:
            lines.append(chunk.decode("utf-8"))
        except UnicodeDecodeError:
            lines.append(chunk.decode("gb18030", "replace"))
    return "\n".join(lines)


@dataclass
class Child:
    """本工具拉起的一个子进程。

    `adopted=True` 的那份不是本次运行拉起的，而是重启后从磁盘记录认领回来的：
    它没有 `Popen`（那个句柄随上一个进程一起没了），只有 PID 与创建时刻。
    判活、判树、终止全部走平台接口，所以两种句柄对调用方是同一个形状。
    """

    service_id: str
    mode: str
    popen: subprocess.Popen | None
    log_path: Path
    log_file: object
    started_at: float
    adopted: bool = False
    adopted_pid: int = 0
    # 认领时记下的进程创建时刻：挡「PID 复用」的唯一凭据。
    created_at: float | None = None

    @property
    def pid(self) -> int:
        if self.popen is not None:
            return int(self.popen.pid or 0)
        return int(self.adopted_pid or 0)


class ProcessSupervisor:
    """按条目 id 管理子进程；同一时刻一个条目最多一个进程。"""

    def __init__(
        self,
        platform,
        log_dir: Path,
        work_dir: Path | None = None,
        *,
        clock=time.monotonic,
        runstate_path: Path | None = None,
    ) -> None:
        self._platform = platform
        self._log_dir = Path(log_dir)
        # 被管服务的临时目录：统一指到工程内，避免污染系统 TEMP；
        # 也规避受限环境里「系统 TEMP 对 .NET 子进程不可写」让 dotnet 构建直接崩掉。
        self._work_dir = Path(work_dir) if work_dir is not None else self._log_dir.parent / ".tmp"
        self._clock = clock
        self._children: dict[str, Child] = {}
        self._tree_cache: dict[str, tuple[float, frozenset[int]]] = {}
        self._lock = threading.RLock()
        # 「谁是我拉起的」落盘位置；None = 不落盘（单测与临时装配）。
        self._runstate_path = Path(runstate_path) if runstate_path is not None else None
        # 接续阶段还没处理完的记录。`_persist()` 会把它们一并回写，
        # 否则认领一条就全量重写一次、文件里只剩「已认领的」——中途崩一次，
        # 剩下的条目就永久失去接续（进程还在跑，界面却显示已停止）。
        self._pending_records: list[dict] = []
        # 正在停止的进程先落盘：`detach()` 一旦把它从 `_children` 摘走，
        # 若在 `terminate()` 前崩溃，重启就再也没有它的身份记录；
        # 这份 `_stopping` 就是崩溃窗口里的「待停止」凭据。
        self._stopping: dict[str, dict] = {}

    # ------------------------------------------------------------- 查询

    def child(self, service_id: str) -> Child | None:
        with self._lock:
            return self._children.get(service_id)

    def poll(self, service_id: str) -> int | None:
        """进程已退出返回退出码，仍在跑返回 None。

        Windows 上退出码是 32 位无符号拿到的（`0xE0434352` 会回 `3762504530`），
        这里统一转成有符号，日志与界面才不会出现天文数字。

        认领来的句柄没有 `Popen`：退出码无从得知（那个进程的 Popen 在上一个
        控制台进程里），活着回 `None`，不在了回 `0` 表示「已结束、码未知」。
        """
        with self._lock:
            child = self._children.get(service_id)
            if child is None:
                return None
            if child.popen is not None:
                return _signed(child.popen.poll())
            alive = self._platform.processes.is_alive(child.pid)
        return None if alive else 0


    def descendant_pids(self, service_id: str) -> set[int]:
        """该条目整棵进程树；没有句柄时返回空集。

        `_TREE_TTL_S` 内复用：一次 `catalog()` 要给 6 个条目各算一次树，
        全表快照（Toolhelp / 全量 /proc）不该重复扫。
        """
        with self._lock:
            child = self._children.get(service_id)
            if child is None:
                return set()
            cached = self._tree_cache.get(service_id)
            if cached is not None:
                cached_at, pids = cached
                if self._clock() - cached_at < _TREE_TTL_S:
                    return set(pids)
        pids = self._platform.processes.descendant_pids(child.pid)
        with self._lock:
            self._tree_cache[service_id] = (self._clock(), frozenset(pids))
        return set(pids)

    # ------------------------------------------------------------- 拉起

    def start(
        self, service_id: str, spec: ModeSpec, *, extra_env: dict[str, str] | None = None
    ) -> tuple[Child, bool]:
        """拉起进程；返回 `(句柄, 是否真的新起了一个)`。

        「已在跑」时幂等返回旧句柄且 `spawned=False` —— 上层据此决定要不要记
        「已拉起」事件与自增次数，避免看门狗对卡死的进程每轮发一条假事件。
        """
        with self._lock:
            existing = self._children.get(service_id)
            if existing is not None:
                # 认领来的句柄也可能是「还在跑的那个」：判活要走同一个口子，
                # 直接读 `existing.popen.poll()` 会对着 None 崩。
                if self._is_running(existing):
                    return existing, False
                # 上一份已自然退出：清掉残留句柄再起新的。
                self._children.pop(service_id, None)
                self._close(existing)
                self._persist()

            structured = bool(spec.executable)
            if not structured and not spec.cmd:
                raise AppError(CODE_SPAWN_FAILED, f"{service_id}: 启动方式「{spec.label}」没有命令", field="cmd")
            if not Path(spec.cwd).is_dir():
                raise AppError(
                    CODE_SPAWN_FAILED, f"{service_id}: 工作目录不存在：{spec.cwd}", field="cwd"
                )
            display = (
                " ".join([spec.executable, *spec.args]) if structured else spec.cmd
            )

            try:
                self._log_dir.mkdir(parents=True, exist_ok=True)
                log_path = self._log_dir / f"{service_id}-{spec.key}-{self._log_date()}.log"
                log_file = open(log_path, "ab")
                if log_path.stat().st_size:
                    log_file.write(f"\n===== {self._stamp()} 重新拉起：{display} =====\n".encode("utf-8"))
                else:
                    log_file.write(f"===== {self._stamp()} 启动：{display} =====\n".encode("utf-8"))
                log_file.flush()
            except OSError as exc:
                raise AppError(
                    CODE_SPAWN_FAILED, f"{service_id}: 日志文件不可写（{exc}）", field="cmd"
                ) from exc

            command = [spec.executable, *spec.args] if structured else self._platform.build_command(spec.cmd)
            try:
                self._work_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise AppError(
                    CODE_SPAWN_FAILED, f"{service_id}: 临时目录不可用（{exc}）", field="cmd"
                ) from exc
            # 结构化启动用最小环境（防令牌外泄）；手工 cmd 条目保持继承宿主环境。
            if structured or not spec.inherit_env:
                base_env = {
                    key: value
                    for key, value in os.environ.items()
                    if key.upper() in _STRUCTURED_ENV_KEYS
                }
            else:
                base_env = dict(os.environ)
            if structured:
                base_env = {
                    key: value
                    for key, value in base_env.items()
                    if not key.upper().startswith(("APPHUB_", "DEPLOYHUB_"))
                }
            # TEMP/TMP 一并交给子进程：MSBuild、pip、npm 都读它们。
            env = {
                **base_env,
                "TEMP": str(self._work_dir),
                "TMP": str(self._work_dir),
                # 子进程若是 Python，强制用 UTF-8 写 stdout/stderr。否则 Windows 上它按
                # 系统代码页（GBK）写进日志，与控制台自己写的 UTF-8 行混在一个文件里，
                # 界面按 UTF-8 读就出现「ʵ��」这种半截乱码（实测 api-server 的 traceback）。
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                **spec.env,
                **(extra_env or {}),
            }
            # NuGet 的 HTTP 缓存（含漏洞数据）默认在 %LOCALAPPDATA%\NuGet；受限环境里那
            # 个目录不可写，NU1900 会把构建直接判失败（实测 demo-console 起不来就是这个）。
            # 指到工程内可写目录；清单或环境里显式给了值就不覆盖。
            env.setdefault("NUGET_HTTP_CACHE_PATH", str(self._work_dir / "nuget-cache"))
            try:
                popen = subprocess.Popen(
                    command,
                    cwd=spec.cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    env=env,
                    **self._platform.spawn_kwargs(),
                )
            except OSError as exc:
                log_file.write(f"启动失败：{exc}\n".encode("utf-8"))
                self._close_file(log_file)
                raise AppError(
                    CODE_SPAWN_FAILED, f"{service_id}: 启动失败（{exc}）", field="cmd"
                ) from exc

            child = Child(
                service_id=service_id,
                mode=spec.key,
                popen=popen,
                log_path=log_path,
                log_file=log_file,
                # wall clock：这个值会给到 RunState.started_at，前端按 unix 秒算「多久以前」。
                started_at=time.time(),
                created_at=self._created_at_of(popen.pid),
            )
            self._children[service_id] = child
            self._persist()
            return child, True

    def adopt(self, record: dict) -> Child | None:
        """按一条落盘记录认领进程；**验不过就返回 None**，绝不硬认。

        「PID 还活着」远不足以证明是同一个进程：那个进程可能早退出了，PID 被系统
        分给了别人。认错的后果是双向的——界面上对着一个不相干的进程显示「运行中」，
        点「停止」还会把别人的服务杀掉。所以要验创建时刻。

        验不过只返回 None，不抛异常：一条记录认不回来不该影响其余条目。
        """
        service_id = str(record.get("service_id") or "")
        mode = str(record.get("mode") or "")
        expected = record.get("created_at")
        try:
            pid = int(record.get("pid") or 0)
            expected_at = float(expected) if expected is not None else None
        except (TypeError, ValueError):
            return None
        if not service_id or not mode or pid <= 0 or expected_at is None:
            return None

        processes = self._platform.processes
        try:
            if not processes.is_alive(pid):
                return None
            actual_at = self._created_at_of(pid)
        except Exception:  # 平台读不到就当作「证明不了」，宁可不认
            return None
        if actual_at is None:
            return None
        if abs(actual_at - expected_at) > _ADOPT_CREATED_SLACK_S:
            return None

        try:
            started_at = float(record.get("started_at") or expected_at)
        except (TypeError, ValueError):
            started_at = expected_at

        with self._lock:
            existing = self._children.get(service_id)
            if existing is not None:
                return existing
            child = Child(
                service_id=service_id,
                mode=mode,
                popen=None,
                log_path=self._latest_log_path(service_id),
                log_file=None,
                started_at=started_at,
                adopted=True,
                adopted_pid=pid,
                created_at=expected_at,
            )
            self._children[service_id] = child
            # 认领成功就该从「待处理」里消账：它已在 `_children` 里，
            # 再留在 pending 会被 `_persist()` 写成重复条目。
            self._pending_records = [
                item for item in self._pending_records if str(item.get("service_id") or "") != service_id
            ]
            self._persist()
            return child

    def begin_recover(self, records: list[dict]) -> None:
        """进入「接续」阶段：这批记录在逐个处理完之前，任何一次落盘都要带上它们。"""
        with self._lock:
            self._pending_records = list(records)

    def end_recover(self) -> None:
        """退出接续阶段：认领成功的已消账，认领失败的不会回来，这里落一次收尾。

        这样写出去的就是「真正还在跑的那部分」，死记录被顺带清掉。
        """
        with self._lock:
            self._pending_records = []
            self._persist()

    def load_runstate(self) -> list[dict]:
        """读回上次落盘的受管进程。

        文件不存在、不是 JSON、版本对不上，一律当空表：**补记失败不能变成起不来**。
        认领的判定在用例层，这里只负责把记录原样交出去。
        """
        if self._runstate_path is None:
            return []
        try:
            raw = json.loads(self._runstate_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, dict) or raw.get("version") != _RUNSTATE_VERSION:
            return []
        items = raw.get("services")
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]

    def _record_of(self, child: Child) -> dict | None:
        """把句柄整理成一条可落盘、可被 `adopt()` 验证的记录；拿不到创建时刻返回 None。"""
        pid = child.pid
        created = child.created_at
        if created is None:
            created = self._created_at_of(pid)
        if pid <= 0 or created is None:
            return None
        return {
            "service_id": child.service_id,
            "mode": child.mode,
            "pid": pid,
            "created_at": round(float(created), 3),
            "started_at": round(float(child.started_at), 3),
        }

    def _persist(self) -> bool:
        """把「哪个条目的哪个 PID 是我拉起的」记到磁盘，供重启后接续。

        为什么非得落盘：进程表在内存里，控制台一重启就空，于是界面把还在跑的
        进程统统显示成「已停止」——用户只能去任务管理器里才发现它们都在。
        只记**能验证的**那部分：拿不到进程创建时刻的条目不写，
        因为那种记录重启后无法排除 PID 复用，宁可不认也不能认错。
        """
        if self._runstate_path is None:
            return True
        # 用 dict 按 service_id 合并：`_stopping` 必须覆盖同 id 的普通运行记录。
        # 之前先写 `_children` 再「若不在 recorded 才写 _stopping」，导致 `begin_stop`
        # 在 detach 之前落盘的记录没有 `stopping` 标记——那段窗口里崩溃，重启会把
        # 已请求停止的进程当普通运行态接续，而不是完成停止。
        items_by_id: dict[str, dict] = {}
        for service_id, child in list(self._children.items()):
            record = self._record_of(child)
            if record is None:
                continue
            items_by_id[service_id] = record
        # 停止流程中断窗口里的待停止记录：重启后仍要能认出进程身份并完成停止，
        # 绝不能因为它已从 `_children` 摘走就当「没有在跑」。
        for service_id, record in list(self._stopping.items()):
            items_by_id[service_id] = {**record, "stopping": True}
        # 接续阶段还没认领的那些原样带上：少了它们，一次中途失败就等于把
        # 剩余条目永久踢出接续名单（进程仍在跑，界面却显示「已停止」）。
        for record in self._pending_records:
            service_id = str(record.get("service_id") or "")
            if service_id and service_id not in items_by_id:
                items_by_id[service_id] = record
        items = list(items_by_id.values())
        payload = {"version": _RUNSTATE_VERSION, "services": items}
        try:
            self._runstate_path.parent.mkdir(parents=True, exist_ok=True)
            staging = self._runstate_path.with_name(self._runstate_path.name + ".tmp")
            staging.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            # 先写临时文件再 replace：中途崩溃不会留下半截 JSON 把下次启动的接续带坏。
            staging.replace(self._runstate_path)
            return True
        except OSError as exc:
            logger.warning("运行态落盘失败（不影响起停）：%s", exc)
            return False

    def _created_at_of(self, pid: int) -> float | None:
        """进程创建时刻；平台读不到就是 None（该条目不会被写入运行态）。"""
        try:
            return self._platform.processes.start_time_of(pid)
        except Exception:  # 平台实现缺这个能力时按「读不到」处理
            return None

    def _latest_log_path(self, service_id: str) -> Path:
        """该条目已有日志里最新的那份；一份都没有就给一个占位路径（不创建文件）。"""
        found = list(self._log_dir.glob(f"{service_id}-*.log"))
        if found:
            return max(found, key=self._log_rank)
        return self._log_dir / f"{service_id}-adopted.log"

    # ------------------------------------------------------------- 停止

    def begin_stop(self, service_id: str) -> bool:
        """先落盘「待停止」，再允许调用方 `detach()` 摘句柄。

        返回 False = 落盘失败，上层应中止本次停止（不摘句柄、不改状态），
        宁可让用户重试，也不进入「进程还活着却没有任何记录」的窗口。
        """
        with self._lock:
            child = self._children.get(service_id)
            if child is None:
                return True
            record = self._record_of(child)
            if record is None:
                # 连创建时刻都读不到：这条记录本来就无法被 adopt，沿用原流程即可。
                return True
            self._stopping[service_id] = record
            ok = self._persist()
            if not ok:
                self._stopping.pop(service_id, None)
            return ok

    def stop(self, service_id: str, *, grace_s: float = 5.0) -> bool:
        """停整棵进程树；返回**进程是否确已退出**（不是命令是否执行）。

        先摘句柄再终止：终止要等宽限期/`wait(10)`，把等待留在锁里会让
        `/api/services`（2s 轮询）与所有动作一起排队。
        """
        child = self.detach(service_id)
        if child is None:
            return True
        return self.terminate(child, grace_s=grace_s)

    def detach(self, service_id: str) -> Child | None:
        """把句柄从表里摘出来；调用方负责 `terminate()` 或 `forget()`。"""
        with self._lock:
            child = self._children.pop(service_id, None)
            self._tree_cache.pop(service_id, None)
        self._persist()
        return child

    def terminate(self, child: Child, *, grace_s: float = 5.0) -> bool:
        """终止一个已摘出的句柄；判据是整棵树都不在了，不是「信号发出去了」。"""
        processes = self._platform.processes
        if self._is_running(child):
            # 不支持温和终止的平台（Windows 控制台程序）直接强杀，
            # 否则 taskkill 会回 rc=128 而进程继续活着，白等一个宽限期。
            if processes.graceful_supported:
                processes.terminate_tree(child.pid, force=False)
                deadline = self._clock() + grace_s
                while self._clock() < deadline:
                    if not self._tree_alive(child):
                        break
                    time.sleep(0.05)
            if self._tree_alive(child):
                processes.terminate_tree(child.pid, force=True)
                # 认领来的句柄没有 Popen，没有东西可 wait；判活仍走平台接口。
                if child.popen is not None:
                    try:
                        child.popen.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
        if self._tree_alive(child):
            # 没死透：句柄交回上层（调用方决定是否保留），绝不谎报「已停止」。
            with self._lock:
                self._stopping.pop(child.service_id, None)
                self._children.setdefault(child.service_id, child)
            self._persist()
            return False
        self._close(child)
        with self._lock:
            self._stopping.pop(child.service_id, None)
        self._persist()
        return True

    def forget(self, service_id: str) -> None:
        """进程已自行退出：只清句柄，不再发信号。"""
        with self._lock:
            child = self._children.pop(service_id, None)
            self._tree_cache.pop(service_id, None)
            if child is not None:
                self._close(child)
        self._persist()

    def stop_all(self, *, keep_adopted: bool = False) -> None:
        """停掉全部受管进程；`keep_adopted=True` 时放过接续来的那些。

        关控制台不该带走「重启前就已经在跑」的进程：它们的生命周期不归这次
        运行管，杀了它们接续就永远没有意义（正常退出比崩溃更常见）。
        """
        with self._lock:
            targets = [sid for sid, child in self._children.items() if not (keep_adopted and child.adopted)]
        for service_id in targets:
            self.stop(service_id)

    def _is_running(self, child: Child) -> bool:
        """这个句柄对应的进程还活着没有；两种句柄两种判法。"""
        if child.popen is not None:
            return child.popen.poll() is None
        return self._platform.processes.is_alive(child.pid)

    def _tree_alive(self, child: Child) -> bool:
        """整棵树里还有活口没有：直接子进程死了不代表孙进程死了（Unix 尤其）。"""
        if self._is_running(child):
            return True
        processes = self._platform.processes
        try:
            pids = processes.descendant_pids(child.pid) | {child.pid}
        except Exception:  # 快照失败时保守判「还活着」，宁可报失败也不谎报已停
            return True
        return any(processes.is_alive(pid) for pid in pids)


    # ------------------------------------------------------------- 日志

    def tail(self, service_id: str, *, lines: int = 200) -> tuple[str, str]:
        """返回 (日志路径, 末尾若干行)；文件不存在给空串。

        日志按「进程启动那天」分文件，跨天只读最新那份：调用方拿到的 `path` 里带
        日期，就是「读的是哪一天」的如实交代。
        """
        with self._lock:
            child = self._children.get(service_id)
        candidates = [child.log_path] if child else list(self._log_dir.glob(f"{service_id}-*.log"))
        if not candidates:
            return "", ""
        path = max(candidates, key=self._log_rank)
        try:
            text = _decode_log(path.read_bytes())
        except OSError:
            return str(path), ""
        return str(path), "\n".join(text.splitlines()[-lines:])

    @staticmethod
    def _log_rank(path: Path) -> tuple[str, float]:
        """排序键：文件名里的日期优先，其次修改时间。

        不能只看 mtime：跨天后旧文件可能刚被某个短命进程写过而「更新」，
        要看的却是最新那一天。升级前的无日期旧文件名（`<条目>-<方式>.log`）
        排在有日期的前面，仍然可读，只是不再写它。
        """
        match = _LOG_DATE.search(path.name)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (match.group(1) if match else "", mtime)

    def prune_logs(self, keep_days: int, *, now: float | None = None) -> int:
        """删掉超过保留天数的日志文件，返回删除个数。

        只认文件名里带日期的：认不出的（升级前的旧名字、别人手工放进来的）
        一律不动——「看起来像日志」不是删掉它的理由。`keep_days <= 0` 表示不清理。
        """
        if keep_days <= 0:
            return 0
        current = time.time() if now is None else now
        cutoff = current - keep_days * 86400
        removed = 0
        for path in self._log_dir.glob("*.log"):
            match = _LOG_DATE.search(path.name)
            if match is None:
                continue
            try:
                stamp = time.mktime(time.strptime(match.group(1), "%Y-%m-%d"))
            except (ValueError, OverflowError):
                continue
            if stamp >= cutoff:
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                # 正被别的进程写、或权限不够：留着，下一轮再试。
                continue
        return removed

    def _close(self, child: Child) -> None:
        self._close_file(child.log_file)

    @staticmethod
    def _close_file(handle) -> None:
        try:
            if handle is not None:
                handle.flush()
                handle.close()
        except Exception:  # 已关闭/句柄失效都无所谓，停止流程不因此失败
            pass

    def _stamp(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    def _log_date(self) -> str:
        """日志文件名的日期取**进程启动那天**：一次运行只写一个文件，跨天不换。"""
        return time.strftime("%Y-%m-%d", time.localtime())
