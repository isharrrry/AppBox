"""壳管理路由：`/api/plugins*`（插件列表、安装、启停、重载、确认、偏好与设置）。

本文件只做 HTTP 传输映射与轻量参数校验；状态机、包摘要、consent、卸载约束
全部由 `PluginRuntime` 负责。所有响应仍走统一 envelope，业务失败 HTTP 200。

注册顺序很重要：`/api/plugins/available` 与 `/api/plugins/install` 是静态路径，
必须先于 `/api/plugins/{plugin_id}` 系列注册，避免被动态段吃掉。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, Request
from pydantic import BaseModel, StrictBool
from starlette.concurrency import run_in_threadpool

from apphub.adapters.inbound.shell_http.envelope import envelope
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_NOT_ENABLED,
    CODE_PLUGIN_NOT_FOUND,
    CODE_PLUGIN_PACKAGE,
    AppError,
)

logger = logging.getLogger("apphub.http.plugins")

# 与 PackageInstaller 的归档上限一致：上传层先挡一次，避免把超大 body 全读进磁盘再报错。
MAX_PLUGIN_UPLOAD_BYTES = 128 * 1024 * 1024

_RAW_UPLOAD_CONTENT_TYPES = frozenset(
    {"application/octet-stream", "application/zip", "application/x-zip-compressed"}
)


class ConsentBody(BaseModel):
    digest: str
    confirm: StrictBool = False


class PluginPatchBody(BaseModel):
    pinned: bool | None = None
    preferred_providers: dict[str, str] | None = None
    route_overrides: dict[str, str] | None = None


class PluginSettingsPutBody(BaseModel):
    patch: dict
    fingerprint: str | None = None


def _provided_fields(body: BaseModel) -> set[str]:
    """Pydantic v2 的 model_fields_set；兼容旧版用 __fields_set__。"""
    fields = getattr(body, "model_fields_set", None)
    if fields is None:
        fields = getattr(body, "__fields_set__", set())
    return set(fields or ())


def _assert_known_plugin(runtime: Any, plugin_id: str) -> None:
    """尽量先判插件存在（6026）；最小 fake runtime 没实现 get_plugin 时跳过。"""
    getter = getattr(runtime, "get_plugin", None)
    if not callable(getter):
        return
    try:
        info = getter(plugin_id)
    except AppError:
        raise
    except Exception:  # noqa: BLE001 - 兼容某些 fake 直接抛 KeyError
        return
    if info is None:
        raise AppError(CODE_PLUGIN_NOT_FOUND, f"插件不存在：{plugin_id}", field="plugin_id")


def _resolve_available_package(runtime: Any, package_id: str) -> dict[str, Any]:
    """把一键安装的 `package_id` 解析成 `runtime.install_package` 认识的路径参数。"""
    getter = getattr(runtime, "available_packages", None)
    entries = getter() if callable(getter) else []
    for item in entries or []:
        if not isinstance(item, dict):
            continue
        manifest = item.get("manifest") if isinstance(item.get("manifest"), dict) else {}
        identities = {
            str(item.get("id") or ""),
            str(item.get("plugin_id") or ""),
            str(item.get("pluginId") or ""),
            str(item.get("package_id") or ""),
            str(item.get("packageId") or ""),
            str(item.get("dir_name") or ""),
            str(manifest.get("id") or ""),
        }
        if package_id not in identities:
            continue
        # 优先给目录（不用解压）；没有目录再给 zip 文件路径。
        for key in (
            "dir_path",
            "dirPath",
            "path",
            "package_path",
            "packagePath",
            "package_dir",
            "packageDir",
            "dir",
            "source_dir",
            "sourceDir",
            "source_path",
            "sourcePath",
            "file_path",
            "filePath",
            "zip_path",
            "zipPath",
            "zip",
        ):
            value = item.get(key)
            if not value:
                continue
            text = str(value)
            if key in ("zip_path", "zipPath", "zip") or text.lower().endswith(".zip"):
                return {"zip_path": text}
            return {"dir_path": text}
        raise AppError(
            CODE_PLUGIN_PACKAGE,
            f"官方包 {package_id} 缺少可安装路径（dir_path/zip_path）",
            field="package_id",
        )
    raise AppError(
        CODE_PLUGIN_NOT_FOUND,
        f"没有可安装的插件包：{package_id}",
        field="package_id",
    )


def _install_kwargs_from_payload(runtime: Any, payload: dict) -> dict[str, Any]:
    dir_path = payload.get("dir_path")
    package_id = payload.get("package_id")
    if dir_path:
        if not isinstance(dir_path, str):
            raise AppError(CODE_BAD_REQUEST, "dir_path 必须是字符串", field="dir_path")
        return {"dir_path": dir_path}
    if package_id:
        if not isinstance(package_id, str):
            raise AppError(CODE_BAD_REQUEST, "package_id 必须是字符串", field="package_id")
        return _resolve_available_package(runtime, package_id)
    raise AppError(
        CODE_BAD_REQUEST,
        "安装请求需要 dir_path 或 package_id",
        field="body",
    )


def _safe_filename(raw_header: str | None) -> str:
    """X-Filename 可能带 URL 编码与目录；只取文件名用于日志，不参与落盘路径。"""
    text = unquote(str(raw_header or "")).replace("\\", "/")
    name = text.rsplit("/", 1)[-1].strip()
    if not name or "\x00" in name:
        return "plugin.zip"
    return name


async def _save_raw_upload(request: Request) -> Path:
    """把 octet-stream 原始 body 流式写到临时 zip 文件；返回临时文件路径。"""
    declared = str(request.headers.get("content-length") or "").strip()
    if declared.isdigit() and int(declared) > MAX_PLUGIN_UPLOAD_BYTES:
        raise AppError(
            CODE_PLUGIN_PACKAGE,
            f"插件包过大（上限 {MAX_PLUGIN_UPLOAD_BYTES // 1024 // 1024} MB）",
            field="file",
        )
    fd, tmp_name = tempfile.mkstemp(prefix="apphub-plugin-", suffix=".zip")
    tmp_path = Path(tmp_name)
    total = 0
    try:
        with os.fdopen(fd, "wb") as handle:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_PLUGIN_UPLOAD_BYTES:
                    raise AppError(
                        CODE_PLUGIN_PACKAGE,
                        f"插件包过大（上限 {MAX_PLUGIN_UPLOAD_BYTES // 1024 // 1024} MB）",
                        field="file",
                    )
                handle.write(chunk)
        if total == 0:
            raise AppError(CODE_BAD_REQUEST, "上传的插件包为空", field="file")
        return tmp_path
    except BaseException:
        # 出错时自己清理；成功时由调用方在 install_package 返回后清理。
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _settings_hub(runtime: Any) -> Any:
    hub = getattr(runtime, "settings_hub", None)
    if hub is None:
        raise AppError(CODE_PLUGIN_NOT_ENABLED, "插件设置中心未就绪", field="settings")
    return hub


def register_plugins_routes(app: FastAPI, *, runtime: Any) -> None:
    # ---------------------------------------------------------- 列表与可安装包
    @app.get("/api/plugins")
    def list_plugins() -> dict:
        return envelope(data=runtime.list_plugins_payload())

    @app.get("/api/plugins/available")
    def list_available_packages() -> dict:
        return envelope(data=runtime.available_packages())

    # ---------------------------------------------------------- 安装（JSON 路径或原始 zip）
    @app.post("/api/plugins/install")
    async def install_plugin(
        request: Request,
        enable: bool = True,
        auto_enable: bool | None = None,
    ) -> dict:
        """安装插件包。

        - `application/json`：`{dir_path}` 直接读本机目录，或 `{package_id}` 从 packages/ 一键安装；
        - `application/octet-stream`：zip 原始 body + `X-Filename` 头（避免 multipart 解析开销）。
        """
        content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if content_type in _RAW_UPLOAD_CONTENT_TYPES:
            filename = _safe_filename(request.headers.get("x-filename"))
            tmp_path: Path | None = None
            try:
                tmp_path = await _save_raw_upload(request)
                call_kwargs: dict[str, Any] = {
                    "zip_path": str(tmp_path),
                    "enable": bool(enable),
                }
                if auto_enable is not None:
                    call_kwargs["auto_enable"] = bool(auto_enable)
                logger.info("安装插件包（上传）：%s", filename)
                result = await run_in_threadpool(lambda: runtime.install_package(**call_kwargs))
                return envelope(data=result)
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("清理上传临时文件失败：%s", tmp_path, exc_info=True)

        # 其余情况按 JSON 处理；手写解析让坏 JSON 也走 envelope 而不是 422 原生 detail。
        raw_body = await request.body()
        try:
            payload = json.loads(raw_body.decode("utf-8") if raw_body else "{}")
        except (UnicodeDecodeError, ValueError) as exc:
            raise AppError(CODE_BAD_REQUEST, "安装请求体不是合法 JSON", field="body") from exc
        if not isinstance(payload, dict):
            raise AppError(CODE_BAD_REQUEST, "安装请求体必须是 JSON 对象", field="body")
        call_kwargs = _install_kwargs_from_payload(runtime, payload)
        call_kwargs["enable"] = bool(enable)
        if auto_enable is not None:
            call_kwargs["auto_enable"] = bool(auto_enable)
        result = await run_in_threadpool(lambda: runtime.install_package(**call_kwargs))
        return envelope(data=result)

    # ---------------------------------------------------------- 生命周期动作
    @app.post("/api/plugins/{plugin_id}/enable")
    def enable_plugin(plugin_id: str) -> dict:
        return envelope(data=runtime.enable(plugin_id))

    @app.post("/api/plugins/{plugin_id}/disable")
    def disable_plugin(plugin_id: str) -> dict:
        return envelope(data=runtime.disable(plugin_id))

    @app.post("/api/plugins/{plugin_id}/reload")
    def reload_plugin(plugin_id: str) -> dict:
        return envelope(data=runtime.reload(plugin_id))

    @app.post("/api/plugins/{plugin_id}/ensure-active")
    def ensure_plugin_active(plugin_id: str) -> dict:
        return envelope(data=runtime.ensure_active(plugin_id))

    @app.post("/api/plugins/{plugin_id}/consent")
    def consent_plugin(plugin_id: str, body: ConsentBody) -> dict:
        return envelope(data=runtime.set_consent(plugin_id, body.digest, bool(body.confirm)))

    # ---------------------------------------------------------- 偏好（pinned / provider / route override）
    @app.patch("/api/plugins/{plugin_id}")
    def patch_plugin(plugin_id: str, body: PluginPatchBody) -> dict:
        """一次 PATCH 可同时改 pinned、preferred_providers、route_overrides。

        返回最新整包插件快照（与 `GET /api/plugins` 同形），前端写入后无需再拼。
        """
        provided = _provided_fields(body)
        changed: dict[str, Any] = {}
        if "pinned" in provided and body.pinned is not None:
            changed["plugin"] = runtime.set_state_plugin_fields(plugin_id, pinned=bool(body.pinned))
        if "preferred_providers" in provided and body.preferred_providers is not None:
            changed["preferred_providers"] = runtime.set_preferred_providers(dict(body.preferred_providers))
        if "route_overrides" in provided and body.route_overrides is not None:
            changed["route_overrides"] = runtime.set_route_overrides(dict(body.route_overrides))
        payload_fn = getattr(runtime, "list_plugins_payload", None)
        data = payload_fn() if callable(payload_fn) else changed
        return envelope(data=data)

    # ---------------------------------------------------------- 插件设置（纯偏好 settings.json）
    @app.get("/api/plugins/{plugin_id}/settings")
    def get_plugin_settings(plugin_id: str) -> dict:
        _assert_known_plugin(runtime, plugin_id)
        return envelope(data=_settings_hub(runtime).get_snapshot(plugin_id))

    @app.put("/api/plugins/{plugin_id}/settings")
    def put_plugin_settings(plugin_id: str, body: PluginSettingsPutBody) -> dict:
        """保存纯偏好补丁（JSON body，不用 multipart）；返回最新 snapshot。"""
        _assert_known_plugin(runtime, plugin_id)
        hub = _settings_hub(runtime)
        saved = hub.save(plugin_id, dict(body.patch), fingerprint=body.fingerprint)
        if not isinstance(saved, dict):
            saved = hub.get_snapshot(plugin_id)
        return envelope(data=saved)

    # ---------------------------------------------------------- 卸载（必须显式确认）
    @app.delete("/api/plugins/{plugin_id}")
    def uninstall_plugin(
        plugin_id: str,
        confirm: bool = False,
        purge_data: bool = False,
    ) -> dict:
        if confirm is not True:
            raise AppError(
                CODE_BAD_REQUEST,
                "卸载插件需要显式传 confirm=true 确认",
                field="confirm",
            )
        return envelope(data=runtime.uninstall(plugin_id, purge_data=bool(purge_data)))


__all__ = [
    "ConsentBody",
    "MAX_PLUGIN_UPLOAD_BYTES",
    "PluginPatchBody",
    "PluginSettingsPutBody",
    "register_plugins_routes",
]
