"""服务覆盖层数据源（`apphub.service-overlay-source` 端口实现）。

方向唯一（§4.4）：`bindings` 表归本插件，`apphub-services` 在合并清单/重载时
通过端口消费本对象，不直接读表、不反向依赖插件实现模块。
"""

from __future__ import annotations

import logging
import types
from typing import Any

logger = logging.getLogger("apphub.plugin.apphub-apps.overlay")


class ServiceOverlaySource:
    """实现 `apphub.plugin_sdk.ServiceOverlaySourcePort`。"""

    def __init__(self, deployment_service: Any, store: Any) -> None:
        self._deployment_service = deployment_service
        self._store = store

    def augment_specs(self, base_specs: list[Any]) -> list[Any]:
        """把 bindings 表中的托管服务合并到基线 spec 列表上。

        复用 `DeploymentService.augment_config` 的幂等与冲突告警逻辑：这里构造一个
        轻量配置对象喂进去，只取合并后的 `services`（警告不跨插件传递，仅记日志）。
        注意该对象不是 dataclass，`augment_config` 已兼容非 dataclass 配置对象。
        """
        base = list(base_specs or ())
        config = types.SimpleNamespace(services=tuple(base), warnings=())
        result = self._deployment_service.augment_config(config)
        warnings = list(getattr(result, "warnings", ()) or ())
        for warning in warnings:
            if warning:
                logger.warning("托管服务合并告警：%s", warning)
        return list(getattr(result, "services", ()) or ())

    def overlay_signature(self) -> tuple:
        """覆盖层数据指纹：`(绑定行数, 最大 updated_at)`，供 services 插件缓存失效。"""
        try:
            row = self._store.query_one(
                "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS t FROM bindings"
            )
            if not row:
                return (0, 0.0)
            return (int(row.get("n") or 0), float(row.get("t") or 0.0))
        except Exception:  # noqa: BLE001 - 读不到绑定表就按无绑定处理
            return (0, 0.0)


__all__ = ["ServiceOverlaySource"]
