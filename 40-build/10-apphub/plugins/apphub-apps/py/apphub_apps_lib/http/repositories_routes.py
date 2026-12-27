"""仓库与配置的 HTTP 路由（`/api/repositories` 槽，共 20 条）。

相对路径写法：原 `GET /api/repositories` 与 `GET /api/repositories/settings`
分别落到 `"/"` 与 `"/settings"`；`/dingtalk/*` 是钉盘授权与钉盘仓库源管理端点。
"""

from __future__ import annotations

from fastapi import APIRouter, Body
from fastapi.responses import Response
from pydantic import BaseModel

from apphub.plugin_sdk import CODE_BAD_REQUEST, CODE_CONFIG_INVALID, AppError, envelope


class RefreshBody(BaseModel):
    source_id: str | None = None


class ExportBody(BaseModel):
    include_secrets: bool = False


class PreviewBody(BaseModel):
    text: str = ""


class ImportConfigBody(BaseModel):
    text: str = ""
    confirm: bool = False


class DingTalkSettingsBody(BaseModel):
    dws_path: str | None = None


class DingTalkLoginBody(BaseModel):
    account_id: str | None = None


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def build_repositories_router(repository_service) -> APIRouter:
    """构造 `/api/repositories` 槽的 APIRouter（11 条相对路径）。"""
    router = APIRouter()

    def call(action, *args, config: bool = False, **kwargs):
        try:
            return action(*args, **kwargs)
        except ValueError as exc:
            code = CODE_CONFIG_INVALID if config else CODE_BAD_REQUEST
            raise AppError(
                code,
                str(exc),
                field="config" if config else "repositories",
            ) from exc

    @router.get("/settings")
    def get_settings() -> dict:
        return envelope(data=call(repository_service.settings))

    @router.put("/settings")
    def put_settings(body: dict = Body(...)) -> dict:
        return envelope(data=call(repository_service.update_settings, body))

    @router.get("/")
    def list_repositories(
        q: str = "",
        category: str = "",
        source_id: str = "",
        page: int = 1,
        page_size: int = 100,
        refresh: str = "0",
        grouped: bool = False,
    ) -> dict:
        return envelope(
            data=call(
                repository_service.list_catalog,
                q=q,
                category=category,
                source_id=source_id,
                page=page,
                page_size=page_size,
                refresh=_truthy(refresh),
                grouped=grouped,
            )
        )

    @router.get("/icon")
    def repository_icon(source_id: str, app_key: str, version: str) -> Response:
        found = call(repository_service.get_catalog_icon, source_id, app_key, version)
        if not found:
            return Response(status_code=404)
        data, media = found
        return Response(
            data,
            media_type=media,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/items")
    def add_item(body: dict = Body(...)) -> dict:
        return envelope(data=call(repository_service.add_manual_item, body))

    @router.post("/items/remove")
    def remove_item(body: dict = Body(...)) -> dict:
        return envelope(data=call(repository_service.remove_manual_item, body))

    @router.post("/refresh")
    def refresh(body: RefreshBody | None = None) -> dict:
        source_id = (body.source_id if body else "") or ""
        return envelope(data=call(repository_service.refresh, source_id))

    @router.post("/config/export")
    def export_config(body: ExportBody | None = None) -> dict:
        include_secrets = bool(body.include_secrets) if body else False
        return envelope(
            data=call(
                repository_service.export_config,
                include_secrets=include_secrets,
                config=True,
            )
        )

    @router.post("/config/preview")
    def preview_config(body: PreviewBody) -> dict:
        return envelope(data=call(repository_service.preview_config, body.text, config=True))

    @router.post("/config/import")
    def import_config(body: ImportConfigBody) -> dict:
        return envelope(
            data=call(
                repository_service.import_config,
                body.text,
                confirm=bool(body.confirm),
                config=True,
            )
        )

    @router.post("/config/restore")
    def restore_config() -> dict:
        return envelope(data=call(repository_service.restore_config, config=True))

    # --------------------------------------------------------- 钉盘授权与钉盘仓库源

    @router.get("/dingtalk/accounts")
    def list_dingtalk_accounts() -> dict:
        return envelope(data=call(repository_service.dingtalk_accounts))

    @router.put("/dingtalk/settings")
    def put_dingtalk_settings(body: DingTalkSettingsBody) -> dict:
        return envelope(
            data=call(
                repository_service.update_dingtalk_settings,
                body.model_dump(exclude_unset=True),
                config=True,
            )
        )

    @router.post("/dingtalk/accounts/login")
    def start_dingtalk_login(body: DingTalkLoginBody | None = None) -> dict:
        payload = body.model_dump(exclude_unset=True) if body else {}
        return envelope(data=call(repository_service.start_dingtalk_login, payload))

    @router.get("/dingtalk/accounts/login/{session_id}")
    def get_dingtalk_login(session_id: str) -> dict:
        return envelope(data=call(repository_service.dingtalk_login_status, session_id))

    @router.post("/dingtalk/accounts/login/{session_id}/cancel")
    def cancel_dingtalk_login(session_id: str) -> dict:
        return envelope(data=call(repository_service.cancel_dingtalk_login, session_id))

    @router.get("/dingtalk/accounts/{account_id}/spaces")
    def list_dingtalk_spaces(account_id: str) -> dict:
        return envelope(data=call(repository_service.dingtalk_spaces, account_id))

    @router.get("/dingtalk/accounts/{account_id}/folders")
    def list_dingtalk_folders(
        account_id: str,
        folder_id: str = "",
        space_id: str = "",
        space_type: str = "",
    ) -> dict:
        return envelope(
            data=call(
                repository_service.dingtalk_folders,
                account_id,
                folder_id,
                space_id=space_id,
                space_type=space_type,
            )
        )

    @router.post("/dingtalk/accounts/{account_id}/spaces/add")
    def add_dingtalk_sources(account_id: str, body: dict = Body(...)) -> dict:
        return envelope(
            data=call(repository_service.dingtalk_add_sources, account_id, body)
        )

    @router.delete("/dingtalk/accounts/{account_id}")
    def delete_dingtalk_account(account_id: str) -> dict:
        return envelope(data=call(repository_service.delete_dingtalk_account, account_id))

    return router


__all__ = ["build_repositories_router"]
