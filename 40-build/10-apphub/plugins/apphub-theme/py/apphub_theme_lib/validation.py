"""皮肤样式设置校验：品牌字段与自定义 CSS 变量白名单（Task 5.1）。

为什么校验放后端：`settings.json` 里的自定义变量最终会被前端拼成 `<style>` 覆盖层作用到
每个访问者的页面，`logo` 会被写进 `<link rel="icon">`。前端拦截可被绕过，所以这里用
「白名单优先、黑名单兜底」：值必须命中颜色 / 长度数值 / 字体族三类模式之一，同时显式
拒绝 `url(`、`expression(`、`javascript:`、分号、花括号、尖括号、反斜杠与 `@import`，
避免任何 CSS 注入片段进入宿主页面。
"""

from __future__ import annotations

import re
from typing import Any

from apphub.plugin_sdk import CODE_BAD_REQUEST, AppError

# 变量名只允许 CSS 自定义属性常用的 `--foo-bar` 形态，屏蔽大小写与奇怪字符。
TOKEN_KEY_RE = re.compile(r"^--[a-z0-9-]+$")
# 颜色三选一：十六进制、rgb()/rgba()/hsl()/hsla() 函数。
HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
FUNC_COLOR_RE = re.compile(
    r"^(?:rgb|rgba|hsl|hsla)\(\s*[0-9][0-9\s.,%/+-]*[0-9%]\s*\)$", re.IGNORECASE
)
# 长度/数值：无符号数字，可带常用单位（计划 §Task 5.1 约定的完整集合）。
LENGTH_RE = re.compile(r"^\d+(?:\.\d+)?(?:px|rem|em|%|s|ms)?$")
# 字体族白名单：英文、数字、中文、空格与常见分隔/引号字符；留作自定义变量里的安全字面量。
FONT_FAMILY_RE = re.compile(r"^[A-Za-z0-9 ,_\"'\u4e00-\u9fa5-]+$")

# 显式黑名单片段：命中即拒绝，给出比「格式不匹配」更直白的报错。
FORBIDDEN_VALUE_FRAGMENTS = (
    "url(",
    "expression(",
    "javascript:",
    ";",
    "{",
    "}",
    "<",
    ">",
    "\\",
    "@import",
)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

LOGO_DATA_URI_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|svg\+xml|webp|gif|x-icon|vnd\.microsoft\.icon);base64,"
    r"(?P<payload>[A-Za-z0-9+/=]+)$"
)
LOGO_MAX_LENGTH = 400000
APP_TITLE_MAX_LENGTH = 60
APP_SUBTITLE_MAX_LENGTH = 80


def _has_forbidden_fragment(value: str) -> str:
    lowered = value.lower()
    for fragment in FORBIDDEN_VALUE_FRAGMENTS:
        if fragment in lowered:
            return fragment
    return ""


def _raise_custom_tokens(reason: str) -> None:
    raise AppError(CODE_BAD_REQUEST, f"外观自定义变量不合法：{reason}", field="custom_tokens")


def is_safe_css_value(value: str) -> bool:
    """单个 CSS 变量值是否落在白名单内且不含危险片段。"""
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or CONTROL_CHAR_RE.search(candidate):
        return False
    if _has_forbidden_fragment(candidate):
        return False
    return bool(
        HEX_COLOR_RE.fullmatch(candidate)
        or FUNC_COLOR_RE.fullmatch(candidate)
        or LENGTH_RE.fullmatch(candidate)
        or FONT_FAMILY_RE.fullmatch(candidate)
    )


def validate_custom_tokens(tokens: Any) -> None:
    """校验自定义 CSS 变量对象；不合法抛 6010（field=custom_tokens）。"""
    if not isinstance(tokens, dict):
        _raise_custom_tokens("必须是对象（键为 --xxx，值为安全 CSS 值）")
    for raw_key, raw_value in tokens.items():
        if not isinstance(raw_key, str) or not TOKEN_KEY_RE.fullmatch(raw_key):
            _raise_custom_tokens(
                f"变量名 {raw_key!r} 不合法，必须以 -- 开头且只含小写字母、数字与连字符"
            )
        if not isinstance(raw_value, str):
            _raise_custom_tokens(f"变量 {raw_key} 的值必须是字符串")
        forbidden = _has_forbidden_fragment(raw_value)
        if forbidden:
            _raise_custom_tokens(f"变量 {raw_key} 的值包含不允许的片段 {forbidden!r}")
        if not is_safe_css_value(raw_value):
            _raise_custom_tokens(
                f"变量 {raw_key} 的值只允许颜色、长度/数值或字体族"
            )


def _validate_brand_text(field: str, label: str, value: Any, max_length: int) -> None:
    if not isinstance(value, str):
        raise AppError(CODE_BAD_REQUEST, f"{label}不合法：必须是字符串", field=field)
    if CONTROL_CHAR_RE.search(value):
        raise AppError(CODE_BAD_REQUEST, f"{label}不合法：不能包含换行、制表符等控制字符", field=field)
    if len(value) > max_length:
        raise AppError(CODE_BAD_REQUEST, f"{label}不合法：不能超过 {max_length} 字", field=field)


def validate_app_title(value: Any) -> None:
    _validate_brand_text("app_title", "应用标题", value, APP_TITLE_MAX_LENGTH)


def validate_app_subtitle(value: Any) -> None:
    _validate_brand_text("app_subtitle", "应用副标题", value, APP_SUBTITLE_MAX_LENGTH)


def validate_logo(value: Any) -> None:
    """页签图标只接受空串或限定图片 MIME 的 base64 data URI，且长度不超过 400000。"""
    if not isinstance(value, str):
        raise AppError(CODE_BAD_REQUEST, "页签图标不合法：必须是字符串", field="logo")
    if value == "":
        return
    if len(value) > LOGO_MAX_LENGTH:
        raise AppError(
            CODE_BAD_REQUEST,
            f"页签图标不合法：长度不能超过 {LOGO_MAX_LENGTH} 字符",
            field="logo",
        )
    if CONTROL_CHAR_RE.search(value) or not LOGO_DATA_URI_RE.fullmatch(value):
        raise AppError(
            CODE_BAD_REQUEST,
            "页签图标不合法：只接受 png/jpeg/jpg/svg+xml/webp/gif/x-icon/vnd.microsoft.icon 的 base64 data URI 或空串",
            field="logo",
        )


FIELD_VALIDATORS = {
    "custom_tokens": validate_custom_tokens,
    "app_title": validate_app_title,
    "app_subtitle": validate_app_subtitle,
    "logo": validate_logo,
}


def validate_theme_settings(patch: dict) -> None:
    """对补丁里出现的已知品牌/变量字段逐一校验（None 表示回落默认值，与 SettingsHub 一致跳过）。"""
    if not isinstance(patch, dict):
        raise AppError(CODE_BAD_REQUEST, "外观设置补丁必须是对象", field="values")
    for field, validator in FIELD_VALIDATORS.items():
        if field in patch and patch[field] is not None:
            validator(patch[field])


__all__ = [
    "APP_TITLE_MAX_LENGTH",
    "APP_SUBTITLE_MAX_LENGTH",
    "LOGO_MAX_LENGTH",
    "FIELD_VALIDATORS",
    "is_safe_css_value",
    "validate_app_title",
    "validate_app_subtitle",
    "validate_custom_tokens",
    "validate_logo",
    "validate_theme_settings",
]
