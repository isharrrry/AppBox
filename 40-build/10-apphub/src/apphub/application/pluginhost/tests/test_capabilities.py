"""CapabilityRegistry 登记/调用规则测试（计划 §4.2/§4.6/§4.9，Task 1.2）。

覆盖：FQN 冲突 6030、dangerous 必须 confirm is True、返回值 JSON 预检
（拒 datetime/NaN/bytes 等）、超时 6032、handler 异常映射。
"""

from __future__ import annotations

import threading
from datetime import date, datetime, time
from decimal import Decimal

import pytest

from apphub.application.pluginhost.capabilities import (
    DEFAULT_CAPABILITY_TIMEOUT_S,
    CapabilityRegistry,
    validate_json_value,
)
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_ACTIVATE,
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_NOT_ENABLED,
    AppError,
)


def register_echo(
    registry: CapabilityRegistry,
    owner: str = "demo",
    *,
    obj: str = "app",
    action: str = "echo",
    dangerous: bool = False,
    result=None,
):
    seen = []

    def handler(args):
        seen.append(args)
        return result if result is not None else args

    entry = registry.register(
        owner,
        {
            "object": obj,
            "action": action,
            "title": "回声",
            "description": "原样返回参数",
            "dangerous": dangerous,
            "schema": {"type": "object"},
        },
        handler,
    )
    return entry, seen


# ---------------------------------------------------------------- 登记


def test_register_builds_fqn_and_metadata():
    registry = CapabilityRegistry()
    entry, _ = register_echo(registry, obj="repo", action="remove-item", dangerous=True)
    assert entry.fqn == "apphub:demo:repo.remove-item"
    assert entry.owner == "demo"
    assert entry.object == "repo"
    assert entry.action == "remove-item"
    assert entry.dangerous is True
    assert entry.to_dict()["schema"] == {"type": "object"}
    assert entry.to_dict()["bound"] is True
    assert registry.get(entry.fqn) is entry


def test_register_duplicate_fqn_conflict_6030():
    registry = CapabilityRegistry()
    register_echo(registry)
    with pytest.raises(AppError) as excinfo:
        register_echo(registry)
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT
    assert "apphub:demo:app.echo" in excinfo.value.message


def test_register_invalid_definition_or_handler():
    registry = CapabilityRegistry()
    with pytest.raises(AppError) as excinfo:
        registry.register("demo", "not-dict", lambda args: None)
    assert excinfo.value.code == CODE_BAD_REQUEST

    for bad_def in (
        {"object": "Bad", "action": "echo"},
        {"object": "app", "action": "Echo"},
        {"object": "app_x", "action": "echo"},
        {"object": "", "action": "echo"},
    ):
        with pytest.raises(AppError) as excinfo:
            registry.register("demo", bad_def, lambda args: None)
        assert excinfo.value.code == CODE_BAD_REQUEST

    with pytest.raises(AppError) as excinfo:
        registry.register("demo", {"object": "app", "action": "echo"}, "not-callable")
    assert excinfo.value.code == CODE_BAD_REQUEST


def test_list_entries_sorted_filter_and_unregister_owner():
    registry = CapabilityRegistry()
    register_echo(registry, "demo", obj="z", action="a")
    register_echo(registry, "demo", obj="a", action="a")
    register_echo(registry, "other", obj="a", action="a")

    all_fqns = [entry.fqn for entry in registry.list_entries()]
    assert all_fqns == sorted(all_fqns)
    assert {entry.owner for entry in registry.list_entries(owner="demo")} == {"demo"}
    assert len(registry.list_entries(owner="demo")) == 2

    registry.unregister_owner("demo")
    assert registry.list_entries(owner="demo") == []
    assert [entry.owner for entry in registry.list_entries()] == ["other"]
    # 同一 (object, action) 在 owner 撤销后可以重新登记
    register_echo(registry, "demo")
    assert registry.get("apphub:demo:app.echo") is not None


# ---------------------------------------------------------------- 调用与确认


def test_invoke_unknown_capability_6025():
    registry = CapabilityRegistry()
    with pytest.raises(AppError) as excinfo:
        registry.invoke("apphub:demo:app.missing")
    assert excinfo.value.code == CODE_PLUGIN_NOT_ENABLED


def test_dangerous_requires_confirm_is_true():
    registry = CapabilityRegistry()
    _, seen = register_echo(registry, dangerous=True)
    fqn = "apphub:demo:app.echo"

    # 缺席、False、真值但非 True（1 / "true" / [1]）都不能放行
    for bad_confirm in (False, None, 1, "true", [1]):
        with pytest.raises(AppError) as excinfo:
            registry.invoke(fqn, {}, bad_confirm)
        assert excinfo.value.code == CODE_BAD_REQUEST
        assert excinfo.value.field == "confirm"
    assert seen == []

    assert registry.invoke(fqn, {"x": 1}, True) == {"x": 1}
    assert seen == [{"x": 1}]


def test_non_dangerous_ignores_confirm_flag():
    registry = CapabilityRegistry()
    register_echo(registry)
    assert registry.invoke("apphub:demo:app.echo", {"x": 1}) == {"x": 1}
    assert registry.invoke("apphub:demo:app.echo", {"x": 2}, False) == {"x": 2}
    assert registry.invoke("apphub:demo:app.echo", {"x": 3}, True) == {"x": 3}


def test_args_none_and_non_dict():
    registry = CapabilityRegistry()
    _, seen = register_echo(registry)
    fqn = "apphub:demo:app.echo"
    assert registry.invoke(fqn, None) == {}
    assert seen[-1] == {}

    for bad in ([], "x", 1):
        with pytest.raises(AppError) as excinfo:
            registry.invoke(fqn, bad)
        assert excinfo.value.code == CODE_BAD_REQUEST
        assert excinfo.value.field == "args"


# ---------------------------------------------------------------- 返回值 JSON 预检


@pytest.mark.parametrize(
    "bad_value",
    [
        datetime(2026, 1, 2, 3, 4, 5),
        date(2026, 1, 2),
        time(3, 4, 5),
        float("nan"),
        float("inf"),
        float("-inf"),
        b"bytes",
        bytearray(b"bytes"),
        memoryview(b"bytes"),
        {"nested": {1: "非字符串键"}},
        {"nested": [b"deep"]},
        ("ok", object()),
        object(),
    ],
)
def test_return_value_json_precheck_rejects(bad_value):
    registry = CapabilityRegistry()
    register_echo(registry, result=bad_value)
    with pytest.raises(AppError) as excinfo:
        registry.invoke("apphub:demo:app.echo", {})
    assert excinfo.value.code == CODE_BAD_REQUEST


def test_return_value_json_precheck_accepts_and_normalizes():
    registry = CapabilityRegistry()
    register_echo(
        registry,
        result={
            "ok": True,
            "none": None,
            "int": 1,
            "float": 1.5,
            "tuple": (1, 2),
            "decimal": Decimal("2.25"),
            "nested": [{"x": "中文"}],
        },
    )
    data = registry.invoke("apphub:demo:app.echo", {})
    assert data == {
        "ok": True,
        "none": None,
        "int": 1,
        "float": 1.5,
        "tuple": [1, 2],
        "decimal": 2.25,
        "nested": [{"x": "中文"}],
    }
    assert isinstance(data["tuple"], list)


def test_validate_json_value_depth_limit():
    value = 0
    for _ in range(60):
        value = [value]
    assert validate_json_value(value)  # 60 层以内可接受
    value = [value]  # 61 层
    with pytest.raises(AppError) as excinfo:
        validate_json_value(value)
    assert excinfo.value.code == CODE_BAD_REQUEST


# ---------------------------------------------------------------- 超时与异常映射


def test_invoke_timeout_returns_6032():
    registry = CapabilityRegistry()
    release = threading.Event()

    def slow(_args):
        release.wait(2.0)
        return {"late": True}

    registry.register("demo", {"object": "app", "action": "slow"}, slow)
    try:
        # timeout_s 下限是 0.1s，避免测试卡太久
        with pytest.raises(AppError) as excinfo:
            registry.invoke("apphub:demo:app.slow", {}, timeout_s=0.01)
        assert excinfo.value.code == CODE_PLUGIN_ACTIVATE
        assert "超时" in excinfo.value.message
        assert DEFAULT_CAPABILITY_TIMEOUT_S == 5.0
    finally:
        release.set()


def test_handler_exception_mapping():
    registry = CapabilityRegistry()

    def raise_app_error(_args):
        raise AppError(CODE_PLUGIN_NOT_ENABLED, "插件未启用", field="fqn")

    def raise_value_error(_args):
        raise ValueError("参数值非法")

    def raise_runtime_error(_args):
        raise RuntimeError("未预期故障")

    registry.register("demo", {"object": "app", "action": "a"}, raise_app_error)
    registry.register("demo", {"object": "app", "action": "b"}, raise_value_error)
    registry.register("demo", {"object": "app", "action": "c"}, raise_runtime_error)

    with pytest.raises(AppError) as excinfo:
        registry.invoke("apphub:demo:app.a", {})
    assert excinfo.value.code == CODE_PLUGIN_NOT_ENABLED
    assert excinfo.value.field == "fqn"
    assert excinfo.value.message == "插件未启用"

    with pytest.raises(AppError) as excinfo:
        registry.invoke("apphub:demo:app.b", {})
    assert excinfo.value.code == CODE_BAD_REQUEST
    assert excinfo.value.field == "args"
    assert "参数值非法" in excinfo.value.message

    # 其他异常保持原样抛给适配层（HTTP/MCP 再统一映射 6999），不静默吞掉
    with pytest.raises(RuntimeError, match="未预期故障"):
        registry.invoke("apphub:demo:app.c", {})
