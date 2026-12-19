"""调试 MCP 的进程装配。

环境变量（`APPHUB_*` 优先，回退旧名 `DEPLOYHUB_*`，由 `env_compat.get_env` 统一处理）：
- `APPHUB_MCP=on`（兼容 `DEPLOYHUB_MCP`）：总开关，默认关闭；
- `APPHUB_MCP_PORT=5102`（兼容 `DEPLOYHUB_MCP_PORT`）：监听端口，默认 5102，
  可给 0 让系统分配随机端口（测试用）。
- `APPHUB_MCP_EXPOSE_PLUGIN_TOOLS`（D-05）：默认开启；设为 0/false/off/no 时，
  新版壳 MCP 只暴露固定 3 个工具（`list_plugins`/`list_capabilities`/`invoke_capability`），
  不再输出附录 B 的 24 个旧工具名。

只绑定 `127.0.0.1`：MCP 是调试接口，不对外网/局域网开放，也不需要令牌。
宿主调用 `maybe_start_shell_mcp(runtime)`，把返回的 listener 保存到生命周期对象里，
关闭时调 `listener.stop()`。
"""

from __future__ import annotations

import logging
from typing import Any

from apphub.adapters.inbound.mcp.server import McpListener, McpServer, start_listener
from apphub.adapters.inbound.mcp.shell_tools import SHELL_FIXED_TOOL_NAMES, build_shell_tools
from apphub.env_compat import get_env

logger = logging.getLogger("apphub.mcp")

DEFAULT_MCP_PORT = 5102
DEFAULT_HOST = "127.0.0.1"


def mcp_enabled() -> bool:
    value = (get_env("MCP", "") or "").strip().lower()
    return value in {"on", "1", "true", "yes"}


def mcp_port() -> int:
    raw = (get_env("MCP_PORT", "") or "").strip()
    if not raw:
        return DEFAULT_MCP_PORT
    try:
        port = int(raw)
    except ValueError:
        return DEFAULT_MCP_PORT
    return port if 0 <= port <= 65535 else DEFAULT_MCP_PORT


def mcp_expose_plugin_tools() -> bool:
    """D-05 开关：是否在壳 MCP 中输出原 24 工具名的过渡转发；默认开启。"""
    value = (get_env("MCP_EXPOSE_PLUGIN_TOOLS", "") or "").strip().lower()
    if not value:
        return True
    return value not in {"0", "false", "off", "no"}


# ---------------------------------------------------------------- 新版壳 MCP（插件化后）


def _shell_tools_for(runtime: Any):
    """每次 provider 求值时重新构造：3 固定工具 + 当前 active 属主的旧工具名。"""
    tools = build_shell_tools(runtime)
    if mcp_expose_plugin_tools():
        return tools
    # 关闭过渡 B：无论插件是否 active，只保留 3 个固定工具（D-05 最终口径）。
    return [tool for tool in tools if tool.name in SHELL_FIXED_TOOL_NAMES]


def start_shell_mcp(
    runtime: Any, *, host: str = DEFAULT_HOST, port: int = DEFAULT_MCP_PORT
) -> McpListener:
    """新版壳 MCP：版本号 0.2.0，使用动态 tools_provider（不预生成静态清单）。"""
    server = McpServer(
        "apphub",
        "0.2.0",
        [],
        tools_provider=lambda: _shell_tools_for(runtime),
    )
    return start_listener(server, host=host, port=port)


def maybe_start_shell_mcp(
    runtime: Any, *, host: str = DEFAULT_HOST, port: int | None = None
) -> McpListener | None:
    """开关打开时启动新版壳 MCP；默认关闭返回 None。`port=None` 时沿用 mcp_port()。"""
    if not mcp_enabled():
        return None
    actual_port = mcp_port() if port is None else int(port)
    try:
        listener = start_shell_mcp(runtime, host=host, port=actual_port)
    except OSError as exc:
        logger.warning("apphub 壳 MCP 启动失败（端口 %s）：%s", actual_port, exc)
        return None
    logger.info("apphub 壳 MCP 已启动：%s", listener.url)
    return listener
