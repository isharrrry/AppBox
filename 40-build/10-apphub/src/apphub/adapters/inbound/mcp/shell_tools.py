"""新版壳 MCP 工具桥（计划 §4.9 / 附录 B / D-05 过渡 B）。

与旧 `tools.py` 的关系：
- 旧 `build_tools(deps)` 保持原样不动（既有测试与旧组合根仍可用）；
- 这里新建「壳固定 3 工具 + 原 24 工具名的薄转发」：
  * 固定 3 个：`list_plugins` / `list_capabilities` / `invoke_capability`；
  * 附录 B 的 24 个原工具名仅在属主插件 active 时输出；工具名、描述、
    `write`/`dangerous` 标记、`input_schema` 与旧 `tools.py` 完全一致
    （schema/描述直接从旧清单提取，标记与 FQN 映射在本文件写死，避免漂移）；
  * legacy 工具 handler 只做「活性校验 + 转发到 capability FQN」，
    dangerous 的 confirm 校验仍由 `CapabilityRegistry.invoke` 统一执行。

注意：`tools_provider` 每次 `tools/list` 与 `tools/call` 都会重新调用本函数，
插件启停后清单立即变化，不需要重建 `McpServer`。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from apphub.adapters.inbound.mcp.server import McpTool, prop, schema
from apphub.adapters.inbound.mcp.legacy_metadata import LEGACY_TOOL_METADATA
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_NOT_ENABLED,
    AppError,
)

# 任何状态下都在 tools/list 里的壳固定工具名（顺序固定，便于 runtime 在关闭过渡 B 时截取）。
SHELL_FIXED_TOOL_NAMES: tuple[str, ...] = (
    "list_plugins",
    "list_capabilities",
    "invoke_capability",
)

PLUGIN_SERVICES = "apphub-services"
PLUGIN_APPS = "apphub-apps"


@dataclass(frozen=True)
class LegacyToolSpec:
    """附录 B 单行：原工具名 → 属主插件 → capability FQN 与原标记。"""

    name: str
    owner: str
    fqn: str
    write: bool
    dangerous: bool
    domain: str


# 逐行对照计划附录 B（24 个工具：services 5 + apps 19；write=15、dangerous=6）。
# 这里把标记写死而不是运行时读 manifest，便于测试直接对账附录 B 并防止无意漂移；
# 描述与 input_schema 仍从旧 tools.py 提取，保证与旧 MCP 客户端看到的形状完全一致。
LEGACY_TOOL_SPECS: tuple[LegacyToolSpec, ...] = (
    # ------------------------------------------------------------ apphub-services（5）
    LegacyToolSpec(
        "list_services", PLUGIN_SERVICES, "apphub:apphub-services:service.list", False, False, "services"
    ),
    LegacyToolSpec(
        "start_service", PLUGIN_SERVICES, "apphub:apphub-services:service.start", True, False, "services"
    ),
    LegacyToolSpec(
        "stop_service", PLUGIN_SERVICES, "apphub:apphub-services:service.stop", True, False, "services"
    ),
    LegacyToolSpec(
        "service_logs", PLUGIN_SERVICES, "apphub:apphub-services:service.logs", False, False, "services"
    ),
    LegacyToolSpec(
        "list_ports", PLUGIN_SERVICES, "apphub:apphub-services:port.list", False, False, "services"
    ),
    # ------------------------------------------------------------ apphub-apps（19）
    LegacyToolSpec("list_apps", PLUGIN_APPS, "apphub:apphub-apps:app.list", False, False, "apps"),
    LegacyToolSpec("import_local_app", PLUGIN_APPS, "apphub:apphub-apps:app.import", True, False, "apps"),
    LegacyToolSpec("open_app", PLUGIN_APPS, "apphub:apphub-apps:app.open", True, True, "apps"),
    LegacyToolSpec(
        "remove_app_install", PLUGIN_APPS, "apphub:apphub-apps:app.remove-install", True, True, "apps"
    ),
    LegacyToolSpec(
        "get_repository_settings",
        PLUGIN_APPS,
        "apphub:apphub-apps:repo.get-settings",
        False,
        False,
        "repositories",
    ),
    LegacyToolSpec("list_catalog", PLUGIN_APPS, "apphub:apphub-apps:repo.list", False, False, "repositories"),
    LegacyToolSpec(
        "add_repository_item", PLUGIN_APPS, "apphub:apphub-apps:repo.add-item", True, False, "repositories"
    ),
    LegacyToolSpec(
        "remove_repository_item",
        PLUGIN_APPS,
        "apphub:apphub-apps:repo.remove-item",
        True,
        True,
        "repositories",
    ),
    LegacyToolSpec(
        "refresh_catalog", PLUGIN_APPS, "apphub:apphub-apps:repo.refresh", True, False, "repositories"
    ),
    LegacyToolSpec(
        "start_download", PLUGIN_APPS, "apphub:apphub-apps:transfer.start", True, False, "repositories"
    ),
    LegacyToolSpec(
        "list_transfers", PLUGIN_APPS, "apphub:apphub-apps:transfer.list", False, False, "repositories"
    ),
    LegacyToolSpec(
        "transfer_action", PLUGIN_APPS, "apphub:apphub-apps:transfer.action", True, False, "repositories"
    ),
    LegacyToolSpec(
        "clear_transfer_history",
        PLUGIN_APPS,
        "apphub:apphub-apps:transfer.clear",
        True,
        True,
        "repositories",
    ),
    LegacyToolSpec(
        "deployment_preview", PLUGIN_APPS, "apphub:apphub-apps:deploy.preview", False, False, "deployments"
    ),
    LegacyToolSpec(
        "add_deployment", PLUGIN_APPS, "apphub:apphub-apps:deploy.add", True, False, "deployments"
    ),
    LegacyToolSpec(
        "remove_deployment", PLUGIN_APPS, "apphub:apphub-apps:deploy.remove", True, True, "deployments"
    ),
    LegacyToolSpec(
        "publishing_status", PLUGIN_APPS, "apphub:apphub-apps:publish.status", False, False, "publishing"
    ),
    LegacyToolSpec(
        "publish_install", PLUGIN_APPS, "apphub:apphub-apps:publish.install", True, False, "publishing"
    ),
    LegacyToolSpec(
        "create_share", PLUGIN_APPS, "apphub:apphub-apps:publish.create-share", True, True, "publishing"
    ),
)

LEGACY_TOOL_BY_NAME: dict[str, LegacyToolSpec] = {spec.name: spec for spec in LEGACY_TOOL_SPECS}


@lru_cache(maxsize=1)
def _legacy_tool_metadata() -> dict[str, McpTool]:
    """旧 24 工具元数据快照（description/input_schema/标记原样照抄，不 import 业务代码）。"""
    return {
        name: McpTool(
            name=name,
            description=item["description"],
            input_schema=item["input_schema"],
            handler=lambda _args: None,
            write=bool(item.get("write", False)),
            dangerous=bool(item.get("dangerous", False)),
            domain=str(item.get("domain", "")),
        )
        for name, item in LEGACY_TOOL_METADATA.items()
    }


def _make_list_plugins_tool(runtime: Any) -> McpTool:
    def handler(_args: dict[str, Any]) -> Any:
        # 直接返回壳的插件视图载荷（含 revision/plugins/diagnostics/consent 等）；
        # 不再像旧实现那样在 MCP 层拼 SQL 或跨插件硬拿运行态对象。
        return runtime.list_plugins_payload()

    return McpTool(
        name="list_plugins",
        description="查看插件列表、运行状态、错误与 consent 诊断摘要",
        input_schema=schema(),
        handler=handler,
        domain="plugins",
    )


def _make_list_capabilities_tool(runtime: Any) -> McpTool:
    def handler(_args: dict[str, Any]) -> Any:
        # 只列「属主插件当前 active 且已绑定 handler」的能力；与旧 24 工具的活性口径一致。
        entries = runtime.capabilities.list_entries()
        return [
            entry.to_dict()
            for entry in entries
            if getattr(entry, "handler", None) is not None and runtime.is_active(entry.owner)
        ]

    return McpTool(
        name="list_capabilities",
        description="列出当前 active 插件已绑定的能力（FQN、schema、dangerous 标记）",
        input_schema=schema(),
        handler=handler,
        domain="capabilities",
    )


def _make_invoke_capability_tool(runtime: Any) -> McpTool:
    def handler(args: dict[str, Any]) -> Any:
        fqn = args.get("fqn")
        if not isinstance(fqn, str) or not fqn.strip():
            raise AppError(CODE_BAD_REQUEST, "缺少参数 fqn", field="fqn")
        payload = args.get("args")
        # 能力调用统一走 CapabilityRegistry.invoke：dangerous 的 confirm is True 校验、
        # 超时预算、返回值 JSON 预检都在这里复用，MCP 层不重复实现也不绕过。
        invoke = getattr(runtime, "invoke_capability", None)
        invoke_args = (fqn.strip(), payload if payload is not None else {}, args.get("confirm", False))
        if callable(invoke):
            return invoke(*invoke_args)
        return runtime.capabilities.invoke(*invoke_args)

    return McpTool(
        name="invoke_capability",
        description="调用一个已注册能力（危险能力必须显式 confirm=true）",
        input_schema=schema(
            {
                "fqn": prop("string", "完整能力 FQN（apphub:<pluginId>:<object>.<action>）"),
                "args": prop("object", "传给能力 handler 的参数对象"),
                "confirm": prop("boolean", "危险能力必须显式 true"),
            },
            ["fqn"],
        ),
        handler=handler,
        domain="capabilities",
    )


def _make_legacy_tool(runtime: Any, spec: LegacyToolSpec) -> McpTool:
    metadata = _legacy_tool_metadata()[spec.name]

    def handler(args: dict[str, Any]) -> Any:
        # 调用瞬间再判一次活性：即使 tools/list 时插件还是 active，停用后的迟到调用
        # 也必须回 6025，而不是把请求转进已经 dispose 的 capability。
        if not runtime.is_active(spec.owner):
            raise AppError(CODE_PLUGIN_NOT_ENABLED, f"插件 {spec.owner} 未启用或未激活")
        # 危险确认只认顶层 `confirm is True`（字符串 "true"、1、force=true 都不算），
        # force 只作为 start_service 等业务参数原样透传，绝不映射为确认。
        confirm = args.get("confirm") is True
        payload = dict(args)
        invoke = getattr(runtime, "invoke_capability", None)
        if callable(invoke):
            return invoke(spec.fqn, payload, confirm)
        return runtime.capabilities.invoke(spec.fqn, payload, confirm=confirm)

    return McpTool(
        name=spec.name,
        # 描述与 input_schema 完全照抄旧 tools.py（避免新旧客户端参数形状不一致）。
        description=metadata.description,
        input_schema=metadata.input_schema,
        handler=handler,
        write=spec.write,
        dangerous=spec.dangerous,
        domain=spec.domain,
    )


def build_shell_tools(runtime: Any) -> list[McpTool]:
    """构造当前时刻的壳 MCP 工具清单：固定 3 个 + 属主 active 的原 24 工具名。"""
    tools: list[McpTool] = [
        _make_list_plugins_tool(runtime),
        _make_list_capabilities_tool(runtime),
        _make_invoke_capability_tool(runtime),
    ]
    # 同一次构建内每个属主只问一次 is_active，避免在一次 tools/list 中出现半新半旧视图。
    active_cache: dict[str, bool] = {}
    for spec in LEGACY_TOOL_SPECS:
        if spec.owner not in active_cache:
            active_cache[spec.owner] = bool(runtime.is_active(spec.owner))
        if active_cache[spec.owner]:
            tools.append(_make_legacy_tool(runtime, spec))
    return tools


__all__ = [
    "SHELL_FIXED_TOOL_NAMES",
    "LEGACY_TOOL_SPECS",
    "LEGACY_TOOL_BY_NAME",
    "LegacyToolSpec",
    "build_shell_tools",
]
