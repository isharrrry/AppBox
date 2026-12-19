"""资源上报共享模型的兼容转发。

具体配置与 payload 组装函数定义在 `apphub.application.shared.models`，
插件侧统一通过 `apphub.plugin_sdk` 使用，避免跨插件直接 import 内核实现。
"""

import socket

from apphub.plugin_sdk import (
    DEFAULT_RESOURCE_INTERVAL_S as DEFAULT_INTERVAL_S,
    DEFAULT_RESOURCE_ROLE as DEFAULT_ROLE,
    DEFAULT_RESOURCE_URL as DEFAULT_URL,
    MAX_RESOURCE_EXTENSIONS as MAX_EXTENSIONS,
    MAX_RESOURCE_INTERVAL_S as MAX_INTERVAL_S,
    MAX_RESOURCE_NODE_ID as MAX_NODE_ID,
    MAX_RESOURCE_ROLE as MAX_ROLE,
    MIN_RESOURCE_INTERVAL_S as MIN_INTERVAL_S,
    ResourceReportConfig,
)
from apphub.plugin_sdk import STATUS_FAILED, STATUS_RUNNING

__all__ = [
    "DEFAULT_URL", "DEFAULT_ROLE", "DEFAULT_INTERVAL_S", "MAX_NODE_ID", "MAX_ROLE",
    "MAX_EXTENSIONS", "MIN_INTERVAL_S", "MAX_INTERVAL_S", "ResourceReportConfig",
    "build_payload", "service_extensions", "network_extensions",
]


def build_payload(config: ResourceReportConfig, snapshot: dict, extensions: list[dict]) -> dict:
    """组装 `POST /api/resources/heartbeat` 的请求体。"""
    payload = {
        "node_id": config.resolved_node_id(),
        "role": config.role,
        "cpu": snapshot.get("cpu"),
        "mem": snapshot.get("mem"),
        "disk": snapshot.get("disk"),
        "gpu": snapshot.get("gpu"),
        "net": snapshot.get("net"),
    }
    if config.include_services:
        # 条目摘要 + 本机网络概况：扩展监视要能一眼看出「哪台机器、什么地址、跑得多满」。
        payload["extensions"] = (list(extensions) + network_extensions(snapshot.get("net")))[
            :MAX_EXTENSIONS
        ]
    return payload


def service_extensions(states: list) -> list[dict]:
    """条目摘要：合成**一条**文本，`extensions` 一行就够，不铺成四行。

    扩展监视那张表是逐条读的：四条计数各占一行会把它挤成流水账，
    而它们本来就是同一件事的四个数。
    """
    total = len(states)
    running = sum(1 for state in states if state.status == STATUS_RUNNING)
    failed = sum(1 for state in states if state.status == STATUS_FAILED)
    watching = sum(1 for state in states if state.watchdog and not state.watch_suppressed)
    parts = [f"{total} 个条目", f"{running} 运行"]
    if failed:
        parts.append(f"{failed} 失败")
    parts.append(f"{watching} 值守")
    return [{"key": "deploy_summary", "label": "条目", "unit": "", "value": " · ".join(parts)}]


def network_extensions(net: dict | None) -> list[dict]:
    """本机网络概况：IP、网卡、当前收发速率。

    速率首次采样只有基线（`None`）：照实说「下一轮才有」，不写 0 冒充没流量。
    """
    if not net:
        return []
    rows: list[dict] = []
    ip = net.get("ip")
    if ip:
        rows.append({"key": "net_ip", "label": "IP", "unit": "", "value": ip})
    if net.get("iface"):
        rows.append({"key": "net_iface", "label": "网卡", "unit": "", "value": net["iface"]})
    rx, tx = net.get("rx_mbps"), net.get("tx_mbps")
    if rx is not None and tx is not None:
        rows.append(
            {"key": "net_rate", "label": "网速", "unit": "MB/s", "value": f"收 {rx:.2f} · 发 {tx:.2f}"}
        )
    return rows
