"""重启接续：控制台重启后要认出「还在跑的进程」，而不是全部显示已停止。

两组测试各管一头：
- **真进程**（`ProcessSupervisor` + 真平台）：落盘记录能不能把还有气的进程认回来，
  以及「PID 被复用」「进程已退」这两条必须拒认的路径；
- **假进程**（`Supervisor.recover`）：认回来之后的状态归并，以及最关键的一条
  ——接续来的进程超时也**不许杀**（那不是本轮 spawn 的东西）。
"""

import json
import os
import sys

import pytest

from apphub_services_lib.outbound.memory_store import MemoryStore
from apphub_services_lib.outbound.platform import make_platform
from apphub_services_lib.outbound.process import ProcessSupervisor
from apphub_services_lib.services.config import load_config
from apphub.application.shared.models import (
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_STARTING,
    STATUS_STOPPED,
    ModeSpec,
)
from apphub_services_lib.supervisor.usecase import Supervisor
from apphub_services_lib.tests.fakes import FakeClock, FakePorts, FakeProcesses

# --------------------------------------------------------------- 真进程


def _sleeper(tmp_path):
    """起一个会睡 30 秒的真子进程；测试结束时由调用方停掉它。"""
    script = tmp_path / "sleep.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    spec = ModeSpec(
        key="run",
        label="睡一会儿",
        cwd=str(tmp_path),
        cmd=f'"{sys.executable}" "{script}"',
        ports=(),
    )
    supervisor = ProcessSupervisor(
        make_platform(), tmp_path / "logs", runstate_path=tmp_path / "runstate.json"
    )
    child, spawned = supervisor.start("sleepy", spec)
    assert spawned is True
    return supervisor, child


def _records(tmp_path):
    return json.loads((tmp_path / "runstate.json").read_text(encoding="utf-8"))["services"]


def test_spawned_process_is_written_to_runstate(tmp_path):
    supervisor, child = _sleeper(tmp_path)
    try:
        items = _records(tmp_path)
        assert len(items) == 1
        item = items[0]
        assert item["service_id"] == "sleepy"
        assert item["mode"] == "run"
        assert item["pid"] == child.pid
        # 创建时刻是认领的唯一凭据，缺了这条记录就没有意义。
        assert item["created_at"] > 0
    finally:
        supervisor.stop("sleepy", grace_s=1.0)


def test_new_supervisor_adopts_live_process_and_can_still_stop_it(tmp_path):
    first, child = _sleeper(tmp_path)
    record = _records(tmp_path)[0]
    # 模拟控制台重启：换一个实例，内存里什么都没有，只剩磁盘上那条记录。
    second = ProcessSupervisor(
        make_platform(), tmp_path / "logs", runstate_path=tmp_path / "runstate.json"
    )
    try:
        adopted = second.adopt(record)
        assert adopted is not None
        assert adopted.pid == child.pid
        assert adopted.adopted is True
        assert second.poll("sleepy") is None, "认回来的进程应当是活的"
        assert child.pid in second.descendant_pids("sleepy")
        # 认领来的句柄没有 Popen，但停止能力必须还在——否则「恢复了显示却停不掉」。
        assert second.stop("sleepy", grace_s=2.0) is True
        # 句柄已经摘掉了，`poll` 这时答的是「没有句柄」而不是「还活着」，
        # 所以「停干净了没有」要看平台，不能看 poll。
        assert not make_platform().processes.is_alive(child.pid)
        assert second.load_runstate() == [], "停干净之后记录里不该再留着它"
    finally:
        first.stop("sleepy", grace_s=1.0)


def test_adopt_refuses_pid_whose_creation_time_differs(tmp_path):
    """PID 被复用：创建时刻对不上就不能认。"""
    first, child = _sleeper(tmp_path)
    record = _records(tmp_path)[0]
    tampered = {**record, "created_at": float(record["created_at"]) - 999.0}
    second = ProcessSupervisor(make_platform(), tmp_path / "logs")
    try:
        assert second.adopt(tampered) is None
    finally:
        first.stop("sleepy", grace_s=1.0)


def test_adopt_refuses_dead_process(tmp_path):
    first, _ = _sleeper(tmp_path)
    record = _records(tmp_path)[0]
    first.stop("sleepy", grace_s=2.0)

    second = ProcessSupervisor(make_platform(), tmp_path / "logs")
    assert second.adopt(record) is None


def test_adopt_refuses_record_without_creation_time(tmp_path):
    """没有创建时刻就无法排除 PID 复用：宁可不认，也不能认错。"""
    supervisor = ProcessSupervisor(make_platform(), tmp_path / "logs")
    record = {"service_id": "x", "mode": "run", "pid": os.getpid()}
    assert supervisor.adopt(record) is None


def test_broken_runstate_file_is_ignored(tmp_path):
    path = tmp_path / "runstate.json"
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    assert ProcessSupervisor(make_platform(), tmp_path / "logs", runstate_path=path).load_runstate() == []


def test_runstate_with_unknown_version_is_ignored(tmp_path):
    path = tmp_path / "runstate.json"
    path.write_text('{"version": 99, "services": [{"service_id": "a"}]}', encoding="utf-8")
    assert ProcessSupervisor(make_platform(), tmp_path / "logs", runstate_path=path).load_runstate() == []


def test_stop_all_writes_an_empty_runstate(tmp_path):
    """停干净之后记录必须清空：否则下次启动会去认领一批早已不存在的 PID。"""
    supervisor, _ = _sleeper(tmp_path)
    supervisor.stop("sleepy", grace_s=2.0)
    assert _records(tmp_path) == []


# --------------------------------------------------------------- 假进程：状态归并

BASELINE = """
tick_interval_s: 3
services:
  - id: mod-a
    label: 甲模块
    group: 演示
    interval_s: 5
    startup_timeout_s: 30
    default_mode: server
    modes:
      server:
        label: 浏览器宿主
        cwd: mod-a
        cmd: dotnet run
        ports: [5085]
      desktop:
        label: 桌面壳
        cwd: mod-a
        cmd: dotnet run --project Desktop
"""


def _stack(tmp_path):
    (tmp_path / "mod-a").mkdir(parents=True)
    path = tmp_path / "services.yaml"
    path.write_text(BASELINE, encoding="utf-8")
    config = load_config(path, repo_root=tmp_path)
    clock = FakeClock()
    processes = FakeProcesses()
    ports = FakePorts()
    store = MemoryStore(clock=clock)
    for spec in config.services:
        store.update(spec.id, watchdog=spec.watchdog, mode=spec.default_mode)
    supervisor = Supervisor(
        config=config, processes=processes, ports=ports, store=store, clock=clock
    )
    return supervisor, processes, ports, store, clock


def _record(service_id="mod-a", mode="server", pid=7001, created=1.0, started=2.0):
    return {
        "service_id": service_id,
        "mode": mode,
        "pid": pid,
        "created_at": created,
        "started_at": started,
    }


def test_recover_marks_adopted_process_running_when_port_is_ours(tmp_path):
    supervisor, processes, ports, store, _ = _stack(tmp_path)
    ports.listen(5085, pid=7001, name="dotnet.exe")
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}

    result = supervisor.recover()

    assert [item["pid"] for item in result["restored"]] == [7001]
    state = store.state("mod-a")
    assert state.status == STATUS_RUNNING
    assert state.pid == 7001
    assert state.adopted is True
    # 启动时刻来自记录（wall clock），不是「现在」。
    assert state.started_at == 2.0


def test_recover_keeps_starting_when_port_is_not_listening_yet(tmp_path):
    supervisor, processes, _, store, _ = _stack(tmp_path)
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}

    supervisor.recover()

    assert store.state("mod-a").status == STATUS_STARTING


def test_recover_treats_desktop_mode_as_ready_without_ports(tmp_path):
    """无端口方式（桌面壳）没有可观察的就绪信号：进程活着就是就绪。"""
    supervisor, processes, _, store, _ = _stack(tmp_path)
    processes.runstate = [_record(mode="desktop")]
    processes.adopt_ok = {"mod-a"}

    supervisor.recover()

    assert store.state("mod-a").status == STATUS_RUNNING


def test_recover_skips_record_whose_process_is_gone(tmp_path):
    supervisor, processes, _, store, _ = _stack(tmp_path)
    processes.runstate = [_record()]
    processes.adopt_ok = set()  # 假进程替身据此模拟「进程已退 / PID 被复用」

    result = supervisor.recover()

    assert result["restored"] == []
    assert len(result["dropped"]) == 1
    assert store.state("mod-a").status == STATUS_STOPPED


def test_recover_skips_record_for_service_removed_from_manifest(tmp_path):
    supervisor, processes, _, _, _ = _stack(tmp_path)
    processes.runstate = [_record(service_id="gone")]
    processes.adopt_ok = {"gone"}

    result = supervisor.recover()

    assert result["restored"] == []
    assert "清单里已没有这个条目" in result["dropped"][0]["reason"]


def test_adopted_process_is_never_killed_after_startup_timeout(tmp_path):
    """接续来的进程超时也绝不杀：它不是本轮 spawn 的东西。

    这条是这次改动的安全底线——把一个不认识的历史进程当成自己的失败品杀掉，
    代价可能是关掉别人的常驻服务。
    """
    supervisor, processes, _, store, clock = _stack(tmp_path)
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()
    assert store.state("mod-a").status == STATUS_STARTING

    clock.advance(31)  # 超过 startup_timeout_s=30
    supervisor.tick()

    state = store.state("mod-a")
    assert state.status == STATUS_FAILED
    assert "mod-a" not in processes.stopped, "接续来的进程不许杀"
    assert state.pid == 7001, "进程还在，PID 不该被清掉"
    assert "进程已保留" in state.last_error


def test_manual_start_after_recover_resumes_normal_handling(tmp_path):
    """用户重新启动该条目后，它就不再是「接续的」，恢复正常超时语义。"""
    supervisor, processes, ports, store, _ = _stack(tmp_path)
    ports.listen(5085, pid=7001, name="dotnet.exe")
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()

    supervisor.stop("mod-a")

    assert store.state("mod-a").adopted is False
    assert store.state("mod-a").status == STATUS_STOPPED


def test_adopted_timeout_suspends_watchdog_instead_of_flapping(tmp_path):
    """接续进程超时 + 值守开着，不得每轮在 failed↔starting 之间翻转。

    翻转的成因：`_watch` 去补拉 → 命中「已有活句柄」分支把状态改回 starting，
    而 `started_mono` 从不刷新 → 下一轮又超时。结果是状态永久抖动，
    每轮还刷三条事件，300 条环形缓冲约五分钟被冲空。
    """
    supervisor, processes, _, store, clock = _stack(tmp_path)
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()
    store.update("mod-a", watchdog=True)

    clock.advance(31)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.status == STATUS_FAILED
    assert state.watch_suppressed is True, "接续进程超时要暂停值守，否则会反复补拉"
    assert state.pid == 7001

    # 再跑三轮：状态必须钉在 failed，既不许翻转也不许重新拉起。
    for _ in range(3):
        clock.advance(31)
        supervisor.tick()
        assert store.state("mod-a").status == STATUS_FAILED
        assert store.state("mod-a").pid == 7001
    assert "mod-a" not in processes.started, "接续的进程不该被当成新启动"


def test_adopted_process_death_is_not_reported_as_clean_exit(tmp_path):
    """接续进程死了，退出码无从得知——不能记成「正常结束 0」还把退避清零。"""
    supervisor, processes, ports, store, _ = _stack(tmp_path)
    ports.listen(5085, pid=7001, name="dotnet.exe")
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()
    assert store.state("mod-a").status == STATUS_RUNNING

    # 接续句柄没有 Popen，`poll()` 只能回「不在了」。
    processes.pending_exit["mod-a"] = 0
    supervisor.tick()

    state = store.state("mod-a")
    assert state.status == STATUS_FAILED, "未知退出码不能算干净退出"
    assert state.exit_code is None
    assert state.adopted is False
    assert "退出码未知" in state.last_error


def test_shutdown_stops_own_children_but_keeps_adopted_ones(tmp_path):
    """关控制台只带走本轮拉起的；接续来的进程要继续活着，否则接续永远没意义。"""
    supervisor, processes, _, _, _ = _stack(tmp_path)
    processes.alive["mod-a"] = 7001
    processes.adopted_ids = {"mod-a"}
    processes.alive["mod-b"] = 7002  # 本轮拉起的

    supervisor.shutdown()

    assert "mod-b" in processes.stopped, "本轮拉起的必须停掉，不留孤儿"
    assert "mod-a" not in processes.stopped, "接续来的不能一起带走"


def test_reopening_watchdog_allows_immediate_retry(tmp_path):
    """关掉再打开值守应当立刻允许补拉，而不是还卡在上一个退避周期里。"""
    supervisor, processes, _, store, clock = _stack(tmp_path)
    store.update(
        "mod-a",
        status=STATUS_FAILED,
        watchdog=True,
        failures=1,
        last_watch_mono=clock(),
        last_watch_at=1.0,
    )
    supervisor.set_watchdog("mod-a", False)
    supervisor.set_watchdog("mod-a", True)

    before = dict(processes.started)
    supervisor.tick()

    assert set(processes.started) - set(before), "重新打开值守后第一轮就该补拉"


def test_watchdog_retry_on_live_adopted_handle_suppresses_again(tmp_path):
    """恢复值守后又补拉一次：命中「接续句柄还活着」，必须再压回去。

    否则状态不再翻转，但事件会以「1 条 / 2×interval」持续刷（300 条缓冲约一小时
    被冲空），而且「值守已暂停（接续进程未就绪）」会被覆写成「先停止再启动」，
    用户以为恢复值守成功了，实际它一次也不可能成功。
    """
    supervisor, processes, _, store, clock = _stack(tmp_path)
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()
    store.update("mod-a", watchdog=True)

    clock.advance(31)
    supervisor.tick()
    assert store.state("mod-a").watch_suppressed is True

    # 用户手动恢复值守：这一轮允许它去试，试不通就得如实再压回去。
    supervisor.set_watchdog("mod-a", True)
    assert store.state("mod-a").watch_suppressed is False

    clock.advance(31)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.watch_suppressed is True, "补拉永远不可能成功，不能按退避无限重试"
    assert "值守已暂停" in state.last_watch_reason

    # 再跑几轮：事件不该继续刷（每轮都调一次补拉就是这里要防的）。
    errors_before = len([e for e in store.events(limit=200) if e.get("kind") == "error"])
    for _ in range(3):
        clock.advance(31)
        supervisor.tick()
    errors_after = len([e for e in store.events(limit=200) if e.get("kind") == "error"])
    assert errors_after == errors_before, "压回去之后不该再补拉、不该再刷错误事件"


def test_suppressed_adopted_process_death_is_detected_and_watchdog_recovers(tmp_path):
    """压回值守之后接续进程死掉，必须被发现——否则「进程没了还一直暂停」。

    这是「一次压回」的代价：`_collect` 原来只对 starting/running 跑，于是
    failed+pid 的条目再没人 poll，`adopted` 与 `watch_suppressed` 会永久挂着，
    界面还一直显示「进程已保留」。
    """
    supervisor, processes, _, store, clock = _stack(tmp_path)
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()
    store.update("mod-a", watchdog=True)

    clock.advance(31)
    supervisor.tick()
    supervisor.set_watchdog("mod-a", True)
    clock.advance(31)
    supervisor.tick()
    assert store.state("mod-a").watch_suppressed is True

    # 接续的那个进程死了。先关值守，单独观察「发现死亡」这一步
    # （开着的话同一轮就会把新进程拉起来，看不出收尸本身）。
    processes.alive.pop("mod-a", None)
    processes.pending_exit["mod-a"] = 0
    store.update("mod-a", watchdog=False)

    clock.advance(31)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.adopted is False, "接续的进程死了必须被发现"
    assert state.pid is None
    assert "退出码未知" in state.last_error
    # 进程已经没了，暂停就没有意义了：值守必须恢复，之后才能真正补拉。
    assert state.watch_suppressed is False

    store.update("mod-a", watchdog=True)
    clock.advance(31)
    supervisor.tick()
    assert store.state("mod-a").status in (STATUS_STARTING, STATUS_RUNNING), "值守应能正常补拉"


def test_failed_entry_with_live_pid_turns_running_when_port_appears(tmp_path):
    """超时判 failed 但保留着进程：端口后来真起来了要靠复核转 running。"""
    supervisor, processes, ports, store, clock = _stack(tmp_path)
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()  # 端口没在听 → starting

    clock.advance(31)
    supervisor.tick()
    assert store.state("mod-a").status == STATUS_FAILED

    # 进程还在，端口这次真的起来了。
    ports.listen(5085, pid=7001, name="dotnet.exe")
    clock.advance(5)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.status == STATUS_RUNNING
    assert state.watch_suppressed is False


def test_failed_entry_with_live_pid_does_not_re_judge_timeout_every_tick(tmp_path):
    """failed+pid 的条目每轮只做就绪复核，不得重复判超时刷事件。"""
    supervisor, processes, _, store, clock = _stack(tmp_path)
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()
    clock.advance(31)
    supervisor.tick()
    assert store.state("mod-a").status == STATUS_FAILED
    failures_after_timeout = store.state("mod-a").failures

    for _ in range(3):
        clock.advance(31)
        supervisor.tick()

    state = store.state("mod-a")
    assert state.failures == failures_after_timeout, "重复判超时会把 failures 一直加"
    assert state.status == STATUS_FAILED


def test_stop_failure_entry_is_not_resurrected_after_process_dies(tmp_path):
    """用户点了停止（但没杀干净），进程后来自己死了——不能被看门狗拉回来。

    这是「接续进程死了就解压值守」的边界：那个解压只该用于「接续但没就绪」，
    不该用于「用户已经明确要它停」。
    """
    from apphub.application.shared.errors import AppError

    supervisor, processes, ports, store, clock = _stack(tmp_path)
    ports.listen(5085, pid=7001, name="dotnet.exe")
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()
    store.update("mod-a", watchdog=True)

    processes.fail_stop.add("mod-a")
    with pytest.raises(AppError):
        supervisor.stop("mod-a")

    state = store.state("mod-a")
    assert state.watch_suppressed is True
    # 用户已经表达「别跑」，它就不再算「接续来的」。
    assert state.adopted is False

    # 进程后来自己死了。
    processes.alive.pop("mod-a", None)
    processes.pending_exit["mod-a"] = 0
    clock.advance(31)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.watch_suppressed is True, "用户要求停掉的，不许被值守拉起"
    assert state.pid is None, "进程死透后句柄必须清掉"
    assert state.status in (STATUS_STOPPED, STATUS_FAILED)


def test_stop_failure_does_not_flood_events_when_watchdog_is_reopened(tmp_path):
    """6009 之后重开值守：补拉必然撞「已有活句柄」，不能再按退避无限刷事件。

    6003 的拒因来自句柄（`Child.adopted` 仍为真），而 `state.adopted` 在 6009 时
    已被清成 False —— 两边判据不一致就会退化成「每 interval 刷一条补拉失败」。
    """
    from apphub.application.shared.errors import AppError

    supervisor, processes, _, store, clock = _stack(tmp_path)
    # 故意不让端口在听：否则复核会（正确地）把这个还在监听的进程转回 running，
    # 就测不到「补拉被拒」这条路径了。
    processes.runstate = [_record()]
    processes.adopt_ok = {"mod-a"}
    supervisor.recover()
    store.update("mod-a", watchdog=True)

    processes.fail_stop.add("mod-a")
    with pytest.raises(AppError):
        supervisor.stop("mod-a")
    assert store.state("mod-a").adopted is False, "用户要求停，就不再算接续来的"

    supervisor.set_watchdog("mod-a", True)  # 用户重开值守
    clock.advance(31)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.watch_suppressed is True, "补拉不可能成功，第一轮就要压回去"

    errors_before = len([e for e in store.events(limit=300) if e.get("kind") == "error"])
    for _ in range(5):
        clock.advance(31)
        supervisor.tick()
    errors_after = len([e for e in store.events(limit=300) if e.get("kind") == "error"])
    assert errors_after == errors_before, "压回之后不该再补拉、不该再刷错误事件"


class _LivePassthrough:
    """只回答「pid 活着、创建时刻是 100」的假平台，够 `adopt()` 认领用。"""

    class processes:
        is_alive = staticmethod(lambda pid: True)
        start_time_of = staticmethod(lambda pid: 100.0)
        descendant_pids = staticmethod(lambda pid: {pid})


def test_runstate_keeps_unclaimed_records_while_claiming(tmp_path):
    """认领阶段每成功一条都会落盘：落盘必须带上还没处理的那些。

    少了它们，中途崩一次（或认领时抛异常）就等于把剩余条目永久踢出接续名单
    ——进程仍在跑，界面却显示「已停止」，停止/重启还被拒 6004。
    """
    supervisor = ProcessSupervisor(
        _LivePassthrough(), tmp_path / "logs", runstate_path=tmp_path / "runstate.json"
    )
    keep = {"service_id": "keep", "mode": "run", "pid": 11, "created_at": 100.0, "started_at": 1.0}
    claim = {"service_id": "claim", "mode": "run", "pid": 22, "created_at": 100.0, "started_at": 1.0}

    supervisor.begin_recover([keep, claim])
    assert supervisor.adopt(claim) is not None

    items = _records(tmp_path)
    assert {item["service_id"] for item in items} == {"keep", "claim"}

    supervisor.end_recover()
    items = _records(tmp_path)
    # 收尾后只留真正认领回来的那条（没认回的就是进程已经没了）。
    assert {item["service_id"] for item in items} == {"claim"}
