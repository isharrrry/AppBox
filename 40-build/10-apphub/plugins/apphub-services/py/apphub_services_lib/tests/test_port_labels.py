"""端口来源标签：解析、校验、默认表与插件设置解析。

这套东西的用处只有一个：端口页上「清单外」那一大片要能读懂。所以测试盯的是
「常见系统端口有没有名字」「写坏的规则挡不挡得住」「先写先赢的优先级对不对」。
"""

import pytest

from apphub_services_lib.outbound.port_labels import (
    DEFAULT_PORT_LABELS,
    PortLabel,
    lookup,
    normalize,
    parse_match,
)


# ---------------------------------------------------------------- 解析


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3389", (3389, 3389)),
        (" 22 ", (22, 22)),
        ("8000-8100", (8000, 8100)),
        ("1", (1, 1)),
        ("65535", (65535, 65535)),
        # 起止相等也是合法区间，手写时写成 3389-3389 不该报错。
        ("3389-3389", (3389, 3389)),
    ],
)
def test_parse_match_accepts_port_and_range(text, expected):
    assert parse_match(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "   ", "abc", "0", "65536", "8100-8000", "8000-", "-8000", "8000-8100-8200", "1.5"],
)
def test_parse_match_rejects_garbage(text):
    assert parse_match(text) is None


# ---------------------------------------------------------------- 校验


def test_normalize_accepts_both_shapes():
    """两种写法都收：界面发 `{match, name}`，手写 json 常写成两元数组。"""
    from_dicts = normalize([{"match": "3389", "name": "远程桌面"}])
    from_pairs = normalize([["3389", "远程桌面"]])
    assert from_dicts == from_pairs == (PortLabel("3389", "远程桌面"),)


def test_normalize_trims_whitespace():
    (label,) = normalize([{"match": "  3389  ", "name": "  远程桌面  "}])
    assert (label.match, label.name) == ("3389", "远程桌面")


def test_normalize_keeps_order():
    labels = normalize([{"match": "80", "name": "甲"}, {"match": "443", "name": "乙"}])
    assert [item.name for item in labels] == ["甲", "乙"]


@pytest.mark.parametrize(
    ("payload", "fragment"),
    [
        ([{"match": "70000", "name": "越界"}], "端口写法不对"),
        ([{"match": "abc", "name": "乱的"}], "端口写法不对"),
        ([{"match": "22", "name": "   "}], "没有填名称"),
        ([{"match": "22", "name": "名" * 41}], "名称太长"),
        (["只有一个元素"], "格式不对"),
        ({"match": "22", "name": "不是列表"}, "必须是一个列表"),
        ([{"match": f"{index}", "name": "x"} for index in range(1, 202)], "最多"),
    ],
)
def test_normalize_rejects_bad_input(payload, fragment):
    with pytest.raises(ValueError) as excinfo:
        normalize(payload)
    assert fragment in str(excinfo.value)


# ---------------------------------------------------------------- 默认表


def test_default_labels_name_the_common_system_ports():
    """默认表必须能把「一眼认不出」的那批端口说出来。"""
    for port, expected in [
        (22, "SSH 远程登录"),
        (3389, "Windows 远程桌面"),
        (6379, "Redis 缓存"),
        (3306, "MySQL 数据库"),
        (445, "Windows 文件共享"),
    ]:
        assert lookup(DEFAULT_PORT_LABELS, port) == expected


def test_default_labels_cover_windows_ephemeral_range():
    """49664~49669 这类端口是 Windows 动态分配的，实测本机就有一串。"""
    assert lookup(DEFAULT_PORT_LABELS, 49664) == "Windows 动态端口段"
    assert lookup(DEFAULT_PORT_LABELS, 65535) == "Windows 动态端口段"


def test_default_labels_leave_unknown_ports_blank():
    assert lookup(DEFAULT_PORT_LABELS, 5085) == ""
    assert lookup(DEFAULT_PORT_LABELS, 65535 + 1) == ""


def test_lookup_is_first_match_wins():
    """先写先赢：宽范围写在前面就会盖住后面的特例，所以默认表把动态段放在最后。"""
    labels = (PortLabel("8000-8100", "宽范围"), PortLabel("8000", "特例"))
    assert lookup(labels, 8000) == "宽范围"
    assert lookup(tuple(reversed(labels)), 8000) == "特例"


def test_broken_label_does_not_match_anything():
    """`match` 写坏的条目不参与匹配，但也不该让整表失去作用。"""
    labels = (PortLabel("oops", "坏的"), PortLabel("22", "SSH"))
    assert lookup(labels, 22) == "SSH"


# ---------------------------------------------------------------- 插件设置解析

from apphub_services_lib.plugin import resolve_port_labels  # noqa: E402


def test_settings_default_to_builtin_labels_when_unset():
    assert resolve_port_labels(None) == DEFAULT_PORT_LABELS
    assert lookup(resolve_port_labels(None), 3389) == "Windows 远程桌面"


def test_custom_labels_resolve_and_replace_whole_table():
    labels = resolve_port_labels([{"match": "5085", "name": "示例服务"}])
    assert lookup(labels, 5085) == "示例服务"
    # 整份覆盖：内置那条 SSH 不在了，而不是被合并进来。
    assert lookup(labels, 22) == ""


def test_empty_label_list_means_no_labels_not_default():
    """空列表是合法的「一条都不要」，不是「用默认」——两者必须能分开表达。"""
    labels = resolve_port_labels([])
    assert labels == ()
    assert lookup(labels, 3389) == ""


def test_broken_labels_fall_back_to_defaults_without_breaking():
    """手改坏一条不能让端口页整表失效：整份退回内置默认（而不是抛异常）。"""
    assert resolve_port_labels([{"match": "nope", "name": "x"}]) == DEFAULT_PORT_LABELS
    assert resolve_port_labels("不是列表") == DEFAULT_PORT_LABELS


# ---------------------------------------------------------------- 端口表里的效果


def test_port_labels_saved_in_settings_are_used_live(tmp_path):
    """设置里的标签每次取值都读最新值：改完立即作用于下一轮端口扫描。"""
    from apphub.application.shared.models import ListeningPort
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
    settings = {"port_labels": None}

    clock = FakeClock()
    ports = FakePorts()
    ports.entries.append(
        ListeningPort(port=3389, pid=4001, process_name="node.exe", command="", address="127.0.0.1")
    )
    supervisor = Supervisor(
        config=load_config(baseline, repo_root=tmp_path),
        processes=FakeProcesses(),
        ports=ports,
        store=MemoryStore(clock=clock),
        clock=clock,
        port_labeler=lambda port: lookup(resolve_port_labels(settings.get("port_labels")), port),
    )

    row = next(item for item in supervisor.ports() if item["port"] == 3389)
    assert row["source"] == "label"
    assert row["owner"] == "Windows 远程桌面"

    settings["port_labels"] = [{"match": "3389", "name": "自定远程"}]
    row = next(item for item in supervisor.ports() if item["port"] == 3389)
    assert row["owner"] == "自定远程"

    settings["port_labels"] = None
    row = next(item for item in supervisor.ports() if item["port"] == 3389)
    assert row["owner"] == "Windows 远程桌面"
