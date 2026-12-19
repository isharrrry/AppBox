"""条目用例：起停、就绪判定、看门狗补拉与退避。

全部用假进程与假端口，不碰真实进程 —— 这样 Windows / Linux 上结果一致，
真正需要平台差异的部分（taskkill / killpg）在 adapters 层，另有独立冒烟。
"""

import pytest

from apphub_services_lib.outbound.memory_store import MemoryStore
from apphub_services_lib.services.config import load_config
from apphub.application.shared.errors import (
    CODE_ALREADY_RUNNING,
    CODE_BAD_REQUEST,
    CODE_NOT_FOUND,
    CODE_PORT_IN_USE,
    CODE_STOP_FAILED,
    CODE_UNKNOWN_MODE,
    AppError,
)
from apphub.application.shared.models import STATUS_FAILED, STATUS_RUNNING, STATUS_STARTING, STATUS_STOPPED
from apphub_services_lib.supervisor.usecase import Supervisor
from apphub_services_lib.tests.fakes import FakeClock, FakePorts, FakeProcesses


def _build_stack(tmp_path, *, port_labeler=None):
    """按同一份清单装一套假进程/假端口；`port_labeler` 只在测来源标签时才给。"""
    (tmp_path / "mod-a").mkdir(parents=True)
    path = tmp_path / "services.yaml"
    path.write_text(
        """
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
""",
        encoding="utf-8",
    )
    config = load_config(path, repo_root=tmp_path)
    clock = FakeClock()
    processes = FakeProcesses()
    ports = FakePorts()
    store = MemoryStore(clock=clock)
    for spec in config.services:
        store.update(spec.id, watchdog=spec.watchdog, mode=spec.default_mode)
    supervisor = Supervisor(
        config=config,
        processes=processes,
        ports=ports,
        store=store,
        clock=clock,
        port_labeler=port_labeler,
    )
    return supervisor, processes, ports, store, clock


@pytest.fixture()
def stack(tmp_path):
    return _build_stack(tmp_path)


@pytest.fixture()
def labeled_stack(tmp_path):
    """装了端口来源标签的那套：只有 9999 被认成「调试端口」。"""
    labels = {9999: "调试端口"}
    return _build_stack(tmp_path / "labeled", port_labeler=lambda port: labels.get(port, ""))


def test_start_with_ports_goes_starting_then_running(stack):
    supervisor, processes, ports, store, _ = stack

    view = supervisor.start("mod-a")
    assert view["status"] == STATUS_STARTING
    assert view["pid"] == 4200
    assert processes.started["mod-a"].ports == (5085,)

    # 就绪 = 本条目自己的 PID 在监听（不是「端口有人在听」）。
    ports.listen(5085, pid=4200)
    result = supervisor.tick()
    assert store.state("mod-a").status == STATUS_RUNNING
    assert result["changed"] == [{"service_id": "mod-a", "status": STATUS_RUNNING}]


def test_start_without_ports_is_running_immediately(stack):
    supervisor, _, _, store, _ = stack

    supervisor.set_mode("mod-a", "desktop")
    view = supervisor.start("mod-a")

    # 无端口方式没有可等的东西：拉起且进程在，就当就绪。
    assert view["status"] == STATUS_RUNNING
    assert store.state("mod-a").pid == 4200


def test_port_conflict_blocks_unless_forced(stack):
    supervisor, processes, ports, _, _ = stack
    ports.listen(5085, pid=9999, name="残留进程")

    with pytest.raises(AppError) as info:
        supervisor.start("mod-a")
    assert info.value.code == CODE_PORT_IN_USE
    assert "9999" in info.value.message
    assert "mod-a" not in processes.started

    assert supervisor.start("mod-a", force=True)["status"] in (STATUS_STARTING, STATUS_RUNNING)


def test_double_start_rejected(stack):
    supervisor, _, _, _, _ = stack
    supervisor.start("mod-a")

    with pytest.raises(AppError) as info:
        supervisor.start("mod-a")
    assert info.value.code == CODE_ALREADY_RUNNING


def test_unknown_mode_rejected(stack):
    supervisor, _, _, _, _ = stack
    with pytest.raises(AppError) as info:
        supervisor.set_mode("mod-a", "窗口模式")
    assert info.value.code == CODE_UNKNOWN_MODE


def test_mode_cannot_change_while_running(stack):
    supervisor, _, _, _, _ = stack
    supervisor.start("mod-a")
    with pytest.raises(AppError) as info:
        supervisor.set_mode("mod-a", "desktop")
    assert info.value.code == CODE_ALREADY_RUNNING


def test_stop_returns_to_stopped(stack):
    supervisor, processes, _, store, _ = stack
    supervisor.start("mod-a")

    view = supervisor.stop("mod-a")
    assert view["status"] == STATUS_STOPPED
    assert view["pid"] is None
    assert processes.stopped == ["mod-a"]


def test_exit_is_collected_as_failed(stack):
    supervisor, processes, _, store, _ = stack
    supervisor.start("mod-a")
    processes.pending_exit["mod-a"] = 3

    supervisor.tick()

    state = store.state("mod-a")
    assert state.status == STATUS_FAILED
    assert state.exit_code == 3
    assert state.failures == 1
    assert "退出码 3" in state.last_error


def test_startup_timeout_marks_failed(stack):
    supervisor, _, _, store, clock = stack
    supervisor.start("mod-a")

    clock.advance(31)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.status == STATUS_FAILED
    assert "启动超时" in state.last_error


def test_watchdog_restarts_when_down(stack):
    supervisor, processes, ports, store, clock = stack
    supervisor.set_watchdog("mod-a", True)
    assert store.state("mod-a").status == STATUS_STOPPED

    result = supervisor.tick()
    assert result["watchdog"] == [{"service_id": "mod-a", "backoff_s": 5.0}]
    assert "mod-a" in processes.started
    assert store.state("mod-a").starts == 1
    assert store.state("mod-a").last_watch_reason == "watchdog"


def test_watchdog_respects_backoff(stack):
    supervisor, processes, _, store, clock = stack
    supervisor.set_watchdog("mod-a", True)
    supervisor.tick()  # 第一次补拉，starts=1

    # 还没到下一个周期：不再补拉
    clock.advance(1)
    supervisor.tick()
    assert store.state("mod-a").starts == 1

    # 进程崩了，下一次窗口到点再补
    processes.pending_exit["mod-a"] = 1
    clock.advance(10)
    supervisor.tick()  # 收尸 → failed
    clock.advance(10)
    supervisor.tick()
    assert store.state("mod-a").starts == 2


def test_watchdog_backoff_caps_at_one_minute(stack):
    supervisor, processes, _, store, clock = stack
    supervisor.set_watchdog("mod-a", True)
    store.update("mod-a", failures=10)

    # 第一次开启值守没有「上次动作」可等，立即补拉一次。
    supervisor.tick()
    assert store.state("mod-a").starts == 1

    # 崩掉后被收尸，failures 累加；退避封顶 60 s。
    processes.pending_exit["mod-a"] = 1
    clock.advance(1)
    supervisor.tick()
    assert store.state("mod-a").status == STATUS_FAILED

    clock.advance(58)  # 距上次补拉 59 s，还差一点
    supervisor.tick()
    assert store.state("mod-a").starts == 1

    clock.advance(2)  # 到 61 s，可以补拉
    supervisor.tick()
    assert store.state("mod-a").starts == 2


def test_catalog_marks_declared_and_foreign_ports(stack):
    supervisor, _, ports, _, _ = stack
    ports.listen(5085, pid=777, name="dotnet.exe")
    ports.listen(9999, pid=888, name="docker.exe")

    catalog = supervisor.catalog()
    rows = {row["port"]: row for row in catalog["ports"]}
    assert rows[5085]["declared"] is True
    assert rows[5085]["owner"] == "甲模块"
    # 没装端口标签时清单外仍是「清单外」——这是这条能力的旧行为，不能变。
    assert rows[9999]["declared"] is False
    assert rows[9999]["owner"] == ""
    assert rows[9999]["source"] == "other"


def test_ports_view_separates_service_label_and_unknown(labeled_stack):
    """三档来源必须分得开：界面按 `source` 上三种颜色，混成一档就分不出「谁在受管」。"""
    supervisor, _, ports, _, _ = labeled_stack
    ports.listen(5085, pid=777, name="dotnet.exe")   # 受管清单里的
    ports.listen(9999, pid=888, name="docker.exe")   # 命中端口标签
    ports.listen(7777, pid=999, name="unknown.exe")  # 两样都不沾

    rows = {row["port"]: row for row in supervisor.catalog()["ports"]}
    assert (rows[5085]["source"], rows[5085]["owner"]) == ("service", "甲模块")
    assert (rows[9999]["source"], rows[9999]["owner"]) == ("label", "调试端口")
    assert (rows[7777]["source"], rows[7777]["owner"]) == ("other", "")


def test_declared_port_wins_over_port_label(labeled_stack):
    """同一端口既是受管声明又命中标签时，显示受管条目名：那才是「能起停它」的那条信息。"""
    supervisor, _, ports, _, _ = labeled_stack
    ports.listen(5085, pid=777, name="dotnet.exe")

    # 把 5085 也写进标签规则，模拟「用户给一个受管端口也配了名字」。
    supervisor._port_labeler = lambda port: "用户起的名字"

    rows = {row["port"]: row for row in supervisor.catalog()["ports"]}
    assert (rows[5085]["source"], rows[5085]["owner"]) == ("service", "甲模块")


def test_broken_port_labeler_does_not_break_port_view(stack):
    """标签实现抛异常只该让这一格没名字，不该让整张端口表 500。"""
    supervisor, _, ports, _, _ = stack

    def explode(_port):
        raise RuntimeError("标签源坏了")

    supervisor._port_labeler = explode
    ports.listen(9999, pid=888, name="docker.exe")

    rows = {row["port"]: row for row in supervisor.catalog()["ports"]}
    assert rows[9999]["source"] == "other"
    assert rows[9999]["owner"] == ""


def test_running_entry_without_listening_port_gets_a_portless_row(stack):
    """在跑、但声明的端口一个都没在听：进程屏也要看得见它（`port=None`）。

    desktop 这种「没有端口」的启动方式本来就不监听，只按端口列表的话它起了没起
    在界面上完全不存在。
    """
    supervisor, processes, ports, _, _ = stack
    supervisor.start("mod-a", mode="desktop")

    rows = supervisor.catalog()["ports"]
    ownerless = [row for row in rows if row["port"] is None]
    assert len(ownerless) == 1
    assert ownerless[0]["source"] == "service"
    assert ownerless[0]["owner"] == "甲模块"
    assert ownerless[0]["mode_label"] == "桌面壳"
    assert ownerless[0]["pid"] == processes.alive["mod-a"]


def test_entry_whose_declared_port_is_listening_gets_no_extra_row(stack):
    """端口在听就不补空行：一行都不重复，否则屏幕上同一个条目会占两行。"""
    supervisor, _, ports, _, _ = stack
    # 先起再让它听起来：反过来的话 start 会因为「端口已被占用」被拒（6006）。
    supervisor.start("mod-a", mode="server")
    ports.listen(5085, pid=4200, name="dotnet.exe")
    supervisor.tick()

    rows = supervisor.catalog()["ports"]
    assert [row for row in rows if row["port"] is None] == []
    assert [row["port"] for row in rows] == [5085]


def test_stopped_entry_gets_no_portless_row(stack):
    """没在跑的条目不占位：进程屏是「现在有什么」，不是清单目录。"""
    supervisor, _, _, _, _ = stack

    rows = supervisor.catalog()["ports"]
    assert [row for row in rows if row["port"] is None] == []


def test_shutdown_stops_all_children(stack):
    supervisor, processes, _, _, _ = stack
    supervisor.start("mod-a")
    supervisor.shutdown()
    assert processes.stopped == ["mod-a"]


def test_manual_stop_pauses_watchdog(stack):
    """手动停止必须压住看门狗：点停止后不能被下一轮 tick 拉回来。"""
    supervisor, processes, ports, store, clock = stack
    supervisor.set_watchdog("mod-a", True)
    supervisor.tick()  # 值守拉起一次
    assert store.state("mod-a").status == STATUS_STARTING

    view = supervisor.stop("mod-a")
    assert view["status"] == STATUS_STOPPED
    assert view["watchdog"] is True          # 开关还开着
    assert view["watch_suppressed"] is True  # 但已被手动停止压住

    clock.advance(120)
    result = supervisor.tick()
    assert result["watchdog"] == []          # 没有被拉起
    assert store.state("mod-a").status == STATUS_STOPPED

    # 手动启动是「我要它跑」的显式表达，恢复值守。
    supervisor.start("mod-a")
    assert store.state("mod-a").watch_suppressed is False


def test_reopening_watchdog_clears_suppression(stack):
    supervisor, processes, _, store, _ = stack
    supervisor.set_watchdog("mod-a", True)
    store.update("mod-a", status=STATUS_STOPPED, pid=None, watch_suppressed=True)

    supervisor.set_watchdog("mod-a", False)
    assert store.state("mod-a").watch_suppressed is True  # 关掉不动它
    supervisor.set_watchdog("mod-a", True)
    assert store.state("mod-a").watch_suppressed is False


def test_stop_failure_does_not_claim_stopped(stack):
    """杀不死时必须回 6009 并保留 PID，不能谎报 stopped。"""
    supervisor, processes, _, store, _ = stack
    supervisor.start("mod-a")
    processes.fail_stop.add("mod-a")

    with pytest.raises(AppError) as info:
        supervisor.stop("mod-a")
    assert info.value.code == CODE_STOP_FAILED
    state = store.state("mod-a")
    assert state.status == STATUS_FAILED
    assert state.pid == 4200
    assert "未能终止" in state.last_error


def test_force_start_does_not_claim_foreign_listener_ready(stack):
    """端口被残留进程占着时强制启动，不能把别人的监听算成自己的就绪。"""
    supervisor, _, ports, store, _ = stack
    ports.listen(5085, pid=9999, name="残留进程")

    supervisor.start("mod-a", force=True)

    # 端口在听，但 PID 不是自己的 → 仍是 starting，不是 running。
    assert store.state("mod-a").status == STATUS_STARTING
    assert supervisor.service("mod-a")["ready"] is False
    assert supervisor.service("mod-a")["listen"][0]["ours"] is False

    # 自己的进程真的起来（PID 换成 4200）才算就绪。
    ports.listen(5085, pid=4200)
    supervisor.tick()
    assert store.state("mod-a").status == STATUS_RUNNING


def test_startup_timeout_kills_stuck_process(stack):
    """超时后必须杀掉进程：留着它会让看门狗每轮对着活进程空转。"""
    supervisor, processes, _, store, clock = stack
    supervisor.start("mod-a")

    clock.advance(31)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.status == STATUS_FAILED
    assert state.pid is None
    assert "mod-a" in processes.stopped


def test_tick_isolates_one_bad_entry(stack):
    """单个条目抛异常不能中断整轮巡检。"""
    supervisor, processes, ports, store, clock = stack
    supervisor.set_watchdog("mod-a", True)

    original = supervisor._watch

    def boom(*args, **kwargs):
        raise RuntimeError("模拟单条目故障")

    supervisor._watch = boom  # type: ignore[method-assign]
    result = supervisor.tick()
    assert result["errors"] and result["errors"][0]["service_id"] == "mod-a"
    supervisor._watch = original  # type: ignore[method-assign]


def test_stop_failure_also_suppresses_watchdog(stack):
    """停止失败（6009）也要压住值守 —— 用户已经表达「别跑」，不能再被拉回来。"""
    supervisor, processes, _, store, clock = stack
    supervisor.start("mod-a")
    supervisor.set_watchdog("mod-a", True)
    processes.fail_stop.add("mod-a")

    with pytest.raises(AppError):
        supervisor.stop("mod-a")
    assert store.state("mod-a").watch_suppressed is True

    clock.advance(120)
    result = supervisor.tick()
    assert result["watchdog"] == []
    assert store.state("mod-a").status == STATUS_FAILED


def test_same_port_two_listeners_counts_ours(stack):
    """同端口两个监听者（自己 + 残留）：任一听众是我方进程就算就绪。

    上一轮这里按端口去重，结论取决于扫描行序 —— 同一次启动两次跑能给出相反答案。
    """
    supervisor, processes, ports, store, _ = stack
    supervisor.start("mod-a")
    processes.trees["mod-a"] = {5001}
    ports.listen(5085, pid=9999, name="残留进程")
    ports.listen(5085, pid=5001, name="Demo.Server.exe")

    supervisor.tick()

    assert store.state("mod-a").status == STATUS_RUNNING
    view = supervisor.service("mod-a")
    assert [item["ours"] for item in view["listen"]] == [False, True]
    assert len(view["listen"]) == 2


def test_same_port_ours_listed_first_also_counts(stack):
    """行序反过来（我方在前、残留在后）也必须判就绪。

    上一条用例只覆盖「残留在前」一种扫描顺序；按端口取第一条的实现能骗过它。
    """
    supervisor, processes, ports, store, _ = stack
    supervisor.start("mod-a")
    processes.trees["mod-a"] = {5001}
    ports.listen(5085, pid=5001, name="Demo.Server.exe")
    ports.listen(5085, pid=9999, name="残留进程")

    supervisor.tick()

    assert store.state("mod-a").status == STATUS_RUNNING
    view = supervisor.service("mod-a")
    assert [item["ours"] for item in view["listen"]] == [True, False]


def test_unverified_timeout_keeps_process(stack):
    """端口在听但证不出归属：超时也不杀进程（误杀比假绿贵得多）。"""
    supervisor, processes, ports, store, clock = stack
    ports.listen(5085, pid=9999, name="残留进程")
    supervisor.start("mod-a", force=True)
    assert store.state("mod-a").status == STATUS_STARTING

    clock.advance(31)
    supervisor.tick()

    state = store.state("mod-a")
    assert state.status == STATUS_FAILED
    assert state.pid == 4200            # 进程保留，交给人确认
    assert "mod-a" not in processes.stopped
    assert "归属" in state.last_error


def test_no_port_mode_clears_failures(stack):
    """无端口方式就绪后 failures 必须清零，否则退避一路涨到封顶再不回落。"""
    supervisor, _, _, store, _ = stack
    supervisor.set_mode("mod-a", "desktop")
    store.update("mod-a", failures=3)

    view = supervisor.start("mod-a")

    assert view["status"] == STATUS_RUNNING
    assert store.state("mod-a").failures == 0


def test_restart_after_failed_with_pid_stops_first(stack):
    """failed 且 PID 还在（停止失败/卡死）时，restart 必须先停，不能「假装重启」。"""
    supervisor, processes, _, store, _ = stack
    supervisor.start("mod-a")
    store.update("mod-a", status=STATUS_FAILED, pid=4200)

    view = supervisor.restart("mod-a")

    assert "mod-a" in processes.stopped
    assert view["status"] == STATUS_STARTING
    assert store.state("mod-a").starts == 2


def test_unknown_service_id_is_not_found(stack):
    """未知条目回 6001（不是 6007 清单不可解析）。"""
    supervisor, _, _, _, _ = stack
    with pytest.raises(AppError) as info:
        supervisor.start("mod-不存在")
    assert info.value.code == 6001


# --------------------------------------------------------------- 分组批量


@pytest.fixture()
def group_stack(tmp_path):
    """两个条目同组（甲组）、一个在乙组，用来验证批量只动本组。"""
    for name in ("mod-a", "mod-b", "mod-c"):
        (tmp_path / name).mkdir()
    path = tmp_path / "services.yaml"
    path.write_text(
        """
tick_interval_s: 3
services:
  - id: g-a
    label: 甲
    group: 甲组
    interval_s: 5
    startup_timeout_s: 30
    default_mode: server
    modes:
      server:
        label: 甲服务
        cwd: mod-a
        cmd: dotnet run
        ports: [5085]
  - id: g-b
    label: 乙
    group: 甲组
    interval_s: 5
    startup_timeout_s: 30
    default_mode: server
    modes:
      server:
        label: 乙服务
        cwd: mod-b
        cmd: dotnet run
        ports: [5086]
  - id: other
    label: 丙
    group: 乙组
    interval_s: 5
    startup_timeout_s: 30
    default_mode: server
    modes:
      server:
        label: 丙服务
        cwd: mod-c
        cmd: dotnet run
        ports: [5087]
""",
        encoding="utf-8",
    )
    config = load_config(path, repo_root=tmp_path)
    clock = FakeClock()
    processes = FakeProcesses()
    ports = FakePorts()
    store = MemoryStore(clock=clock)
    for spec in config.services:
        store.update(spec.id, watchdog=spec.watchdog, mode=spec.default_mode)
    supervisor = Supervisor(config=config, processes=processes, ports=ports, store=store, clock=clock)
    return supervisor, processes, ports, store, clock


def test_group_start_starts_all_and_skips_running(group_stack):
    """整组启动：已跑起来的记 skipped（不是 failed），其余真的拉起来。"""
    supervisor, _, _, store, _ = group_stack
    supervisor.start("g-a")

    result = supervisor.group_action("甲组", "start")

    assert result["total"] == 2
    assert result["ok"] == ["g-b"]
    assert [item["service_id"] for item in result["skipped"]] == ["g-a"]
    assert result["failed"] == []
    assert store.state("g-b").status == STATUS_STARTING
    # 别的组一个都不许动
    assert store.state("other").status == STATUS_STOPPED


def test_group_stop_skips_not_running(group_stack):
    """整组停止：本来就没跑的记 skipped，否则「一键停止」会把空闲报成失败。"""
    supervisor, _, _, store, _ = group_stack
    supervisor.start("g-a")

    result = supervisor.group_action("甲组", "stop")

    assert result["ok"] == ["g-a"]
    assert [item["service_id"] for item in result["skipped"]] == ["g-b"]
    assert store.state("g-a").status == STATUS_STOPPED
    assert store.state("g-a").watch_suppressed is True


def test_group_restart_runs_both(group_stack):
    supervisor, _, _, store, _ = group_stack
    supervisor.start("g-a")

    result = supervisor.group_action("甲组", "restart")

    assert sorted(result["ok"]) == ["g-a", "g-b"]
    assert store.state("g-a").starts == 2
    assert store.state("g-b").starts == 1


def test_group_action_isolates_one_failure(group_stack):
    """一条拉不起来，不影响同组其余条目。"""
    supervisor, processes, _, store, _ = group_stack
    processes.fail_next["g-b"] = "模拟拉起失败"

    result = supervisor.group_action("甲组", "start")

    assert result["ok"] == ["g-a"]
    assert [item["service_id"] for item in result["failed"]] == ["g-b"]
    assert "模拟拉起失败" in result["failed"][0]["message"]
    assert store.state("g-a").status == STATUS_STARTING


def test_group_unknown_group_is_not_found(group_stack):
    supervisor, _, _, _, _ = group_stack
    with pytest.raises(AppError) as info:
        supervisor.group_action("不存在组", "start")
    assert info.value.code == CODE_NOT_FOUND
    assert "甲组" in info.value.message


def test_group_bad_action_is_bad_request(group_stack):
    supervisor, _, _, _, _ = group_stack
    with pytest.raises(AppError) as info:
        supervisor.group_action("甲组", "kill")
    assert info.value.code == CODE_BAD_REQUEST
