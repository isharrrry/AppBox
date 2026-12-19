"""进程名标签：解析、校验、默认表与插件设置解析。

端口标签按端口号认，认不出「同一个程序监听一个谁都想不到的端口」这种情况
（`SunloginClient.exe` 在 1035/16308）。这套东西补的就是那一层。
测试盯四件事：常见进程有没有名字、大小写敏不敏感、写坏的规则挡不挡得住、
以及它在端口表里真的把来源从「清单外」变成了「按进程名认出」。
"""

import pytest

from apphub_services_lib.outbound.process_labels import (
    DEFAULT_PROCESS_LABELS,
    ProcessLabel,
    lookup,
    normalize,
)


# ---------------------------------------------------------------- 校验


def test_normalize_accepts_three_shapes():
    """三种写法都收：对象、两元数组、以及裸字符串（显示名就等于进程名）。"""
    from_dicts = normalize([{"match": "node.exe", "name": "Node.js"}])
    from_pairs = normalize([["node.exe", "Node.js"]])
    assert from_dicts == from_pairs == (ProcessLabel("node.exe", "Node.js"),)
    # 裸字符串是「名字和用途一样」时最省事的写法。
    assert normalize(["redis-server.exe"]) == (ProcessLabel("redis-server.exe", "redis-server.exe"),)


@pytest.mark.parametrize(
    "rows",
    [
        [{"match": "", "name": "没名字"}],
        [{"match": "node.exe", "name": ""}],
        [{"match": "  ", "name": "空进程名"}],
        [["node.exe"]],
        [123],
        [{"match": "x" * 200, "name": "太长"}],
        [{"match": "node.exe", "name": "名" * 100}],
    ],
)
def test_normalize_rejects_garbage(rows):
    with pytest.raises(ValueError):
        normalize(rows)


def test_normalize_rejects_non_list():
    with pytest.raises(ValueError):
        normalize({"match": "node.exe"})


# ---------------------------------------------------------------- 查表


def test_lookup_matches_case_insensitively():
    """Windows 的进程名大小写不固定，`SUNLOGINCLIENT.EXE` 必须能命中。"""
    assert lookup(DEFAULT_PROCESS_LABELS, "node.exe") == "Node.js 运行时"
    assert lookup(DEFAULT_PROCESS_LABELS, "NODE.EXE") == "Node.js 运行时"
    assert lookup(DEFAULT_PROCESS_LABELS, "SunloginClient.exe") == "向日葵远程控制"


def test_lookup_is_exact_not_prefix():
    """不做前缀/模糊匹配：猜错一个进程名比留空更糟。"""
    assert lookup(DEFAULT_PROCESS_LABELS, "node") == ""
    assert lookup(DEFAULT_PROCESS_LABELS, "node.exe.bak") == ""
    assert lookup(DEFAULT_PROCESS_LABELS, "notnode.exe") == ""


def test_lookup_returns_empty_for_unknown_and_blank():
    assert lookup(DEFAULT_PROCESS_LABELS, "definitely-not-a-process.exe") == ""
    assert lookup(DEFAULT_PROCESS_LABELS, "") == ""
    assert lookup((), "node.exe") == ""


def test_default_table_covers_the_processes_that_had_no_port_rule():
    """这几个是本机实测「端口号认不出、进程名认得」的：它们监听的口没有通用含义。"""
    for name in (
        "SunloginClient.exe",
        "clash-win64.exe",
        "Clash for Windows.exe",
        "zerotier-one_x64.exe",
        "jhi_service.exe",
        "memurai.exe",
    ):
        assert lookup(DEFAULT_PROCESS_LABELS, name), f"默认表缺 {name}"


def test_default_table_covers_common_system_processes():
    for name in ("svchost.exe", "services.exe", "lsass.exe", "spoolsv.exe", "System"):
        assert lookup(DEFAULT_PROCESS_LABELS, name), f"默认表缺 {name}"


def test_default_table_has_no_duplicate_matches():
    """重复的 match 会让「先写先赢」变得不可预测，等于埋了一个静默覆盖。"""
    seen = [item.match.lower() for item in DEFAULT_PROCESS_LABELS]
    assert len(seen) == len(set(seen))


# ---------------------------------------------------------------- 插件设置解析

from apphub_services_lib.plugin import resolve_process_labels  # noqa: E402


def test_settings_default_to_builtin_process_labels_when_unset():
    assert resolve_process_labels(None) == DEFAULT_PROCESS_LABELS
    assert lookup(resolve_process_labels(None), "node.exe") == "Node.js 运行时"


def test_process_labels_can_be_overridden_then_restored():
    labels = resolve_process_labels([{"match": "node.exe", "name": "我的 Node"}])
    assert lookup(labels, "node.exe") == "我的 Node"
    # 别的进程不再命中：整份覆盖，不是追加。
    assert lookup(labels, "python.exe") == ""

    # 缺省（None）回到内置默认
    restored = resolve_process_labels(None)
    assert restored == DEFAULT_PROCESS_LABELS
    assert lookup(restored, "python.exe") == "Python 运行时"


def test_broken_process_labels_fall_back_to_defaults():
    """手改坏了一条不该让整个端口页失效：整份退回内置默认。"""
    assert resolve_process_labels([{"match": "", "name": "坏行"}]) == DEFAULT_PROCESS_LABELS
    assert resolve_process_labels("不是列表") == DEFAULT_PROCESS_LABELS


# ---------------------------------------------------------------- 端口表里的效果


def test_supervisor_marks_source_process_when_port_rule_misses(tmp_path):
    """端口号没规则、进程名有规则 → 来源是 `process`（不是 `other`）。"""
    from apphub_services_lib.outbound.memory_store import MemoryStore
    from apphub_services_lib.services.config import load_config
    from apphub_services_lib.supervisor.usecase import Supervisor
    from apphub_services_lib.tests.fakes import FakeClock, FakePorts, FakeProcesses

    baseline = tmp_path / "services.yaml"
    baseline.write_text(
        "services:\n  - id: mod-a\n    label: 甲\n    group: 组\n"
        "    default_mode: run\n    modes:\n      run:\n        cmd: echo hi\n        ports: [5085]\n",
        encoding="utf-8",
    )
    config = load_config(baseline, repo_root=tmp_path)
    clock = FakeClock()
    ports = FakePorts()
    # 32768 没有端口规则，但监听它的是 node.exe（真名）
    ports.listen(32768, pid=4001, name="node.exe")
    supervisor = Supervisor(
        config=config,
        processes=FakeProcesses(),
        ports=ports,
        store=MemoryStore(clock=clock),
        clock=clock,
        process_labeler=lambda name: lookup(DEFAULT_PROCESS_LABELS, name),
    )

    rows = supervisor.ports()
    row = next(item for item in rows if item["port"] == 32768)
    assert row["source"] == "process"
    assert row["owner"] == "Node.js 运行时"


def test_port_rule_wins_over_process_rule(tmp_path):
    """端口规则优先：3389 是「远程桌面」这件事与谁在听无关。"""
    from apphub_services_lib.outbound.memory_store import MemoryStore
    from apphub_services_lib.services.config import load_config
    from apphub_services_lib.supervisor.usecase import Supervisor
    from apphub_services_lib.tests.fakes import FakeClock, FakePorts, FakeProcesses

    baseline = tmp_path / "services.yaml"
    baseline.write_text(
        "services:\n  - id: mod-a\n    label: 甲\n    group: 组\n"
        "    default_mode: run\n    modes:\n      run:\n        cmd: echo hi\n        ports: [5085]\n",
        encoding="utf-8",
    )
    config = load_config(baseline, repo_root=tmp_path)
    clock = FakeClock()
    ports = FakePorts()
    ports.listen(3389, pid=4002, name="node.exe")
    supervisor = Supervisor(
        config=config,
        processes=FakeProcesses(),
        ports=ports,
        store=MemoryStore(clock=clock),
        clock=clock,
        port_labeler=lambda port: "Windows 远程桌面" if port == 3389 else "",
        process_labeler=lambda name: lookup(DEFAULT_PROCESS_LABELS, name),
    )

    rows = supervisor.ports()
    row = next(item for item in rows if item["port"] == 3389)
    assert row["source"] == "label"
    assert row["owner"] == "Windows 远程桌面"
