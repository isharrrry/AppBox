"""停止中断安全：先落盘“待停止”再摘句柄，重启后仍能认出进程并完成停止。"""

import json

from apphub_services_lib.outbound.memory_store import MemoryStore
from apphub_services_lib.outbound.process import ProcessSupervisor
from apphub_services_lib.services.config import load_config
from apphub.application.shared.models import STATUS_RUNNING, STATUS_STOPPED
from apphub_services_lib.supervisor.usecase import Supervisor
from apphub_services_lib.tests.fakes import FakeClock, FakePorts, FakeProcesses


def _config(tmp_path):
    path = tmp_path / "services.yaml"
    path.write_text(
        "services:\n"
        "  - id: svc\n"
        "    label: 服务\n"
        "    group: 演示\n"
        "    modes:\n"
        "      run:\n"
        "        cwd: .\n"
        "        cmd: python svc.py\n",
        encoding="utf-8",
    )
    return load_config(path, repo_root=tmp_path)


class _StoppingFake(FakeProcesses):
    """多记一笔 begin_stop 调用顺序，证明它在 detach 之前发生。"""

    def __init__(self):
        super().__init__()
        self.begin_calls: list[str] = []
        self.events: list[str] = []

    def begin_stop(self, service_id):
        self.begin_calls.append(service_id)
        self.events.append(f"begin:{service_id}")
        return True

    def detach(self, service_id):
        self.events.append(f"detach:{service_id}")
        return super().detach(service_id)


def _supervisor(config, processes, store):
    return Supervisor(
        config=config,
        processes=processes,
        ports=FakePorts(),
        store=store,
        platform=object(),
        clock=FakeClock(),
    )


def test_begin_stop_happens_before_detach(tmp_path):
    config = _config(tmp_path)
    store = MemoryStore()
    processes = _StoppingFake()
    sup = _supervisor(config, processes, store)
    sup.start("svc")

    sup.stop("svc")
    assert processes.begin_calls == ["svc"]
    assert processes.events.index("begin:svc") < processes.events.index("detach:svc")
    assert store.state("svc").status == STATUS_STOPPED


def test_begin_stop_failure_keeps_handle_and_running_state(tmp_path):
    config = _config(tmp_path)
    store = MemoryStore()
    processes = _StoppingFake()
    processes.begin_stop = lambda service_id: False  # 落盘失败
    sup = _supervisor(config, processes, store)
    sup.start("svc")

    try:
        sup.stop("svc")
        raise AssertionError("落盘失败时应拒绝停止")
    except Exception as exc:
        assert "停止意图无法写入" in str(exc)
    assert processes.detached == [], "落盘失败不能先摘句柄"
    assert "svc" in processes.alive


def test_recover_completes_interrupted_stop_without_restarting(tmp_path):
    """模拟上次 stop 在 detach 后、terminate 前崩溃：runstate 里留下 stopping 记录。"""
    config = _config(tmp_path)
    store = MemoryStore()
    processes = FakeProcesses()
    processes.runstate = [
        {
            "service_id": "svc",
            "mode": "run",
            "pid": 4321,
            "created_at": 1000.0,
            "started_at": 1000.0,
            "stopping": True,
        }
    ]
    processes.adopt_ok = {"svc"}

    sup = _supervisor(config, processes, store)
    result = sup.recover()
    assert result["stopped"] == [{"service_id": "svc", "ok": True}]
    assert "svc" in processes.stopped
    assert store.state("svc").status == STATUS_STOPPED, "待停止记录绝不能再被拉起"
    assert result["restored"] == []


def test_process_supervisor_begin_stop_persists_stopping_flag(tmp_path):
    """真实落盘形状：begin_stop 写 stopping=true；detach 后记录仍在；terminate 才清掉。"""
    runstate = tmp_path / "runstate.json"
    processes = ProcessSupervisor(object(), tmp_path / "logs", runstate_path=runstate)
    # 手工塞一个可落盘的句柄，不依赖真进程：只要 pid 与创建时刻都有。
    from apphub_services_lib.outbound.process import Child

    child = Child(
        service_id="svc",
        mode="run",
        popen=None,
        log_path=tmp_path / "svc.log",
        log_file=None,
        started_at=100.0,
        adopted=False,
        adopted_pid=987654,
        created_at=100.0,
    )
    processes._children["svc"] = child
    processes._persist()
    assert processes.begin_stop("svc") is True
    # 关键窗口：begin_stop 已落盘、尚未 detach —— 记录必须已带 stopping 标记
    before_detach = json.loads(runstate.read_text(encoding="utf-8"))["services"]
    assert before_detach[0]["stopping"] is True

    detached = processes.detach("svc")
    assert detached is not None
    payload = json.loads(runstate.read_text(encoding="utf-8"))
    assert payload["services"][0]["stopping"] is True
    assert payload["services"][0]["pid"] == 987654

    body = _config(tmp_path)
    assert body.services[0].id == "svc"
