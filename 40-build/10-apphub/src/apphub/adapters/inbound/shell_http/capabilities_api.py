"""壳管理路由：`POST /api/capabilities/invoke`。

只做传输映射；危险确认、超时、JSON 预检都在 `CapabilityRegistry.invoke` 里做。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, StrictBool

from apphub.adapters.inbound.shell_http.envelope import envelope


class CapabilityInvokeBody(BaseModel):
    fqn: str
    args: dict | None = None
    # 严格布尔：只接受 JSON true/false，拒绝 "true"/1/"yes" 这类宽松转换，避免绕过危险确认。
    confirm: StrictBool = False


def register_capabilities_routes(app: FastAPI, *, runtime: Any) -> None:
    @app.post("/api/capabilities/invoke")
    def invoke_capability(body: CapabilityInvokeBody) -> dict:
        args = body.args if isinstance(body.args, dict) else {}
        # 第三个参数是危险确认位：必须严格按布尔传给注册表，避免 "false" 字符串被当真。
        # 走 runtime.invoke_capability：on-demand 插件首次能力调用会先惰性激活（duck-type 兼容测试 fake）。
        invoker = getattr(runtime, "invoke_capability", None)
        if callable(invoker):
            result = invoker(body.fqn, args, bool(body.confirm))
        else:
            result = runtime.capabilities.invoke(body.fqn, args, bool(body.confirm))
        return envelope(data=result)


__all__ = ["CapabilityInvokeBody", "register_capabilities_routes"]
