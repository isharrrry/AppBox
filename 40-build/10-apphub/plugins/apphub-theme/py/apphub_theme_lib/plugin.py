"""apphub-theme 官方插件入口（startup）。

薄 Python 层：只做设置字段的深度校验——把品牌文本/图标与自定义 CSS 变量的校验器登记到
`SettingsHub`。主题三态、皮肤注册表、品牌渲染与首帧兼容都在前端。

说明：旧键 `app_title` / `app_subtitle` / `logo` 从 `console-settings.json` 的一次性迁移
由壳组合根/运行时统一处理，不写在本插件里，避免重复迁移或双写旧文件。
"""

from __future__ import annotations

from .validation import (
    FIELD_VALIDATORS,
    validate_app_subtitle,
    validate_app_title,
    validate_custom_tokens,
    validate_logo,
    validate_theme_settings,
)

PLUGIN_ID = "apphub-theme"


def _settings_hub(ctx):
    """取宿主 SettingsHub。

    `PluginContext` 的 22 个公开成员是封闭契约，字段级校验钩子属于宿主内部测试/扩展点，
    所以刻意不新增公开成员，只通过内部 `_host` 安全获取；缺失时降级为不登记，
    不让插件因为宿主版本差异而激活失败。
    """
    host = getattr(ctx, "_host", None)
    return getattr(host, "settings_hub", None)


def register(ctx):
    hub = _settings_hub(ctx)
    if hub is not None and hasattr(hub, "register_validator"):
        # 同一 plugin+field 重复登记覆盖；此处按字段逐个登记，SettingsHub 在 schema 校验后调用。
        for field, validator in FIELD_VALIDATORS.items():
            hub.register_validator(PLUGIN_ID, field, validator)

    def clear() -> None:
        if hub is not None and hasattr(hub, "clear_validators"):
            hub.clear_validators(PLUGIN_ID)

    # 宿主 dispose 顺序是「先调 register 返回的 dispose，再执行 on_dispose 回调」；
    # 两处都清一遍，clear_validators 幂等，保证任意一条路径走完都不会留下悬空校验器。
    ctx.on_dispose(clear)
    ctx.log("info", "皮肤样式插件已激活")

    disposed = False

    def dispose() -> None:
        nonlocal disposed
        if disposed:
            return
        disposed = True
        clear()

    return dispose


__all__ = [
    "PLUGIN_ID",
    "FIELD_VALIDATORS",
    "register",
    "validate_app_subtitle",
    "validate_app_title",
    "validate_custom_tokens",
    "validate_logo",
    "validate_theme_settings",
]
