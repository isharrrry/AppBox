"""钉钉（钉盘）仓库接入：dws CLI 封装、AppItem yml 解析与多账号授权管理。"""

from .appitem import (
    build_appitem_yaml,
    collect_drive_items,
    parse_appitem_text,
    parse_package_filename,
)
from .runner import DwsCommand, DwsRunner, resolve_dws_command
from .service import DingTalkService

__all__ = [
    "DwsCommand",
    "DwsRunner",
    "DingTalkService",
    "resolve_dws_command",
    "parse_package_filename",
    "parse_appitem_text",
    "build_appitem_yaml",
    "collect_drive_items",
]
