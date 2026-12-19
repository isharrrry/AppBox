"""条目用例：启动方式选择、起停、状态归并、看门狗单轮。

一轮 `tick()` 的顺序固定（与 worker 调度循环同风格，单测可逐轮断言）：
1. 收尸——子进程已退出的，落 stopped/failed 并清句柄；
2. 就绪判定——`starting` 的按「声明端口在我这边监听」或「无端口方式的进程存活」转 running；
3. 超时判定——`starting` 超过 `startup_timeout_s` 仍不就绪，**终止进程**并转 failed
   （不杀就会互相矛盾：看门狗看到 failed 想补拉，而进程还活着，每轮只刷时间戳）。
   例外：**接续来的进程（`adopted`）绝不终止**，只转 failed 并暂停该条目的值守
   ——它不是本轮 spawn 的，杀它可能关掉别人的常驻服务；
4. 看门狗——开着值守、未被手动停止抑制、且处于 stopped/failed 的条目，按退避周期自动补拉。

并发纪律：所有动作都在 `_lock` 内完成「读状态 → 判断 → 迁移」，否则两个并发 start
会各起一份进程。端口的读取一律走一次快照并逐层传参，不跨调用读共享属性
（否则扫描结果被另一个线程整体替换，`in` 与 `[]` 之间会抛 KeyError）。

不写 `while True`：一轮返回结构化摘要，线程驱动在 application/watchdog/loop.py。
"""

import os
import threading
import time

from ..services.config import ConsoleConfig
from apphub.application.shared.errors import (
    CODE_ALREADY_RUNNING,
    CODE_BAD_REQUEST,
    CODE_KILL_SELF,
    CODE_NOT_FOUND,
    CODE_NOT_RUNNING,
    CODE_PORT_IN_USE,
    CODE_PORT_OWNER_MISMATCH,
    CODE_SPAWN_FAILED,
    CODE_STOP_FAILED,
    CODE_UNKNOWN_MODE,
    AppError,
)
from apphub.application.shared.models import (
    READY_NO,
    READY_UNVERIFIED,
    READY_YES,
    STATUS_FAILED,
    STATUS_NAMES,
    STATUS_RUNNING,
    STATUS_STARTING,
    STATUS_STOPPED,
    STATUS_STOPPING,
    ListeningPort,
    ModeSpec,
    ServiceSpec,
)
from .ports import PortProbe, ProcessRunner

# 看门狗退避上限：必崩的条目最多一分钟补拉一次，不把 CPU 打满。
WATCHDOG_MAX_BACKOFF_S = 60.0

# 端口在听、但监听者不在我方进程树里时的提示。它不是「没起来」，也不是「起来了」。
_UNVERIFIED_NOTE = "端口在监听，但无法证明是本条目进程（进程树快照可能不完整）"

# 会改变「进程怎么起、起完等多久、要不要补拉」的顶层字段。只改其余字段
# （label / note / icon / legend）时，正在跑的进程一点没变——不该报「要重启该条目」，
# 否则运维会为了换个图标去重启一个生产服务。
_RUNTIME_FIELDS = ("default_mode", "startup_timeout_s", "interval_s", "watchdog")

# `ModeSpec` 里真正决定「怎么起进程」的字段。`label` 是给人看的名字，改它不该
# 让人重启服务——但它和 `cwd`/`cmd` 挤在同一个 dataclass 里，所以不能整条
# `modes` 比相等，得逐字段挑。
_MODE_RUNTIME_FIELDS = (
    "cwd",
    "cmd",
    "executable",
    "args",
    "inherit_env",
    "ports",
    "url",
    "env",
    "ports_fixed",
)


def _runtime_changed(old: ServiceSpec, new: ServiceSpec) -> bool:
    """两条定义在「会影响起停行为」的字段上是否不同。"""
    for name in _RUNTIME_FIELDS:
        if getattr(old, name) != getattr(new, name):
            return True
    if set(old.modes) != set(new.modes):
        return True
    for key, before in old.modes.items():
        after = new.modes[key]
        if any(getattr(before, field) != getattr(after, field) for field in _MODE_RUNTIME_FIELDS):
            return True
    return False

# 分组批量动作：与单条目动作同名，前端按钮也按这三个词调用。
_GROUP_ACTIONS = ("start", "stop", "restart")
_GROUP_LABELS = {"start": "启动", "stop": "停止", "restart": "重启"}

# 结束进程后的复核节奏：`taskkill` / `killpg` 返回时端口往往还没从内核表里消失，
# 立刻断言「已释放」会把成功报成失败。20 × 0.1s 是 2 秒上限，够覆盖一般的释放延迟，
# 又不会让「杀不死」的请求把界面挂太久。
_KILL_SETTLE_ATTEMPTS = 20
_KILL_SETTLE_INTERVAL_S = 0.1


class Supervisor:
    """界面上的全部动作都从这里进；HTTP 层只做参数校验与 envelope。"""

    def __init__(
        self,
        *,
        config: ConsoleConfig,
        processes: ProcessRunner,
        ports: PortProbe,
        store,
        clock=time.monotonic,
        sleep=time.sleep,
        process_control=None,
        platform=None,
        port_labeler=None,
        process_labeler=None,
    ) -> None:
        self._config = config
        self._processes = processes
        self._ports = ports
        self._store = store
        self._clock = clock
        # 结束任意 PID 要等一段可推进的等待（见 `_settle_kill`）：注入 sleep 让单测不必真睡。
        self._sleep = sleep
        # 平台的进程控制（`ProcessControl` 的形状）：不给就按已知形状从注入对象里取（见 `_process_control`）。
        self._control = process_control
        # 平台对象本身（聚焦窗口、开浏览器）。给了才做「聚焦」，没给就如实回答不支持——
        # 这是可选能力，不该让没装配它的单测与旧调用方起不来。
        self._platform = platform
        # 端口来源标签：`port -> 人能读的名字`。没装配时清单外一律是「清单外」，
        # 也就是这份能力的旧行为——所以它是可选注入，不影响既有调用方。
        self._port_labeler = port_labeler
        # 进程名标签：端口号认不出来时按「是谁在跑」再补一层。
        # `SunloginClient.exe` 在 1035/16308、`clash-win64.exe` 在 1061/7890——
        # 只按端口号永远认不全。没装配时行为与只装端口标签时一致。
        self._process_labeler = process_labeler
        self._lock = threading.RLock()

    # ------------------------------------------------------------- 清单与快照

    def catalog(self) -> dict:
        """条目列表 + 条目外的端口占用计数；一次调用内共用一份端口扫描。"""
        # 清单会被 `reload_config` 整体换掉（界面改完立即生效），所以先取一次快照再读：
        # 逐字段读 `self._config` 会在重载前后拼出「新条目 + 旧告警」这种半新半旧的结果。
        config = self._config
        owners = self._snapshot_owners()
        return {
            "repo_root": str(config.repo_root),
            "tick_interval_s": config.tick_interval_s,
            "warnings": list(config.warnings),
            "services": [self._service_view(spec, owners) for spec in config.services],
            "ports": self._ports_view(owners, config=config),
        }

    def reload_config(self, config: ConsoleConfig) -> dict:
        """界面改完清单后立即重装：下一次起停就用新定义，不必重启控制台。

        有两种情况改完仍看不到效果，都必须如实回给界面，不能糊成「已生效」：
        - **条目正在运行、会影响起停的字段变了**：进程是旧定义拉起的，改
          `cwd`/`cmd` 不会搬动一个已经在跑的进程，要重启该条目才换；
        - **条目被删掉但进程还在**：不在这里杀它（终止进程是显式动作），只报告
          它成了孤儿；`stop()` 仍能停掉它，用户不必去任务管理器。

        **全部记账做完才换 `self._config`**：反过来的话，记账中途抛异常会让调用方
        以为「没生效、要重启」，而事实是下一轮起停已经用新定义了 —— 那正是这次要
        消灭的那类不一致，只是方向相反。
        """
        with self._lock:
            previous = self._config
            old_by_id = {spec.id: spec for spec in previous.services}
            new_by_id = {spec.id: spec for spec in config.services}

            created = [sid for sid in new_by_id if sid not in old_by_id]
            removed = [sid for sid in old_by_id if sid not in new_by_id]
            changed = [
                sid for sid, spec in new_by_id.items()
                if sid in old_by_id and old_by_id[sid] != spec
            ]
            # 只有「会改变进程或起停行为」的字段变了才需要重启该条目；
            # 改个图标/图例/名字不该让人去重启一个正在跑的生产服务。
            runtime_changed = [
                sid for sid in changed if _runtime_changed(old_by_id[sid], new_by_id[sid])
            ]

            # 新条目要播种值守开关与默认方式：这两项运行期以状态仓为准，
            # 只写清单不播种会让新条目永远「不值守、方式为空」。
            for sid in created:
                spec = new_by_id[sid]
                self._store.update(sid, watchdog=spec.watchdog, mode=spec.default_mode)

            orphaned = []
            for sid in removed:
                state = self._store.state(sid)
                if state.pid is not None:
                    # 进程还活着：保留状态——`stop()` 靠它找到这个 id，runstate 也能接续。
                    # 不替用户结束进程，但必须给他一条能停的路，否则只能去任务管理器。
                    orphaned.append({"service_id": sid, "pid": state.pid, "status": state.status})
                    self._store.event(
                        sid,
                        "error",
                        f"条目已从清单删除，但进程（PID {state.pid}）还在；可停止它或手工结束",
                    )
                else:
                    self._store.drop(sid)

            stale = []
            for sid in runtime_changed:
                state = self._store.state(sid)
                if state.pid is not None:
                    stale.append({"service_id": sid, "pid": state.pid, "mode": state.mode})
                else:
                    # 没在跑：把启动方式对齐到新的默认值，否则下次启动会照旧值找 mode。
                    self._store.update(sid, mode=new_by_id[sid].default_mode)

            self._config = config

            if created or removed or changed:
                self._store.event(
                    "",
                    "config",
                    f"清单已重载：新增 {len(created)} 条、删除 {len(removed)} 条、变更 {len(changed)} 条",
                )
            return {
                "created": created,
                "removed": removed,
                "changed": changed,
                "runtime_changed": runtime_changed,
                "running_stale": stale,
                "orphaned": orphaned,
            }

    def services(self) -> tuple[ServiceSpec, ...]:
        """当前生效的条目（清单重载后会变）。

        给组合根里的旁路功能（资源上报）取清单用：别让外面缓存启动时那份
        `config.services`，否则界面新增的条目永远不上报、删掉的一直上报。
        """
        return self._config.services

    def service(self, service_id: str) -> dict:
        with self._lock:
            spec = self._config.by_id(service_id)
            return self._service_view(spec, self._snapshot_owners())
    def ports(self) -> list[dict]:
        return self._ports_view(self._snapshot_owners())

    def events(self, *, service_id: str = "", limit: int = 80) -> list[dict]:
        return self._store.events(service_id=service_id, limit=limit)

    def tail(self, service_id: str, *, lines: int = 200) -> dict:
        spec = self._config.by_id(service_id)
        path, text = self._processes.tail(service_id, lines=lines)
        return {"service_id": spec.id, "path": path, "text": text}

    # ------------------------------------------------------------- 动作

    def start(self, service_id: str, *, mode: str | None = None, force: bool = False, reason: str = "manual") -> dict:
        """拉起一个条目；同一时刻只允许一种启动方式。

        `force=True` 才允许在「声明端口已被别人占着」的情况下硬起（用于排障），
        但 force 不等于「跳过就绪判定」：端口不是自己起的不算 running。
        手动启动会清除「值守暂停」标记 —— 这是用户显式表达「我要它跑起来」。
        """
        with self._lock:
            spec = self._config.by_id(service_id)
            state = self._store.state(service_id)
            if state.status in (STATUS_STARTING, STATUS_RUNNING, STATUS_STOPPING):
                raise AppError(CODE_ALREADY_RUNNING, f"{spec.label} 正在运行（PID {state.pid}）", field="status")

            chosen = self._mode_spec(spec, mode or state.mode or spec.default_mode)
            owners = self._snapshot_owners()
            busy = [port for port in chosen.ports if owners.get(port)]
            if busy and not force:
                occupied = "、".join(
                    f"{port}({self._describe_listeners(owners.get(port, []))})" for port in busy
                )
                raise AppError(
                    CODE_PORT_IN_USE,
                    f"{spec.label}: 端口已被占用 {occupied}；确认是残留进程可强制启动",
                    field="ports",
                )

            self._store.update(service_id, status=STATUS_STARTING, mode=chosen.key, last_error="")
            try:
                child, spawned = self._processes.start(service_id, chosen)
            except AppError:
                self._store.update(service_id, status=STATUS_FAILED, pid=None)
                self._store.event(service_id, "error", f"拉起失败（{chosen.label}）")
                raise
            except Exception as exc:  # 非预期异常也要落账，不能卡在 starting 等超时
                self._store.update(
                    service_id,
                    status=STATUS_FAILED,
                    pid=None,
                    failures=state.failures + 1,
                    last_error=f"拉起失败：{exc}",
                )
                self._store.event(service_id, "error", f"拉起失败：{exc}")
                raise AppError(CODE_SPAWN_FAILED, f"{spec.label}: 拉起失败（{exc}）", field="cmd") from exc

            if not spawned and getattr(child, "adopted", False):
                # 接续来的进程仍在跑：本轮既没 spawn 它，就不该由「启动」改它的状态
                # 或记一次启动。之前这里会把它改回 starting 并声称「已拉起」，
                # 叠加值守后变成 failed↔starting 每轮翻转、事件屏被冲空。
                self._store.update(
                    service_id,
                    status=STATUS_FAILED,
                    pid=child.pid,
                    last_error=f"接续的进程（PID {child.pid}）仍在运行，它不是本轮拉起的；"
                    "要重新拉起请先停止这个条目",
                )
                raise AppError(
                    CODE_ALREADY_RUNNING,
                    f"{spec.label}: 接续的进程（PID {child.pid}）仍在运行，先停止再启动",
                    field="status",
                )

            if not spawned:
                # 进程已在跑（句柄还活着）：不改次数、不发「已拉起」，只把状态按**真实就绪**对齐。
                # 这里必须走就绪判定而不是无条件 running —— 停止失败（6009）后进程还在，
                # 端口却可能根本没在听，写 running 就是界面说谎。
                verdict = self._readiness(spec, chosen, owners, child.pid)
                if verdict == READY_NO:
                    status, last_error = STATUS_STARTING, "进程已在运行，等待就绪"
                elif verdict == READY_UNVERIFIED:
                    status, last_error = STATUS_RUNNING, _UNVERIFIED_NOTE
                else:
                    status, last_error = STATUS_RUNNING, ""
                self._store.update(
                    service_id,
                    status=status,
                    pid=child.pid,
                    watch_suppressed=False,
                    last_error=last_error,
                    last_watch_at=time.time() if reason == "watchdog" else state.last_watch_at,
                    last_watch_mono=self._clock() if reason == "watchdog" else state.last_watch_mono,
                    last_watch_reason=reason if reason == "watchdog" else state.last_watch_reason,
                )
                self._store.event(
                    service_id, "ready" if verdict == READY_YES else "start",
                    f"进程已在运行（PID {child.pid}），未重复拉起",
                )
                return self._service_view(spec, self._snapshot_owners())

            # 先落 PID：无端口方式（desktop）的就绪判定要看「我这边的进程还活着」。
            self._store.update(service_id, pid=child.pid)
            verdict = self._readiness(spec, chosen, owners, child.pid)
            ready_at_once = verdict == READY_YES
            self._store.update(
                service_id,
                status=STATUS_RUNNING if ready_at_once else STATUS_STARTING,
                pid=child.pid,
                # 两个基准各记一份：`started_at` 给界面（unix 秒），
                # `started_mono` 给「启动超时」做差（单调时钟，跨重启没有意义）。
                started_at=time.time(),
                started_mono=self._clock(),
                adopted=False,
                stopped_at=None,
                exit_code=None,
                starts=state.starts + 1,
                # 只有「真的就绪」才清零：拉起成功但端口还没起来时清零，
                # 会让指数退避被反复重置，必崩的条目反而变成高频补拉。
                failures=0 if ready_at_once else state.failures,
                watch_suppressed=False,
                last_error=_UNVERIFIED_NOTE if verdict == READY_UNVERIFIED else "",
                last_watch_at=time.time() if reason == "watchdog" else state.last_watch_at,
                last_watch_mono=self._clock() if reason == "watchdog" else state.last_watch_mono,
                last_watch_reason=reason if reason == "watchdog" else state.last_watch_reason,
            )
            self._store.event(service_id, "start", f"{chosen.label} 已拉起（PID {child.pid}，{reason}）")
            if ready_at_once:
                # 无端口方式（桌面壳）拉起瞬间就「就绪」，但它没有任何端口可监听。
                # 一律写「端口已由本条目监听」会让值班人照着查一个不存在的端口。
                self._store.event(
                    service_id,
                    "ready",
                    "端口已由本条目监听，状态转 running"
                    if chosen.ports
                    else "进程已拉起，状态转 running（这个启动方式不监听端口）",
                )
            return self._service_view(spec, self._snapshot_owners())

    def stop(self, service_id: str) -> dict:
        """停止条目，并**暂停看门狗**——否则下一轮 tick 会把它立刻拉回来。

        两段式：锁内只做「置 stopping + 摘句柄」，真正的终止与等待在锁外，
        避免一次慢停止（最坏 25s）把 2s 轮询和所有动作一起堵住。
        进程没死透时回 6009 并保留句柄，状态不谎报为 stopped。
        """
        with self._lock:
            spec = None
            try:
                spec = self._config.by_id(service_id)
            except AppError:
                # 条目可能已被删掉，而 `reload_config` 报过它的进程还在（orphaned）。
                # 这里必须留一条能停的路：否则用户看完「没有替你结束」的提示，
                # 却发现界面、端口屏都停不掉它，只能去任务管理器或重启控制台。
                pass
            state = self._store.state(service_id)
            if spec is None and state.pid is None:
                raise AppError(CODE_NOT_FOUND, f"清单里没有条目：{service_id}", field="service_id")
            label = spec.label if spec is not None else service_id
            if spec is not None and state.status in (STATUS_STOPPED, STATUS_FAILED) and state.pid is None:
                raise AppError(CODE_NOT_RUNNING, f"{label} 当前没有运行中的进程", field="status")
            # 先把停止意图落盘（待停止记录），再摘句柄：若在 terminate 前崩溃，
            # 重启时仍能按 PID + 创建时刻认出它并完成停止，而不是当它不存在。
            begin_stop = getattr(self._processes, "begin_stop", None)
            if callable(begin_stop) and not begin_stop(service_id):
                raise AppError(
                    CODE_STOP_FAILED,
                    f"{label}: 停止意图无法写入运行态记录，未执行停止，请检查磁盘权限后重试",
                    field="status",
                )
            self._store.update(service_id, status=STATUS_STOPPING)
            child = self._processes.detach(service_id)

        ok = self._processes.terminate(child) if child is not None else True

        with self._lock:
            if not ok:
                self._store.update(
                    service_id,
                    status=STATUS_FAILED,
                    # 用户已经表达「别跑」：这个进程不再算「接续来的」。
                    # 不清的话，它自己死掉时收尸会按「接续进程结束」解压值守，
                    # 下一轮看门狗把刚被要求停掉的东西又拉起来。
                    adopted=False,
                    # 停止失败也不许看门狗把它拉回来。
                    watch_suppressed=True,
                    last_error="停止失败：进程树未能终止，端口可能仍被占用",
                )
                self._store.event(service_id, "error", "停止失败：进程仍未退出，请重试或手工结束")
                raise AppError(
                    CODE_STOP_FAILED,
                    f"{label}: 进程未能终止（PID {state.pid}），请重试或手工结束",
                    field="status",
                )

            self._store.update(
                service_id,
                status=STATUS_STOPPED,
                pid=None,
                stopped_at=time.time(),
                started_mono=None,
                adopted=False,
                exit_code=None,
                watch_suppressed=True,
                last_watch_reason="手动停止，值守已暂停",
            )
            text = "已停止（进程树已清理）；值守已暂停"
            if state.watchdog:
                text += "，需要它继续跑请手动启动或重新打开值守"
            self._store.event(service_id, "stop", text)
            if spec is None:
                # 清单外的条目没有 `_service_view` 可用，只回最小且真实的事实。
                return {
                    "id": service_id,
                    "label": service_id,
                    "status": STATUS_STOPPED,
                    "pid": None,
                    "orphan": True,
                    "message": "该条目已不在清单里，进程已停止",
                }
            return self._service_view(spec, self._snapshot_owners())

    def restart(self, service_id: str, *, mode: str | None = None, force: bool = False) -> dict:
        """重启 = 停 + 起。不在这里持锁，否则 stop 的锁外终止段会被外层锁挡住。

        `failed` 且仍有 PID（停止失败/卡死）也要先停，否则 start 会撞上「句柄还活着」。
        """
        state = self._store.state(service_id)
        if state.status in (STATUS_STARTING, STATUS_RUNNING, STATUS_STOPPING) or (
            state.status == STATUS_FAILED and state.pid is not None
        ):
            self.stop(service_id)
        return self.start(service_id, mode=mode, force=force, reason="manual")

    def focus_service(self, service_id: str) -> dict:
        """把「聚焦」落到实处：有地址的开浏览器，没地址的把它自己的窗口切到前台。

        两种处置不能混成一句「已聚焦」——「在浏览器里打开了」和「窗口切到前台了」
        是用户能立刻分辨的两件不同的事，回包里的 `action` 就是给界面区分用的。

        条目没在跑时直接拒：对一个 stopped 的条目「聚焦」，只会打开一个空白页、
        或者把毫不相干的窗口当成了它，两种都会让人以为服务是好的。
        """
        with self._lock:
            spec = self._config.by_id(service_id)
            state = self._store.state(spec.id)
            mode = self._mode_spec(spec, state.mode or spec.default_mode)
            status = state.status
            pid = state.pid
            url = mode.url

        if status != STATUS_RUNNING:
            raise AppError(
                CODE_NOT_RUNNING,
                f"{spec.label} 当前是 {status}，起来之后再聚焦",
                field="service_id",
            )

        platform = self._platform
        if url:
            open_url = getattr(platform, "open_url", None)
            ok = bool(open_url and open_url(url))
            note = url if ok else f"打不开 {url}（该平台未实现或没有默认浏览器）"
            self._store.event(spec.id, "focus", f"打开 {url}" if ok else note)
            return {
                "service_id": spec.id,
                "action": "url",
                "url": url,
                "ok": ok,
                "message": note,
            }

        if pid is None:
            return {
                "service_id": spec.id,
                "action": "none",
                "ok": False,
                "message": "该方式既没有地址也没有活进程，无处可聚焦",
            }

        focus_window = getattr(platform, "focus_window", None)
        # 窗口常常挂在孙进程上：`dotnet run` 是 cmd → dotnet → apphost 三层，
        # XAML 窗口属于最里那个；只拿 state.pid 去试会稳定返回 False。
        candidates = [pid]
        try:
            candidates.extend(sorted(self._processes.descendant_pids(spec.id) - {pid}))
        except Exception:
            pass
        ok = False
        focused = pid
        if focus_window is not None:
            for candidate in candidates:
                if focus_window(candidate):
                    ok = True
                    focused = candidate
                    break
        note = "已切到前台" if ok else "找不到该进程的窗口（可能还没有窗口，或该平台不支持）"
        self._store.event(
            spec.id, "focus", f"聚焦 PID {focused}（试了 {len(candidates)} 个）：{note}"
        )
        return {
            "service_id": spec.id,
            "action": "window",
            "pid": focused,
            "ok": ok,
            "message": note,
        }

    def group_action(self, group: str, action: str) -> dict:
        """按分组批量起停；单条失败不影响其余，逐条结果都回给前端。

        串行执行：同时拉起 4 个 `dotnet run` 会互相抢 CPU 与构建缓存，串行既好读
        日志，也不会让「批量启动」变成一次资源风暴。已在跑/未在跑算「本来就满足」，
        记进 `skipped` 而不是 `failed` —— 否则一键停止会把「本来就没跑」报成错误。
        """
        specs = [spec for spec in self._config.services if spec.group == group]
        if not specs:
            known = "、".join(dict.fromkeys(spec.group for spec in self._config.services))
            raise AppError(CODE_NOT_FOUND, f"没有分组 {group!r}（可用：{known}）", field="group")
        if action not in _GROUP_ACTIONS:
            raise AppError(
                CODE_BAD_REQUEST,
                f"不支持的动作 {action!r}（可用：{'/'.join(_GROUP_ACTIONS)}）",
                field="action",
            )

        ok: list[str] = []
        skipped: list[dict] = []
        failed: list[dict] = []
        for spec in specs:
            try:
                if action == "start":
                    self.start(spec.id, reason="group")
                elif action == "stop":
                    self.stop(spec.id)
                else:
                    self.restart(spec.id)
                ok.append(spec.id)
            except AppError as exc:
                if exc.code in (CODE_ALREADY_RUNNING, CODE_NOT_RUNNING):
                    skipped.append({"service_id": spec.id, "reason": exc.message})
                else:
                    failed.append({"service_id": spec.id, "code": exc.code, "message": exc.message})
        if ok or failed:
            self._store.event(
                "",
                "group",
                f"分组「{group}」批量{_GROUP_LABELS[action]}：成功 {len(ok)}、"
                f"跳过 {len(skipped)}、失败 {len(failed)}",
            )
        return {
            "group": group,
            "action": action,
            "total": len(specs),
            "ok": ok,
            "skipped": skipped,
            "failed": failed,
        }

    # ------------------------------------------------------------- 端口占用处理

    def kill_port_owner(self, *, pid: int, port: int) -> dict:
        """结束某个端口的监听者（端口屏的「结束」按钮）。

        校验与终止之间不留窗口：同一份快照里确认「pid 确实是这个端口的监听者」之后，
        立刻在**同一把锁**里下发终止 —— 中间若让出线程，PID 可能已被系统复用给别的进程，
        那时再杀就是杀错人。锁因此会覆盖一次 `taskkill`（实测百毫秒级，最坏 15s 超时）。

        杀掉之后不信命令返回值：再探「进程还在吗 / 这个端口还有这个 pid 吗」，
        把真实结果回给界面。`killed=False` 不是异常，是「下发了但没生效」，界面要如实说。
        """
        if pid <= 0:
            raise AppError(CODE_BAD_REQUEST, f"PID 不合法：{pid}", field="pid")
        if not 1 <= port <= 65535:
            raise AppError(CODE_BAD_REQUEST, f"端口不合法：{port}", field="port")

        with self._lock:
            owners = self._snapshot_owners()
            listeners = [item for item in owners.get(port, []) if item.pid == pid]
            if not listeners:
                current = self._describe_listeners(owners.get(port, [])) or "已无监听者"
                raise AppError(
                    CODE_PORT_OWNER_MISMATCH,
                    f"端口 {port} 当前不是 PID {pid} 在监听（现在是：{current}），"
                    f"可能进程已退出或 PID 被复用；已拒绝结束",
                    field="pid",
                )
            control = self._process_control()
            self._refuse_suicide(pid, port, control)
            name = listeners[0].process_name
            try:
                control.terminate_tree(pid, force=True)
            except Exception as exc:  # 平台命令炸了也要落账，不能只回 500 让人猜
                self._store.event("", "error", f"结束 PID {pid} 失败：{exc}")
                raise AppError(
                    CODE_BAD_REQUEST, f"结束 PID {pid} 失败：{exc}", field="kill"
                ) from exc

        killed = self._settle_kill(pid=pid, port=port, control=control)
        spec = self._declared_spec(port)
        if killed:
            self._store.event(
                spec.id if spec else "",
                "stop",
                f"端口 {port} 的监听者 PID {pid}（{name or '进程名未知'}）已被强制结束（进程树），端口已释放",
            )
        else:
            # 与「停止失败」同一个调子：不谎报，让人知道还得手工处理。
            self._store.event(
                spec.id if spec else "",
                "error",
                f"端口 {port} 的监听者 PID {pid}（{name or '进程名未知'}）未能结束：进程仍在或端口未释放",
            )
        return {"killed": killed, "pid": pid, "port": port, "process_name": name}

    def set_mode(self, service_id: str, mode: str) -> dict:
        """切换启动方式：只对「下次启动」生效，运行中不允许改。"""
        with self._lock:
            spec = self._config.by_id(service_id)
            self._mode_spec(spec, mode)  # 校验存在
            state = self._store.state(service_id)
            if state.status in (STATUS_STARTING, STATUS_RUNNING, STATUS_STOPPING) or state.pid is not None:
                raise AppError(CODE_ALREADY_RUNNING, f"{spec.label} 正在运行，先停止再切换启动方式", field="mode")
            self._store.update(service_id, mode=mode)
            return self._service_view(spec, self._snapshot_owners())

    def set_watchdog(self, service_id: str, enabled: bool) -> dict:
        """打开值守时清除「暂停」标记并立即允许补拉；关闭时只记一条事件。"""
        with self._lock:
            spec = self._config.by_id(service_id)
            state = self._store.state(service_id)
            fields: dict = {
                "watchdog": bool(enabled),
                # 两个基准都要清：界面看墙钟，退避看单调时钟。只清一个的话
                # 「打开值守立即补拉」会被退避挡住（最长 60s）。
                "last_watch_at": None if enabled else state.last_watch_at,
                "last_watch_mono": None if enabled else state.last_watch_mono,
            }
            if enabled:
                fields["watch_suppressed"] = False
                fields["last_watch_reason"] = "值守已开启，等待检查"
            self._store.update(service_id, **fields)
            self._store.event(service_id, "watchdog", "值守已开启" if enabled else "值守已关闭")
            return self._service_view(spec, self._snapshot_owners())

    # ------------------------------------------------------------- 启动接续

    def recover(self) -> dict:
        """接续上一次运行：把「重启前拉起、现在仍然活着」的进程认领回来。

        没有这一步，控制台每重启一次，界面就把还在跑的进程全显示成「已停止」——
        运行态只存在内存里（`MemoryStore`），重启即清空，用户只能去任务管理器
        才发现它们都还活着。这不是显示瑕疵：界面上的「停止」「重启」会因状态是
        stopped 而被拒（6004 未在运行），等于把控制权丢了。

        认领的判据在 `ProcessRunner.adopt` 里（存活 + 创建时刻一致），这里只决定
        **认回来之后是什么状态**：端口在听且归属可证 → running；否则 → starting，
        交给后续巡检按正常超时流程处理。认领来的进程超时也**不会**被终止，
        那不是本轮 spawn 的东西（见 `_collect`）。
        """
        result: dict = {"restored": [], "dropped": []}
        loader = getattr(self._processes, "load_runstate", None)
        if not callable(loader):
            return result
        try:
            records = loader() or []
        except Exception as exc:  # noqa: BLE001 - 落盘文件坏了不该让整个控制台起不来
            self._store.event("", "error", f"运行态记录读取失败：{exc}")
            return result

        with self._lock:
            owners = self._snapshot_owners()
            begin = getattr(self._processes, "begin_recover", None)
            end = getattr(self._processes, "end_recover", None)
            if callable(begin):
                # 先登记「这批还没处理完」：认领过程每成功一条都会落盘，
                # 不带上未处理的记录，中途失败就等于把它们从接续名单里抹掉。
                begin(records)
            for record in records:
                service_id = str(record.get("service_id") or "")
                if record.get("stopping"):
                    # 上次停止请求中途中断：按落盘身份认领后把停止做完，绝不重新拉起。
                    try:
                        child = self._processes.adopt(record)
                    except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余接续
                        result["dropped"].append(
                            {"service_id": service_id, "reason": f"待停止记录认领异常：{exc}"}
                        )
                        continue
                    if child is None:
                        result.setdefault("stopped", []).append({"service_id": service_id, "ok": True})
                        continue
                    ok = self._processes.terminate(child)
                    result.setdefault("stopped", []).append({"service_id": service_id, "ok": ok})
                    if not ok:
                        self._store.update(
                            service_id,
                            status=STATUS_FAILED,
                            pid=child.pid,
                            watch_suppressed=True,
                            last_error="上次停止未完成：进程仍存活，请重试或手工结束",
                        )
                        self._store.event(service_id, "error", "上次停止未完成：进程仍存活")
                    continue
                try:
                    spec = self._config.by_id(service_id)
                except AppError:
                    result["dropped"].append({"service_id": service_id, "reason": "清单里已没有这个条目"})
                    continue
                mode_key = str(record.get("mode") or "")
                mode = spec.modes.get(mode_key) or spec.modes[spec.default_mode]
                try:
                    child = self._processes.adopt(record)
                except Exception as exc:  # noqa: BLE001 - 单条认领失败不影响其余
                    result["dropped"].append({"service_id": service_id, "reason": f"认领异常：{exc}"})
                    continue
                if child is None:
                    result["dropped"].append(
                        {"service_id": service_id, "reason": "进程已退出或 PID 被复用（创建时刻不符）"}
                    )
                    continue

                verdict = self._readiness(spec, mode, owners, child.pid)
                ready = verdict == READY_YES
                self._store.update(
                    service_id,
                    mode=mode.key,
                    status=STATUS_RUNNING if ready else STATUS_STARTING,
                    pid=child.pid,
                    # wall clock 取记录里的启动时刻；单调基准从现在起算，
                    # 「启动超时」从接续这一刻开始计时（跨重启的单调时钟不可比）。
                    started_at=child.started_at,
                    started_mono=self._clock(),
                    stopped_at=None,
                    adopted=True,
                    watch_suppressed=False,
                    starts=self._store.state(service_id).starts + 1,
                    last_error="" if ready else _UNVERIFIED_NOTE if verdict == READY_UNVERIFIED else "",
                )
                self._store.event(
                    service_id,
                    "start",
                    f"已接续重启前拉起的进程（PID {child.pid}，{mode.label}）"
                    + ("，已就绪" if ready else "，等待就绪"),
                )
                result["restored"].append(
                    {"service_id": service_id, "pid": child.pid, "mode": mode.key, "ready": ready}
                )
            if callable(end):
                # 正常走完才收尾：中途抛异常就保留 pending，下次落盘仍会带上它们，
                # 宁可多认一次也不能少一条。
                end()
        return result

    # ------------------------------------------------------------- 单轮

    def tick(self) -> dict:
        """跑一轮；返回本轮发生的状态迁移与看门狗动作。

        单个条目出异常只记进 `errors`，不影响其余条目——否则一次 KeyError 会让
        整轮剩下的条目既不收尸也不补拉。
        """
        result: dict = {"changed": [], "watchdog": [], "errors": [], "busy": False}
        with self._lock:
            owners = self._snapshot_owners()
            for spec in self._config.services:
                try:
                    self._tick_one(spec, owners, result)
                except Exception as exc:  # 单条目故障不中断整轮
                    self._store.event(spec.id, "error", f"巡检异常：{exc}")
                    result["errors"].append({"service_id": spec.id, "message": str(exc)})
        return result

    def shutdown(self) -> None:
        """进程退出前的收尾：停掉**本工具拉起的**进程，不留孤儿。

        接续来的进程不从 `_children` 之外的路径杀：它们不是这次运行 spawn 的，
        用户关掉控制台本来就不该把别人的服务带走 —— 否则「重启控制台再看一次」
        这个最常做的动作会先把服务全停掉，接续永远看不到效果（只有被强杀才生效）。
        它们的记录留在 `runstate.json` 里，下次启动仍可认回。
        """
        with self._lock:
            self._processes.stop_all(keep_adopted=True)

    # ------------------------------------------------------------- 内部：单条目一轮

    def _tick_one(self, spec: ServiceSpec, owners: dict[int, list[ListeningPort]], result: dict) -> None:
        state = self._store.state(spec.id)
        # 只要还有 pid 就要收尸，不能只看 starting/running。
        # 「超时判 failed 但保留进程」有两条路径（接续来的、端口归属不可证的），
        # 它们都把 pid 留着；如果没人 poll，进程死了永远发现不了——
        # `adopted` 与「值守已暂停」会永久挂着，界面还一直显示「进程已保留」。
        if state.status in (STATUS_STARTING, STATUS_RUNNING) or state.pid is not None:
            self._collect(spec, owners, result)
            state = self._store.state(spec.id)
        if state.status in (STATUS_STOPPED, STATUS_FAILED) and state.watchdog and not state.watch_suppressed:
            self._watch(spec, state, result)

    # ------------------------------------------------------------- 内部：收尸与就绪

    def _collect(self, spec: ServiceSpec, owners: dict[int, list[ListeningPort]], result: dict) -> None:
        state = self._store.state(spec.id)
        exit_code = self._processes.poll(spec.id)
        if exit_code is not None:
            self._processes.forget(spec.id)
            # 接续来的句柄没有 Popen，退出码无从得知（那个 Popen 在上一个控制台
            # 进程里）。不能记成「正常结束、退出码 0」：那会把一个死掉的接续进程
            # 显示成干净退出，还顺手把退避清零，误导用户以为一切正常。
            exited_adopted = state.adopted
            ok = exit_code == 0 and not exited_adopted
            if exited_adopted:
                last_error = "接续的进程已结束，退出码未知（重启前拉起的进程不带退出码）"
                event_text = last_error
            elif ok:
                last_error = ""
                event_text = "进程正常结束"
            else:
                last_error = f"进程退出，退出码 {exit_code}（见日志）"
                event_text = f"进程已退出（退出码 {exit_code}）"
            self._store.update(
                spec.id,
                status=STATUS_STOPPED if ok else STATUS_FAILED,
                pid=None,
                exit_code=None if exited_adopted else exit_code,
                stopped_at=time.time(),
                started_mono=None,
                adopted=False,
                # 接续来的进程死掉后要把「值守暂停」解开：那个暂停是为了防止
                # 对一个还活着的接续进程反复补拉（每轮翻转），现在它没了，
                # 再压着就等于「进程死了也不拉起」。手动停止造成的暂停不进这里
                # ——那种条目的 `adopted` 早就被 `stop()` 清掉了。
                watch_suppressed=False if exited_adopted else state.watch_suppressed,
                failures=0 if ok else state.failures + 1,
                last_error=last_error,
            )
            self._store.event(spec.id, "exit", event_text)
            result["changed"].append({"service_id": spec.id, "status": self._store.state(spec.id).status})
            return

        if state.status != STATUS_STARTING:
            # `failed` 且仍留着 pid 的条目（接续进程未就绪、端口归属不可证）：
            # 只做「后来好了没有」的复检，**不重复判超时**——`started_mono` 早就
            # 过期了，再判一次只会每轮把 failures 加一并刷事件。
            if state.pid is None:
                return
            mode = self._mode_spec(spec, state.mode)
            if self._readiness(spec, mode, owners, state.pid) != READY_YES:
                return
            if state.status == STATUS_RUNNING:
                # 已经 running、这一轮复查也仍然就绪：**没有任何状态迁移**。
                # 以前这里会无条件 update + 发一条 `ready` 事件，于是每一轮巡检
                # 给每个 running 条目写一条同样的「复核通过」——实测 300 条环形
                # 缓冲约 6 分钟就被冲空，真正要查的启停/错误事件全被挤掉。
                #
                # 但「不发事件」不等于「什么都不做」：`start()` 在停止失败后可能
                # 留下 `last_error`（端口归属不可证），等进程树快照变完整、复查
                # 通过之后那句告警就该消掉，否则一条健康的 running 会永远挂着它。
                if state.last_error or state.failures or state.watch_suppressed:
                    self._store.update(spec.id, last_error="", failures=0, watch_suppressed=False)
                return
            self._store.update(
                spec.id,
                status=STATUS_RUNNING,
                failures=0,
                last_error="",
                watch_suppressed=False,
            )
            self._store.event(spec.id, "ready", self._ready_event_text(mode, recheck=True))
            result["changed"].append({"service_id": spec.id, "status": STATUS_RUNNING})
            return

        mode = self._mode_spec(spec, state.mode)
        verdict = self._readiness(spec, mode, owners, state.pid)
        if verdict == READY_YES:
            self._store.update(spec.id, status=STATUS_RUNNING, failures=0, last_error="")
            self._store.event(spec.id, "ready", self._ready_event_text(mode))
            result["changed"].append({"service_id": spec.id, "status": STATUS_RUNNING})
            return

        # 超时判断只能用单调时钟：`started_at` 是给界面的 unix 秒，
        # 拿它和 `time.monotonic()` 相减在 Windows 上会得到「负数万秒」。
        started_mono = state.started_mono or self._clock()
        if self._clock() - started_mono <= spec.startup_timeout_s:
            return

        if state.adopted:
            # 重启前拉起、被接续回来的进程：**绝不因超时杀掉**。
            # 它不是这次运行 spawn 的，可能就是别人的常驻服务（或者是本条目
            # 一条本来就不监听声明端口的路径）。杀它等于拿「界面对不上」
            # 当理由去关一个不归我们管的东西，代价远大于继续显示 failed。
            #
            # 同时必须**暂停值守**：否则同一轮的 `_watch` 会去补拉，而补拉只会
            # 命中「已有活句柄」分支把状态改回 starting、`started_mono` 又不刷新，
            # 于是每轮在 failed↔starting 之间翻转并刷三条事件（300 条环形缓冲
            # 约五分钟被冲空）。接续的进程不归本轮管，交人工确认。
            self._store.update(
                spec.id,
                status=STATUS_FAILED,
                failures=state.failures + 1,
                watch_suppressed=True,
                last_error=f"接续的进程（PID {state.pid}）在 {spec.startup_timeout_s:.0f}s 内未就绪，"
                "进程已保留、值守已暂停，请人工确认后重启该条目",
            )
            self._store.event(
                spec.id, "error", "接续的进程未就绪，未终止（值守已暂停，不再自动补拉）"
            )
            result["errors"].append({"service_id": spec.id, "message": "接续的进程未就绪（未终止）"})
            return

        if verdict == READY_UNVERIFIED:
            # 端口确实有人在听，只是证不出是不是我这条目的进程树（快照可能不全）。
            # 此时杀进程代价远大于误报：留着它，交给人确认。
            self._store.update(
                spec.id,
                status=STATUS_FAILED,
                failures=state.failures + 1,
                last_error=f"启动超时：{spec.startup_timeout_s:.0f}s 内未能证明端口归属，"
                f"进程已保留，请人工确认（{_UNVERIFIED_NOTE}）",
            )
            self._store.event(spec.id, "error", "启动超时：端口在听但归属不可证，进程未终止")
            result["errors"].append({"service_id": spec.id, "message": "启动超时（归属不可证）"})
            return

        # 超时必须杀掉：留着它会让看门狗每轮「补拉」到一个仍然活着的进程，
        # 状态永远 failed、日志刷满「已拉起」，而真正卡死的那份永不被替换。
        killed = self._processes.stop(spec.id)
        self._store.update(
            spec.id,
            status=STATUS_FAILED,
            pid=None if killed else state.pid,
            failures=state.failures + 1,
            last_error=f"启动超时：{spec.startup_timeout_s:.0f}s 内未就绪（进程已终止）"
            if killed
            else f"启动超时：{spec.startup_timeout_s:.0f}s 内未就绪，且进程未能终止",
        )
        self._store.event(spec.id, "error", "启动超时，已终止进程判 failed（见日志）" if killed else "启动超时，进程未能终止")
        result["errors"].append({"service_id": spec.id, "message": "启动超时"})

    def _watch(self, spec: ServiceSpec, state, result: dict) -> None:
        """看门狗补拉：距上次动作超过退避周期才动，避免高频重启。"""
        if not state.watchdog or state.watch_suppressed:
            return
        backoff = min(spec.interval_s * (2 ** min(state.failures, 4)), WATCHDOG_MAX_BACKOFF_S)
        # 退避必须用单调时钟：`last_watch_at` 是给界面看的 unix 秒，
        # 两个基准相减会得出「上次动作在几万秒后」，退避等于永远不触发。
        # `None` 表示「没有上次动作」→ 立即允许补拉。不能写成 `or 0.0`：
        # 刚开机时 `monotonic()` 只有几秒，那会被当成「0 秒前动作过」而压制补拉。
        last = state.last_watch_mono
        if last is not None and self._clock() - last < backoff:
            return
        try:
            self.start(spec.id, reason="watchdog")
        except AppError as exc:
            fields: dict = {
                "last_watch_at": time.time(),
                "last_watch_mono": self._clock(),
                "last_watch_reason": f"补拉失败：{exc.message}",
            }
            # 判据是「还有活句柄」而不是 `state.adopted`：6003 的拒因来自句柄本身
            # （`Child.adopted`），而 `state.adopted` 在「停止失败」那条路径上会被
            # 清成 False（用户已要求停）。两边不一致的话，重开值守就会退化成
            # 「每 interval 刷一条补拉失败」——300 条缓冲约 25 分钟被冲空。
            if exc.code == CODE_ALREADY_RUNNING and state.pid is not None:
                # 接续来的句柄还活着 = 补拉**永远不可能成功**。继续按退避重试只会在
                # 事件屏上刷「补拉失败」（300 条缓冲约一小时被冲空），还会把
                # 「值守已暂停（接续进程未就绪）」这条状态与说明覆写成「先停止再启动」，
                # 用户以为恢复值守成功了，实际它一次也不会成。这里直接再压回去。
                fields["watch_suppressed"] = True
                fields["last_watch_reason"] = "补拉失败：接续的进程仍在运行，值守已暂停"
            self._store.update(spec.id, **fields)
            self._store.event(spec.id, "error", f"看门狗补拉失败：{exc.message}")
            result["errors"].append({"service_id": spec.id, "message": exc.message})
            return
        except Exception as exc:  # 非预期异常也要记退避，否则每轮都重试并刷事件
            self._store.update(
                spec.id,
                last_watch_at=time.time(),
                last_watch_mono=self._clock(),
                last_watch_reason=f"补拉异常：{exc}",
            )
            self._store.event(spec.id, "error", f"看门狗补拉异常：{exc}")
            result["errors"].append({"service_id": spec.id, "message": str(exc)})
            return
        self._store.event(spec.id, "watchdog", f"检测到未运行，已自动拉起（退避 {backoff:.0f}s）")
        result["watchdog"].append({"service_id": spec.id, "backoff_s": backoff})


    # ------------------------------------------------------------- 内部：视图

    def _service_view(self, spec: ServiceSpec, owners: dict[int, list[ListeningPort]]) -> dict:
        state = self._store.state(spec.id)
        mode_key = state.mode or spec.default_mode
        mode = spec.modes.get(mode_key) or spec.modes[spec.default_mode]
        tree = self._processes.descendant_pids(spec.id) if state.pid is not None else set()
        # 同一端口可能有多个监听者（SO_REUSEADDR 双绑定）：逐条列出，不按端口去重。
        # 去重会让「谁是自己的」取决于扫描行序——实测同一台机两次启动给出相反结论。
        listen = []
        if state.status != STATUS_STOPPED:
            for port in mode.ports:
                for owner in owners.get(port, []):
                    listen.append(
                        {
                            "port": port,
                            "pid": owner.pid,
                            "process_name": owner.process_name,
                            "address": owner.address,
                            "ours": owner.pid == state.pid or owner.pid in tree,
                        }
                    )
        return {
            "id": spec.id,
            "label": spec.label,
            "group": spec.group,
            "note": spec.note,
            "mode": mode_key,
            "mode_label": mode.label,
            "default_mode": spec.default_mode,
            "modes": [
                {
                    "key": item.key,
                    "label": item.label,
                    "cwd": item.cwd,
                    "cmd": item.cmd,
                    "ports": list(item.ports),
                    "url": item.url,
                    "ports_fixed": item.ports_fixed,
                }
                for item in spec.modes.values()
            ],
            "status": state.status if state.status in STATUS_NAMES else STATUS_STOPPED,
            "pid": state.pid,
            "started_at": state.started_at,
            "stopped_at": state.stopped_at,
            "exit_code": state.exit_code,
            "last_error": state.last_error,
            "starts": state.starts,
            "failures": state.failures,
            "watchdog": state.watchdog,
            "watch_suppressed": state.watch_suppressed,
            "interval_s": spec.interval_s,
            "startup_timeout_s": spec.startup_timeout_s,
            "last_watch_at": state.last_watch_at,
            "last_watch_reason": state.last_watch_reason,
            "listen": listen,
            "ready": state.status == STATUS_RUNNING,
            "adopted": state.adopted,
            # 应用部署清单托管的服务：来源应用/安装/包内服务，界面据此展示并解绑。
            "managed_by_app": getattr(spec, "managed_by_app", "") or "",
            "managed_install_id": getattr(spec, "managed_install_id", "") or "",
            "managed_bundle_service_id": getattr(spec, "managed_bundle_service_id", "") or "",
        }

    def _ports_view(
        self, owners: dict[int, list[ListeningPort]], config: ConsoleConfig | None = None
    ) -> list[dict]:
        """进程/端口视图：监听端口 + 「在跑但不监听端口」的条目。

        来源分三档，界面据此配色，不该混成一档：
          - `service`：受管条目（命中清单声明的端口，或该条目在跑却没有端口），
            `owner` 是条目名（绿色，最该被看见）；
          - `label`：命中「端口来源标签」规则（系统常见端口 / 用户自定义），如 3389 → 远程桌面；
          - `other`：两样都没命中，只剩进程名可看。

        `multi=True` 表示同一端口有多个监听者；`owner` 列此时会重复出现同一标签。

        **为什么要有 `port=None` 的行**：清单里的「桌面壳」之类启动方式本来就不监听
        端口（`modes.ports: []`），只按端口列表的话它们在界面上完全不存在——起了没起
        都看不见。补这一类行的规则是「正在跑、且它声明的端口一个都没出现在端口表里」，
        所以对「声明了端口但实际没绑上」的异常情况同样可见。
        """
        declared: dict[int, str] = {}
        for spec in (config or self._config).services:
            for mode in spec.modes.values():
                for port in mode.ports:
                    declared.setdefault(port, spec.label)
        rows = []
        for port in sorted(owners):
            listeners = owners[port]
            # 每个端口的判定只算一次：同一个端口常常有多条监听（双绑定）。
            owner = declared.get(port, "")
            if owner:
                source = "service"
            else:
                # 先按端口号认（「3389 是远程桌面」是通用知识），认不出再按进程名认
                # （「SunloginClient.exe 是向日葵」，它监听的端口号本身没含义）。
                owner = self._label_of(port)
                source = "label" if owner else "other"
                if not owner:
                    owner = self._process_label_of(listeners)
                    source = "process" if owner else "other"
            for entry in listeners:
                rows.append(
                    {
                        "port": port,
                        "pid": entry.pid,
                        "process_name": entry.process_name,
                        "address": entry.address,
                        "owner": owner,
                        "declared": port in declared,
                        "source": source,
                        "multi": len(listeners) > 1,
                        "mode_label": "",
                    }
                )
        rows.extend(self._ownerless_rows(owners, declared, config))
        return rows

    def _ownerless_rows(
        self,
        owners: dict[int, list[ListeningPort]],
        declared: dict[int, str],
        config: ConsoleConfig | None = None,
    ) -> list[dict]:
        """在跑但「没有一条声明端口在听」的条目：补一行 `port=None` 的记录。"""
        rows = []
        for spec in (config or self._config).services:
            state = self._store.state(spec.id)
            if state.status not in (STATUS_STARTING, STATUS_RUNNING):
                continue
            mode = spec.modes.get(state.mode) or spec.modes.get(spec.default_mode)
            if mode is None:
                continue
            # 只要有一条声明端口在听，这个条目就已经出现在上面的端口行里了。
            if any(owners.get(port) for port in mode.ports):
                continue
            pid = state.pid or 0
            rows.append(
                {
                    "port": None,
                    "pid": pid,
                    "process_name": self._process_name_of(pid),
                    "address": "",
                    "owner": spec.label,
                    "declared": True,
                    "source": "service",
                    "multi": False,
                    "mode_label": mode.label,
                }
            )
        return rows

    def _process_name_of(self, pid: int) -> str:
        """按 PID 取进程名；拿不到给空串（界面会显示成「—」，不编名字）。"""
        if pid <= 0:
            return ""
        try:
            return str(self._process_control().name_of(pid) or "")
        except Exception:  # 进程控制没装配或是进程刚退出：只是缺个名字
            return ""

    def _label_of(self, port: int) -> str:
        """端口来源标签；没装配、没命中、或标签实现抛异常一律当「没有」。"""
        if self._port_labeler is None:
            return ""
        try:
            return str(self._port_labeler(port) or "")
        except Exception:
            return ""

    def _process_label_of(self, listeners) -> str:
        """这条端口的监听者里有一个能认出是谁，就给出它的名字。

        一个端口被多个进程双绑定时，取**唯一能认出**的那个；几个都认得出就取第一个
        （顺序来自端口快照，稳定）。都认不出返回空串，让调用方继续落到「清单外」。
        """
        if self._process_labeler is None:
            return ""
        for entry in listeners:
            name = str(getattr(entry, "process_name", "") or "")
            if not name:
                continue
            try:
                label = str(self._process_labeler(name) or "")
            except Exception:  # 标签实现坏了不该让整张端口表挂掉
                continue
            if label:
                return label
        return ""

    # ------------------------------------------------------------- 内部：结束端口占用

    def _process_control(self):
        """取平台的「按 PID 看/杀进程」实现（`adapters/platform/base.py` 里 `ProcessControl` 的形状）。

        结束任意 PID 不是编排层能自己干的事：Windows 要 `taskkill /T /F`、Unix 要 `killpg`，
        那两套已经在平台适配器里写好了，这里只把组合根注入的对象里那一份挖出来**复用**，
        绝不另写一套。挖法只认已知的三层形状（应用层不 import adapters，所以只能按形状探）：
          ProcessSupervisor._platform.processes  → 平台进程控制
          ProcessSupervisor._platform / .platform → 平台实现，再取 .processes
          PortSource._processes / .processes     → 端口源共享的同一份进程控制（tasklist 缓存也共享）
        三步都拿不到才算没装配：这是组合根写错了，不是用户能修的问题。
        """
        if self._control is not None:
            return self._control
        for holder in (self._processes, self._ports):
            for name in ("platform", "_platform"):
                nested = getattr(holder, name, None)
                candidate = getattr(nested, "processes", None) if nested is not None else None
                if callable(getattr(candidate, "terminate_tree", None)):
                    self._control = candidate
                    return candidate
            for name in ("processes", "_processes"):
                candidate = getattr(holder, name, None)
                if callable(getattr(candidate, "terminate_tree", None)):
                    self._control = candidate
                    return candidate
        raise AppError(CODE_BAD_REQUEST, "进程控制未装配（检查组合根 host/app_factory.py）", field="kill")

    def _refuse_suicide(self, pid: int, port: int, control) -> None:
        """防自杀：拒绝结束本控制台自己、它的父进程链，以及控制台进程树里非受管的进程。

        `taskkill /T /F` 与 `killpg` 都是「连坐整棵树」的杀法，但它们只向下杀：
        - 目标是自己 → 控制台当场没了，等于用自己的按钮关自己；
        - 目标是父进程（cmd / powershell / 服务宿主）→ 杀掉它连带把本进程带走；
        - 受管条目的进程（`_managed_pids`）虽然也在控制台的进程树里，但它们是**后代**，
          杀它们不会连坐控制台，而且端口屏本来就要能结束它们（清单内条目界面另有值守提示），
          所以先放行它们，再挡其余树内进程。
        """
        console_pid = os.getpid()
        if pid == console_pid:
            raise AppError(
                CODE_KILL_SELF,
                f"端口 {port} 的监听者就是 apphub 自己（PID {pid}），拒绝结束自己",
                field="pid",
            )
        if pid in self._managed_pids():
            return
        try:
            own_tree = control.descendant_pids(console_pid)
        except Exception:  # 快照失败时只保留「自身 + 父进程」两道硬拦，不让整条请求 500
            own_tree = {console_pid}
        if pid in own_tree or pid == os.getppid():
            raise AppError(
                CODE_KILL_SELF,
                f"PID {pid} 在本控制台进程树内（控制台 PID {console_pid}），拒绝结束以免连坐自己",
                field="pid",
            )

    def _managed_pids(self) -> set[int]:
        """本控制台受管条目的进程（根 + 整棵树）；已经退出的条目不贡献任何 PID。"""
        pids: set[int] = set()
        for spec in self._config.services:
            if self._processes.poll(spec.id) is not None:
                continue
            pids |= self._processes.descendant_pids(spec.id)
        return pids

    def _settle_kill(self, *, pid: int, port: int, control) -> bool:
        """再探一次真实结果：进程是否不在了、这个端口是否没有它了。

        两件事都要成立才算成功。只看进程：端口可能已被同一进程的另一个句柄继续占着
        （`SO_REUSEADDR` 双绑定）；只看端口：监听行可能还没从内核表里消失。
        """
        for attempt in range(_KILL_SETTLE_ATTEMPTS):
            if attempt:
                self._sleep(_KILL_SETTLE_INTERVAL_S)
            if control.is_alive(pid):
                continue
            if not any(item.pid == pid for item in self._snapshot_owners().get(port, [])):
                return True
        return False

    def _declared_spec(self, port: int) -> ServiceSpec | None:
        """该端口在清单里声明的条目（事件挂到条目上，比一条「全局」更可追）。"""
        for spec in self._config.services:
            if any(port in mode.ports for mode in spec.modes.values()):
                return spec
        return None

    # ------------------------------------------------------------- 内部：平台细节

    def _snapshot_owners(self) -> dict[int, list[ListeningPort]]:
        """一次扫描得到一份端口快照；调用方逐层传参，不跨调用读共享属性。"""
        owners: dict[int, list[ListeningPort]] = {}
        for item in self._ports.list_listening():
            owners.setdefault(item.port, []).append(item)
        return owners

    def _readiness(
        self, spec: ServiceSpec, mode: ModeSpec, owners: dict[int, list[ListeningPort]], pid: int | None
    ) -> str:
        """就绪三态：本条目进程在听 / 端口在听但归属不可证 / 没在听。

        只用 `pid` 相等不够：`dotnet run` 真正监听端口的是 cmd → dotnet → apphost
        链上的孙进程。反过来只看端口在听也不够：残留进程的监听会被误判成自己的
        就绪（`force` 硬起时尤其危险）。

        中间那一态不能省：进程树快照在受限会话里可能看不全（实测只能枚举到 1/10），
        把它当成「没起来」会导致超时误杀活服务；当成「起来了」又会让 `force`
        把别人的端口认成自己的。
        """
        if not mode.ports:
            # 无端口方式（desktop 壳）没有可观察的就绪信号，只能判「我这边的进程还活着」。
            return READY_YES if (pid is not None and self._processes.poll(spec.id) is None) else READY_NO
        if pid is None:
            return READY_NO
        if not all(owners.get(port) for port in mode.ports):
            return READY_NO
        tree = self._processes.descendant_pids(spec.id) | {pid}
        if all(any(owner.pid in tree for owner in owners[port]) for port in mode.ports):
            return READY_YES
        return READY_UNVERIFIED

    @staticmethod
    def _ready_event_text(mode: ModeSpec, *, recheck: bool = False) -> str:
        """就绪事件的文案要跟着启动方式走。

        无端口方式（桌面壳之类）根本没有「监听端口」这回事，一律写「进程在监听」
        会让值班人照着去查端口。实测事件屏里 4 条这样的文案，正好对应两个 GUI 条目
        的启动，它们 `ports` 都是空的。
        """
        if mode.ports:
            if recheck:
                return "复核通过：进程已在监听，状态转 running"
            return "已就绪（本条目进程在监听）"
        if recheck:
            return "复核通过：进程仍在运行，状态转 running"
        return "已就绪（本条目进程存活；这个启动方式不监听端口）"

    @staticmethod
    def _describe_listeners(listeners: list[ListeningPort]) -> str:
        return "、".join(f"PID {item.pid or '?'} {item.process_name or 'Unknown'}" for item in listeners)

    def icon_source(self, service_id: str) -> str:
        """条目默认方式的启动命令。

        「自动出图标」只关心你到底跑的是什么程序，不关心它现在是起是停——
        所以这里不走状态仓，直接查清单。
        """
        return self.icon_target(service_id)[0]

    def icon_target(self, service_id: str) -> tuple[str, str]:
        """自动出图标要的两样东西：启动命令 + 它所在的**工作目录**。

        裸程序名（`DemoApp.exe`）只存在于条目的 `cwd` 里面。只拿命令去控制台
        自己的 CWD 和 PATH 里翻，凡是 `cmd` 只写程序名的条目永远取不到图标——
        这不影响启动，界面只是退化成默认图标，所以一直没被发现。
        """
        spec = self._config.by_id(service_id)
        mode = self._mode_spec(spec, spec.default_mode)
        return mode.cmd, mode.cwd

    def _mode_spec(self, spec: ServiceSpec, mode: str) -> ModeSpec:
        actual = spec.modes.get(mode)
        if actual is None:
            raise AppError(
                CODE_UNKNOWN_MODE,
                f"{spec.label}: 没有启动方式 {mode!r}（可用：{'、'.join(spec.modes)}）",
                field="mode",
            )
        return actual
