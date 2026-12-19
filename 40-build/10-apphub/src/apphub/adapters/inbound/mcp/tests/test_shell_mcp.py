"""新版壳 MCP 工具桥测试（P1 Task 1.1~1.3 测试之外的 MCP 桥，附录 B / D-05）。

用 fake runtime（真实 CapabilityRegistry + 可配 is_active/list_plugins_payload）验证：
- 固定 3 工具始终存在；
- services/apps active 后分别增加 5/19 个旧工具名，write/dangerous/input_schema 与附录 B 一致；
- 非 active 时强行 tools/call 返回 isError 且 code=6025（调用瞬间活性校验）；
- invoke_capability 调危险能力无 confirm 回 6010、带 confirm 成功；
- 旧工具薄转发参数与返回值原样透传；
- APPHUB_MCP_EXPOSE_PLUGIN_TOOLS 关闭时恒为 3 个工具。
"""

from __future__ import annotations

import http.client
import json

import pytest

from apphub.adapters.inbound.mcp import runtime as mcp_runtime
from apphub.adapters.inbound.mcp.server import McpServer
from apphub.adapters.inbound.mcp.shell_tools import (
    LEGACY_TOOL_BY_NAME,
    LEGACY_TOOL_SPECS,
    SHELL_FIXED_TOOL_NAMES,
    _legacy_tool_metadata,
    build_shell_tools,
)
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_NOT_ENABLED,
)


# 独立照抄附录 B，用来对账 shell_tools 的映射表（name -> (owner, fqn, write, dangerous)）。
APPENDIX_B = {
    # apphub-services（5）
    "list_services": ("apphub-services", "apphub:apphub-services:service.list", False, False),
    "start_service": ("apphub-services", "apphub:apphub-services:service.start", True, False),
    "stop_service": ("apphub-services", "apphub:apphub-services:service.stop", True, False),
    "service_logs": ("apphub-services", "apphub:apphub-services:service.logs", False, False),
    "list_ports": ("apphub-services", "apphub:apphub-services:port.list", False, False),
    # apphub-apps（19）
    "list_apps": ("apphub-apps", "apphub:apphub-apps:app.list", False, False),
    "import_local_app": ("apphub-apps", "apphub:apphub-apps:app.import", True, False),
    "open_app": ("apphub-apps", "apphub:apphub-apps:app.open", True, True),
    "remove_app_install": ("apphub-apps", "apphub:apphub-apps:app.remove-install", True, True),
    "get_repository_settings": (
        "apphub-apps",
        "apphub:apphub-apps:repo.get-settings",
        False,
        False,
    ),
    "list_catalog": ("apphub-apps", "apphub:apphub-apps:repo.list", False, False),
    "add_repository_item": ("apphub-apps", "apphub:apphub-apps:repo.add-item", True, False),
    "remove_repository_item": (
        "apphub-apps",
        "apphub:apphub-apps:repo.remove-item",
        True,
        True,
    ),
    "refresh_catalog": ("apphub-apps", "apphub:apphub-apps:repo.refresh", True, False),
    "start_download": ("apphub-apps", "apphub:apphub-apps:transfer.start", True, False),
    "list_transfers": ("apphub-apps", "apphub:apphub-apps:transfer.list", False, False),
    "transfer_action": ("apphub-apps", "apphub:apphub-apps:transfer.action", True, False),
    "clear_transfer_history": (
        "apphub-apps",
        "apphub:apphub-apps:transfer.clear",
        True,
        True,
    ),
    "deployment_preview": ("apphub-apps", "apphub:apphub-apps:deploy.preview", False, False),
    "add_deployment": ("apphub-apps", "apphub:apphub-apps:deploy.add", True, False),
    "remove_deployment": ("apphub-apps", "apphub:apphub-apps:deploy.remove", True, True),
    "publishing_status": ("apphub-apps", "apphub:apphub-apps:publish.status", False, False),
    "publish_install": ("apphub-apps", "apphub:apphub-apps:publish.install", True, False),
    "create_share": ("apphub-apps", "apphub:apphub-apps:publish.create-share", True, True),
}


class FakeRuntime:
    """满足壳 MCP 桥所需最小面的 fake runtime。"""

    def __init__(self) -> None:
        self.capabilities = CapabilityRegistry()
        self.active: set[str] = set()
        self.calls: list[tuple[str, dict]] = []
        self.payload = {
            "revision": 7,
            "profile": "bare",
            "safe_mode": False,
            "root_claimed": False,
            "route_overrides": {},
            "preferred_providers": {},
            "diagnostics": [],
            "plugins": [
                {"id": "apphub-services", "status": "active"},
                {"id": "apphub-apps", "status": "active"},
            ],
        }

    def is_active(self, plugin_id: str) -> bool:
        return plugin_id in self.active

    def list_plugins_payload(self) -> dict:
        return self.payload


def register_all_legacy_capabilities(runtime: FakeRuntime) -> None:
    for spec in LEGACY_TOOL_SPECS:
        object_name, action_name = spec.fqn.split(":")[2].split(".", 1)

        def make_handler(fqn: str = spec.fqn):
            def handler(args: dict):
                runtime.calls.append((fqn, dict(args)))
                return {"fqn": fqn, "args": dict(args)}

            return handler

        runtime.capabilities.register(
            spec.owner,
            {
                "object": object_name,
                "action": action_name,
                "title": spec.name,
                "dangerous": spec.dangerous,
            },
            make_handler(),
        )


def register_capability(
    runtime: FakeRuntime, owner: str, obj: str, action: str, *, dangerous: bool = False, result=None
):
    calls: list[dict] = []

    def handler(args: dict):
        calls.append(dict(args))
        return {"value": result, "args": args} if result is not None else {"args": args}

    runtime.capabilities.register(
        owner,
        {"object": obj, "action": action, "title": f"{obj}.{action}", "dangerous": dangerous},
        handler,
    )
    return calls


def make_server(runtime: FakeRuntime, *, provider=None) -> McpServer:
    return McpServer(
        "apphub",
        "0.2.0",
        [],
        tools_provider=provider or (lambda: build_shell_tools(runtime)),
    )


def rpc(server: McpServer, method: str, params: dict | None = None) -> dict:
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        ensure_ascii=False,
    ).encode("utf-8")
    status, payload = server.handle_request(body)
    assert status == 200
    assert payload is not None
    return payload


def tool_list(server: McpServer) -> list[dict]:
    return rpc(server, "tools/list")["result"]["tools"]


def call_tool(server: McpServer, name: str, arguments: dict | None = None):
    payload = rpc(server, "tools/call", {"name": name, "arguments": arguments or {}})
    result = payload["result"]
    return result["structuredContent"], result["isError"]


def http_rpc(port: int, payload: dict) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(
            "POST",
            "/mcp",
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def clean_mcp_env(monkeypatch):
    for name in (
        "APPHUB_MCP",
        "APPHUB_MCP_PORT",
        "APPHUB_MCP_EXPOSE_PLUGIN_TOOLS",
        "DEPLOYHUB_MCP",
        "DEPLOYHUB_MCP_PORT",
        "DEPLOYHUB_MCP_EXPOSE_PLUGIN_TOOLS",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------- 固定 3 工具


def test_tools_list_always_has_three_fixed_tools():
    runtime = FakeRuntime()
    server = make_server(runtime)
    descriptors = tool_list(server)
    assert [item["name"] for item in descriptors] == list(SHELL_FIXED_TOOL_NAMES)
    assert {item["name"] for item in descriptors} == {
        "list_plugins",
        "list_capabilities",
        "invoke_capability",
    }
    by_name = {item["name"]: item for item in descriptors}
    for name in ("list_plugins", "list_capabilities"):
        assert by_name[name]["write"] is False
        assert by_name[name]["dangerous"] is False
        assert by_name[name]["annotations"]["readOnlyHint"] is True
    assert "fqn" in by_name["invoke_capability"]["inputSchema"]["properties"]
    assert by_name["invoke_capability"]["inputSchema"]["required"] == ["fqn"]

    # 旧 McpServer 静态清单行为保持兼容
    legacy_server = McpServer("apphub", "0.1.0", list(_legacy_tool_metadata().values()))
    assert len(legacy_server.list_tools()) == 24
    assert len(legacy_server.tools) == 24


# ---------------------------------------------------------------- 动态清单与附录 B


def test_appendix_b_mapping_matches_shell_specs():
    assert len(LEGACY_TOOL_SPECS) == 24
    assert {spec.name for spec in LEGACY_TOOL_SPECS} == set(APPENDIX_B)
    assert sum(1 for spec in LEGACY_TOOL_SPECS if spec.write) == 15
    assert sum(1 for spec in LEGACY_TOOL_SPECS if spec.dangerous) == 6
    assert {spec.owner for spec in LEGACY_TOOL_SPECS} == {"apphub-services", "apphub-apps"}
    assert sum(1 for spec in LEGACY_TOOL_SPECS if spec.owner == "apphub-services") == 5
    assert sum(1 for spec in LEGACY_TOOL_SPECS if spec.owner == "apphub-apps") == 19
    for name, (owner, fqn, write, dangerous) in APPENDIX_B.items():
        spec = LEGACY_TOOL_BY_NAME[name]
        assert (spec.owner, spec.fqn, spec.write, spec.dangerous) == (owner, fqn, write, dangerous)


def test_services_and_apps_activation_adds_5_and_19_tools_with_exact_descriptors():
    runtime = FakeRuntime()
    server = make_server(runtime)
    assert len(tool_list(server)) == 3

    runtime.active.add("apphub-services")
    services_tools = tool_list(server)
    service_names = {name for name, value in APPENDIX_B.items() if value[0] == "apphub-services"}
    assert {item["name"] for item in services_tools} == set(SHELL_FIXED_TOOL_NAMES) | service_names
    assert len(services_tools) == 3 + 5

    runtime.active.add("apphub-apps")
    all_tools = tool_list(server)
    assert len(all_tools) == 3 + 24
    assert {item["name"] for item in all_tools} == set(SHELL_FIXED_TOOL_NAMES) | set(APPENDIX_B)

    old_meta = _legacy_tool_metadata()
    by_name = {item["name"]: item for item in all_tools}
    assert sum(1 for item in all_tools if item["write"]) == 15
    assert sum(1 for item in all_tools if item["dangerous"]) == 6
    for name, (_owner, _fqn, write, dangerous) in APPENDIX_B.items():
        descriptor = by_name[name]
        assert descriptor["write"] is write
        assert descriptor["dangerous"] is dangerous
        assert descriptor["annotations"]["readOnlyHint"] is (not write)
        assert descriptor["annotations"]["destructiveHint"] is dangerous
        # input_schema 与描述必须与旧 tools.py 完全一致
        assert descriptor["inputSchema"] == old_meta[name].input_schema
        assert descriptor["description"] == old_meta[name].description

    # 停用 apps 后立即只剩 5 个服务工具；再停用 services 回到 3 固定
    runtime.active.discard("apphub-apps")
    assert len(tool_list(server)) == 3 + 5
    runtime.active.discard("apphub-services")
    assert {item["name"] for item in tool_list(server)} == set(SHELL_FIXED_TOOL_NAMES)


# ---------------------------------------------------------------- 固定工具实现


def test_list_plugins_returns_runtime_payload_and_list_capabilities_filters_active():
    runtime = FakeRuntime()
    register_all_legacy_capabilities(runtime)
    register_capability(runtime, "other-plugin", "x", "run")
    server = make_server(runtime)

    payload, is_error = call_tool(server, "list_plugins")
    assert is_error is False
    assert payload["ok"] is True
    assert payload["data"] == runtime.payload

    capabilities, is_error = call_tool(server, "list_capabilities")
    assert is_error is False
    assert capabilities["data"] == []

    runtime.active.add("apphub-services")
    capabilities, _ = call_tool(server, "list_capabilities")
    data = capabilities["data"]
    assert len(data) == 5
    assert {item["plugin_id"] for item in data} == {"apphub-services"}
    assert {item["fqn"] for item in data} == {
        value[1] for value in APPENDIX_B.values() if value[0] == "apphub-services"
    }
    assert all(item["bound"] is True for item in data)
    assert [item["fqn"] for item in data] == sorted(item["fqn"] for item in data)

    runtime.active.add("apphub-apps")
    capabilities, _ = call_tool(server, "list_capabilities")
    assert len(capabilities["data"]) == 24
    assert {item["plugin_id"] for item in capabilities["data"]} == {
        "apphub-services",
        "apphub-apps",
    }

    # 非 active 的 other-plugin 即使注册了 capability 也不列出
    assert "other-plugin" not in {item["plugin_id"] for item in capabilities["data"]}


def test_invoke_capability_dangerous_requires_confirm_true():
    runtime = FakeRuntime()
    runtime.active.add("demo")
    dangerous_calls = register_capability(runtime, "demo", "app", "drop", dangerous=True, result="done")
    echo_calls = register_capability(runtime, "demo", "app", "echo", result="echoed")
    server = make_server(runtime)

    payload, is_error = call_tool(server, "invoke_capability", {"fqn": "apphub:demo:app.drop"})
    assert is_error is True
    assert payload["ok"] is False
    assert payload["code"] == CODE_BAD_REQUEST
    assert dangerous_calls == []

    for bad_confirm in (False, 1, "true"):
        payload, is_error = call_tool(
            server,
            "invoke_capability",
            {"fqn": "apphub:demo:app.drop", "confirm": bad_confirm},
        )
        assert is_error is True
        assert payload["code"] == CODE_BAD_REQUEST
    assert dangerous_calls == []

    payload, is_error = call_tool(
        server,
        "invoke_capability",
        {"fqn": "apphub:demo:app.drop", "args": {"id": 1}, "confirm": True},
    )
    assert is_error is False
    assert payload["ok"] is True
    assert payload["data"] == {"value": "done", "args": {"id": 1}}
    assert dangerous_calls == [{"id": 1}]

    payload, is_error = call_tool(
        server,
        "invoke_capability",
        {"fqn": "apphub:demo:app.echo", "args": {"x": 2}},
    )
    assert is_error is False
    assert payload["data"]["args"] == {"x": 2}
    assert echo_calls == [{"x": 2}]

    # 缺 fqn / args 非对象 / 能力未注册
    payload, is_error = call_tool(server, "invoke_capability", {})
    assert is_error is True and payload["code"] == CODE_BAD_REQUEST
    payload, is_error = call_tool(
        server, "invoke_capability", {"fqn": "apphub:demo:app.echo", "args": []}
    )
    assert is_error is True and payload["code"] == CODE_BAD_REQUEST
    payload, is_error = call_tool(
        server, "invoke_capability", {"fqn": "apphub:demo:app.missing"}
    )
    assert is_error is True and payload["code"] == CODE_PLUGIN_NOT_ENABLED


# ---------------------------------------------------------------- 旧工具薄转发


def test_legacy_tools_forward_args_and_return_values():
    runtime = FakeRuntime()
    runtime.active.update({"apphub-services", "apphub-apps"})
    register_all_legacy_capabilities(runtime)
    server = make_server(runtime)

    payload, is_error = call_tool(server, "list_services")
    assert is_error is False
    assert payload["ok"] is True
    assert payload["data"] == {
        "fqn": "apphub:apphub-services:service.list",
        "args": {},
    }

    args = {"service_id": "mod-a", "mode": "run", "force": True}
    payload, is_error = call_tool(server, "start_service", args)
    assert is_error is False
    assert payload["data"]["fqn"] == "apphub:apphub-services:service.start"
    # 参数原样传给 capability handler（包括 force）
    assert payload["data"]["args"] == args
    assert runtime.calls[-1] == ("apphub:apphub-services:service.start", args)

    # dangerously 工具：未确认回 6010，confirm=True 才转发成功
    payload, is_error = call_tool(server, "open_app", {"app_id": "demo"})
    assert is_error is True
    assert payload["code"] == CODE_BAD_REQUEST
    assert not any(fqn == "apphub:apphub-apps:app.open" for fqn, _ in runtime.calls)

    confirm_args = {"app_id": "demo", "install_id": "inst-1", "confirm": True}
    payload, is_error = call_tool(server, "open_app", confirm_args)
    assert is_error is False
    assert payload["data"]["fqn"] == "apphub:apphub-apps:app.open"
    assert payload["data"]["args"] == confirm_args

    # confirm 必须是显式 True，字符串 "true" 不能绕过危险确认
    payload, is_error = call_tool(server, "open_app", {"app_id": "demo", "confirm": "true"})
    assert is_error is True
    assert payload["code"] == CODE_BAD_REQUEST

    # 6 个危险旧工具：confirm 只认显式 True；缺省 / "true" / 1 / "yes" / force=true 都必须回 6010。
    # force 只是 start_service 等业务参数，绝不能当确认位。
    dangerous_tools = (
        "open_app",
        "remove_app_install",
        "remove_repository_item",
        "clear_transfer_history",
        "remove_deployment",
        "create_share",
    )
    for tool_name in dangerous_tools:
        for extra in ({}, {"confirm": "true"}, {"confirm": 1}, {"confirm": "yes"}, {"force": True}):
            payload, is_error = call_tool(server, tool_name, {"label": "调试", **extra})
            assert is_error is True, (tool_name, extra, payload)
            assert payload["code"] == CODE_BAD_REQUEST, (tool_name, extra, payload)


def test_inactive_owner_tools_call_returns_6025():
    runtime = FakeRuntime()
    register_all_legacy_capabilities(runtime)

    # 1) 常态：插件未 active 时清单里没有该工具，server 按最新清单查找 → 未知工具错误
    server = make_server(runtime)
    payload, is_error = call_tool(server, "list_services")
    assert is_error is True
    assert payload["ok"] is False
    assert payload["code"] == CODE_BAD_REQUEST
    assert "未注册的工具" in payload["message"]
    assert runtime.calls == []

    # 2) 调用瞬间失活：清单生成时仍 active，handler 执行前被停用 → 6025 包装
    runtime.active.add("apphub-services")

    def race_provider():
        tools = build_shell_tools(runtime)  # 此时 services=active，含 list_services
        runtime.active.clear()  # 模拟清单生成后、实际调用前插件被停用
        return tools

    race_server = make_server(runtime, provider=race_provider)
    payload, is_error = call_tool(race_server, "list_services")
    assert is_error is True
    assert payload == {
        "ok": False,
        "code": CODE_PLUGIN_NOT_ENABLED,
        "message": "插件 apphub-services 未启用或未激活",
    }
    # 属主 inactive 时绝不把请求转进 capability
    assert runtime.calls == []


# ---------------------------------------------------------------- D-05 开关与监听装配


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, True),
        ("", True),
        ("1", True),
        ("true", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("off", False),
        ("no", False),
    ],
)
def test_mcp_expose_plugin_tools_env(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("APPHUB_MCP_EXPOSE_PLUGIN_TOOLS", value)
    assert mcp_runtime.mcp_expose_plugin_tools() is expected


def test_expose_off_always_returns_three_tools_over_http(monkeypatch):
    runtime = FakeRuntime()
    runtime.active.update({"apphub-services", "apphub-apps"})
    register_all_legacy_capabilities(runtime)
    monkeypatch.setenv("APPHUB_MCP_EXPOSE_PLUGIN_TOOLS", "0")

    listener = mcp_runtime.start_shell_mcp(runtime, port=0)
    try:
        status, raw = http_rpc(
            listener.port,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert status == 200
        tools = json.loads(raw)["result"]["tools"]
        assert [item["name"] for item in tools] == list(SHELL_FIXED_TOOL_NAMES)
        assert len(tools) == 3

        # 即使插件 active，旧工具名也不在清单里，强行 call 按未知工具处理
        status, raw = http_rpc(
            listener.port,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_services", "arguments": {}},
            },
        )
        assert status == 200
        result = json.loads(raw)["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["code"] == CODE_BAD_REQUEST
        assert runtime.calls == []
    finally:
        listener.stop()


def test_maybe_start_shell_mcp_respects_switch_and_serves_dynamic_list(monkeypatch):
    runtime = FakeRuntime()
    runtime.active.add("apphub-services")
    register_all_legacy_capabilities(runtime)

    # 默认关闭
    assert mcp_runtime.maybe_start_shell_mcp(runtime) is None

    monkeypatch.setenv("APPHUB_MCP", "on")
    monkeypatch.setenv("APPHUB_MCP_PORT", "0")
    listener = mcp_runtime.maybe_start_shell_mcp(runtime)
    assert listener is not None
    try:
        status, raw = http_rpc(
            listener.port,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
        )
        assert status == 200
        server_info = json.loads(raw)["result"]["serverInfo"]
        assert server_info == {"name": "apphub", "version": "0.2.0"}

        status, raw = http_rpc(
            listener.port,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        names = {item["name"] for item in json.loads(raw)["result"]["tools"]}
        assert len(names) == 3 + 5
        assert "list_services" in names and "open_app" not in names

        # 运行中把 apps 激活，无需重启 server，下一次 tools/list 立即多出 19 个
        runtime.active.add("apphub-apps")
        status, raw = http_rpc(
            listener.port,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        )
        names = {item["name"] for item in json.loads(raw)["result"]["tools"]}
        assert len(names) == 3 + 24
        assert "open_app" in names
    finally:
        listener.stop()
