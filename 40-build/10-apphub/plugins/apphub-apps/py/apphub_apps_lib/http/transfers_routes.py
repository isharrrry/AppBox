"""传输与下载的 HTTP 路由（`/api/transfers` 槽，共 7 条）。"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from apphub.plugin_sdk import CODE_BAD_REQUEST, AppError, envelope


class DownloadBody(BaseModel):
    source_id: str = ""
    app_key: str = ""
    version: str = ""
    name: str | None = None
    url: str | None = None
    init_file: str | None = None
    # 前端目录项里的 item_type 可能是字符串或数字，统一在 service 层转 int。
    item_type: int | str | None = None
    digest: str | None = None
    size_bytes: int | None = None
    # P7：下载确认弹窗里的「下载后部署并启用包内 apphub 插件」勾选值。
    # None 表示旧客户端未提供，由壳按插件设置里的 auto_deploy_plugins 默认值决定。
    deploy_plugins: bool | None = None


class ClearBody(BaseModel):
    """清历史请求：只接受显式 id 列表。

    `ids` 缺失 / null 时保持为空，用例层会返回 `{removed: 0}`，
    绝不能把它当成「清空全部历史」。
    """

    ids: list[str] | None = None


def build_transfers_router(transfer_service) -> APIRouter:
    """构造 `/api/transfers` 槽的 APIRouter（7 条相对路径）。"""
    router = APIRouter()

    def call(action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except ValueError as exc:
            raise AppError(CODE_BAD_REQUEST, str(exc), field="transfers") from exc

    @router.get("/")
    def list_transfers() -> dict:
        return envelope(data=call(transfer_service.list_transfers))

    @router.post("/download")
    def start_download(body: DownloadBody) -> dict:
        return envelope(data=call(transfer_service.start_download, body.model_dump()))

    # 静态路径 `/clear` 放在 `/{task_id}/...` 之前，避免被路径参数误吞。
    @router.post("/clear")
    def clear_transfers(body: ClearBody | None = None) -> dict:
        ids = body.ids if body is not None else None
        return envelope(data=call(transfer_service.clear_transfers, ids))

    @router.post("/{task_id}/pause")
    def pause(task_id: str) -> dict:
        return envelope(data=call(transfer_service.pause, task_id))

    @router.post("/{task_id}/resume")
    def resume(task_id: str) -> dict:
        return envelope(data=call(transfer_service.resume, task_id))

    @router.post("/{task_id}/cancel")
    def cancel(task_id: str) -> dict:
        return envelope(data=call(transfer_service.cancel, task_id))

    @router.post("/{task_id}/cleanup")
    def cleanup(task_id: str) -> dict:
        return envelope(data=call(transfer_service.cleanup, task_id))

    return router


__all__ = ["build_transfers_router"]
