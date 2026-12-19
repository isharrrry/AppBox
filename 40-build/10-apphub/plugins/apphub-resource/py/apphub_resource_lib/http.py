"""资源上报 HTTP 接口：视图、改配置、立即上报。

从原 `console_http/api.py` 的 `/api/resource*` 3 条路由迁入，逻辑逐字保留：
- `GET  "/"`      → 配置 + 即将上报的 payload + 上报线程状态；
- `PUT  "/config"` → 只改给了的字段，落盘后立即生效；
- `POST "/report"` → 立刻上报一次（开关关着也发，供「立即上报」与联调）。

本模块返回相对路径的 `APIRouter`（`"/"`、`"/config"`、`"/report"`），由宿主按
`prefix="/api/resource"` 挂到官方槽位上；插件不依赖壳的 FastAPI 实例。
"""

from fastapi import APIRouter
from pydantic import BaseModel

from apphub.plugin_sdk import CODE_BAD_REQUEST, AppError, envelope


class ResourceConfigBody(BaseModel):
    """资源上报配置：只改给了的字段，`None` 表示不动。"""

    enabled: bool | None = None
    url: str | None = None
    token: str | None = None
    node_id: str | None = None
    role: str | None = None
    interval_s: float | None = None
    include_services: bool | None = None


def build_router(resource_settings, resource_reporter) -> APIRouter:
    """构造资源上报路由；`resource_settings` / `resource_reporter` 与旧组合根同形。"""

    router = APIRouter()

    def require_resource() -> None:
        if resource_settings is None or resource_reporter is None:
            raise AppError(CODE_BAD_REQUEST, "资源上报未装配（检查组合根）", field="resource")

    def resource_view() -> dict:
        """配置 + 即将上报的 payload + 上报状态，一次给全，界面不用拼。"""
        return {
            "config": resource_settings.get().to_dict(),
            "payload": resource_reporter.preview(),
            "report": resource_reporter.state(),
        }

    @router.get("/")
    def get_resource() -> dict:
        require_resource()
        return envelope(data=resource_view())

    @router.put("/config")
    def put_resource_config(body: ResourceConfigBody) -> dict:
        """改上报配置：只改给了的字段，落盘后立即生效（线程每轮重读）。"""
        require_resource()
        patch = {key: value for key, value in body.model_dump().items() if value is not None}
        try:
            resource_settings.update(patch)
        except (TypeError, ValueError) as exc:
            raise AppError(CODE_BAD_REQUEST, f"资源上报配置非法：{exc}", field="config") from exc
        return envelope(data=resource_view())

    @router.post("/report")
    def post_resource_report() -> dict:
        """立刻上报一次（开关关着也发，供「立即上报」与联调）。"""
        require_resource()
        result = resource_reporter.report_once(force=True)
        if not result.get("ok"):
            raise AppError(CODE_BAD_REQUEST, result.get("message") or "上报失败", field="report")
        return envelope(data=result)

    return router


__all__ = ["ResourceConfigBody", "build_router"]
