"""壳普通路由：鉴权状态/登录与控制台设置兼容门面。

- `GET/POST /api/auth/status|login`：开屏判断是否需要登录、验证令牌；
- `GET/PUT /api/console/settings`：壳 3 键 + 插件 legacy 聚合字段的唯一兼容入口。
  组合根注入聚合门面时调用 `aggregate()/apply(patch)`；未注入时退回
  `ConsoleSettingsStore.get()/update()`，保证单测与过渡期行为一致。
"""

from __future__ import annotations

from typing import Any

from fastapi import Body, FastAPI
from pydantic import BaseModel

from apphub.adapters.inbound.shell_http.envelope import envelope
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_UNAUTHORIZED,
    AppError,
)


class LoginBody(BaseModel):
    token: str = ""


def _require_console_settings(console_settings: Any) -> Any:
    if console_settings is None:
        raise AppError(CODE_BAD_REQUEST, "控制台设置未装配（检查组合根）", field="console")
    return console_settings


def _aggregate(console_facade: Any, console_settings: Any) -> dict:
    """读当前聚合设置：有聚合门面就用门面，否则退回控制台自身设置。"""
    if console_facade is not None:
        aggregate_fn = getattr(console_facade, "aggregate", None)
        if not callable(aggregate_fn):
            raise AppError(CODE_BAD_REQUEST, "控制台聚合门面缺少 aggregate()", field="console")
        result = aggregate_fn()
        return dict(result) if isinstance(result, dict) else {}
    store = _require_console_settings(console_settings)
    return dict(store.get().to_dict())


def _apply(console_facade: Any, console_settings: Any, patch: dict) -> dict:
    """应用补丁并返回聚合结果 + `restart_required`。

    `restart_required` 仅在 `bind_host`/`bind_port` 变化时为 True：其余字段热生效，
    监听地址要等下一次 `uvicorn.run` 才真正绑定。门面没回这个字段时由壳兜底计算。
    """
    if not isinstance(patch, dict):
        raise AppError(CODE_BAD_REQUEST, "控制台设置补丁必须是 JSON 对象", field="settings")
    if console_facade is not None:
        before = _aggregate(console_facade, console_settings)
        apply_fn = getattr(console_facade, "apply", None)
        if not callable(apply_fn):
            raise AppError(CODE_BAD_REQUEST, "控制台聚合门面缺少 apply()", field="console")
        try:
            result = apply_fn(patch)
        except (TypeError, ValueError) as exc:
            raise AppError(CODE_BAD_REQUEST, f"设置非法：{exc}", field="settings") from exc
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], bool):
            data = dict(result[0]) if isinstance(result[0], dict) else {}
            data["restart_required"] = result[1]
        elif isinstance(result, dict):
            data = dict(result)
        else:
            raise AppError(CODE_BAD_REQUEST, "控制台聚合门面返回了无法识别的结果", field="settings")
        if "restart_required" not in data:
            data["restart_required"] = (
                before.get("bind_host"),
                before.get("bind_port"),
            ) != (data.get("bind_host"), data.get("bind_port"))
        return data

    store = _require_console_settings(console_settings)
    before_settings = store.get()
    try:
        after_settings = store.update(patch)
    except (TypeError, ValueError) as exc:
        raise AppError(CODE_BAD_REQUEST, f"设置非法：{exc}", field="settings") from exc
    restart = (before_settings.bind_host, before_settings.bind_port) != (
        after_settings.bind_host,
        after_settings.bind_port,
    )
    return {**after_settings.to_dict(), "restart_required": restart}


def register_settings_routes(
    app: FastAPI,
    *,
    console_settings: Any,
    console_facade: Any = None,
) -> None:
    """注册鉴权与 `/api/console/settings`（壳普通路由）。"""

    @app.get("/api/auth/status")
    def auth_status() -> dict:
        """界面开屏先问这一句：要不要登录，决定显示遮罩还是直接进控制台。"""
        required = bool(console_settings is not None and console_settings.enabled)
        return envelope(data={"required": required})

    @app.post("/api/auth/login")
    def auth_login(body: LoginBody) -> dict:
        if console_settings is None or not console_settings.enabled:
            return envelope(data={"required": False, "ok": True})
        if not console_settings.verify(body.token):
            raise AppError(CODE_UNAUTHORIZED, "访问令牌不正确", field="token")
        return envelope(data={"required": True, "ok": True})

    @app.get("/api/console/settings")
    def get_console_settings() -> dict:
        return envelope(data=_aggregate(console_facade, console_settings))

    @app.put("/api/console/settings")
    def put_console_settings(patch: dict = Body(...)) -> dict:
        """改设置：门面负责把壳 3 键与插件 legacy 键拆分落盘；监听地址变化回 restart_required。"""
        return envelope(data=_apply(console_facade, console_settings, patch))


__all__ = ["LoginBody", "register_settings_routes"]
