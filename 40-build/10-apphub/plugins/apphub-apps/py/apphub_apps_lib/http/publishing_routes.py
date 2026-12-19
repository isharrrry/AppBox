"""发布的 HTTP 路由（`/api/publishing` 槽，共 7 条）。

只做参数形状与传输映射，业务校验与错误码全在 `PublishingService` 里。
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from apphub.plugin_sdk import CODE_BAD_REQUEST, AppError, envelope


class PublishingSettingsBody(BaseModel):
    enabled: bool | None = None
    bind_host: str | None = None
    bind_port: int | None = None
    allow_upload: bool | None = None
    public_url: str | None = None


class CreatePublishedItemBody(BaseModel):
    install_id: str
    name: str | None = None
    version: str | None = None
    visible: bool = True


class CreateShareBody(BaseModel):
    label: str = ""
    permission: str = "read"
    scopes: list[str] | None = None
    expires_in_s: float | None = None
    public_url: str | None = None


class PushBody(BaseModel):
    install_id: str
    source_id: str


def build_publishing_router(publishing_service) -> APIRouter:
    """构造 `/api/publishing` 槽的 APIRouter（7 条相对路径）。"""
    router = APIRouter()

    def call(action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except ValueError as exc:
            raise AppError(CODE_BAD_REQUEST, str(exc)) from exc

    @router.get("/")
    def get_publishing() -> dict:
        return envelope(data=call(publishing_service.status))

    @router.put("/settings")
    def put_publishing_settings(body: PublishingSettingsBody) -> dict:
        patch = body.model_dump(exclude_unset=True)
        return envelope(data=call(publishing_service.update_settings, patch))

    @router.post("/items")
    def create_publishing_item(body: CreatePublishedItemBody) -> dict:
        view = call(
            publishing_service.create_snapshot,
            body.install_id,
            name=body.name,
            version=body.version,
            visible=body.visible,
        )
        return envelope(data=view)

    @router.delete("/items/{item_id}")
    def delete_publishing_item(item_id: str) -> dict:
        return envelope(data=call(publishing_service.delete_item, item_id))

    @router.post("/shares")
    def create_publishing_share(body: CreateShareBody) -> dict:
        result = call(
            publishing_service.create_share,
            label=body.label,
            permission=body.permission,
            scopes=body.scopes,
            expires_in_s=body.expires_in_s,
            public_url=body.public_url,
        )
        return envelope(data=result)

    @router.delete("/shares/{share_id}")
    def revoke_publishing_share(share_id: str) -> dict:
        return envelope(data=call(publishing_service.revoke_share, share_id))

    @router.post("/push")
    def push_publishing(body: PushBody) -> dict:
        return envelope(
            data=call(publishing_service.push, body.install_id, body.source_id)
        )

    return router


__all__ = ["build_publishing_router"]
