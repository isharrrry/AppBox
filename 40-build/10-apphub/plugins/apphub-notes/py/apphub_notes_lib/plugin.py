"""笔记插件入口：注册 `/api/notes` 路由，附件上限跟随插件设置。"""

from pathlib import Path

from .http import build_router
from .usecase import NotesStore

DEFAULT_MAX_FILE_MB = 20
MIN_MAX_FILE_MB = 1
MAX_MAX_FILE_MB = 50
MB = 1024 * 1024


def _max_file_mb(ctx) -> int:
    """读取并夹紧 `max_file_mb`（默认 20，范围 1..50）。"""
    settings = ctx.get_settings()
    raw = settings.get("max_file_mb", DEFAULT_MAX_FILE_MB) if isinstance(settings, dict) else DEFAULT_MAX_FILE_MB
    if isinstance(raw, bool):
        raw = DEFAULT_MAX_FILE_MB
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_MAX_FILE_MB
    return max(MIN_MAX_FILE_MB, min(MAX_MAX_FILE_MB, value))


def register(ctx):
    """插件激活入口：构造存储、绑定官方槽前缀 `/api/notes`。

    无后台线程/服务需要额外回收，`on_dispose` 不注册；宿主 `dispose_owner`
    会强制解绑路由。
    """
    root = Path(ctx.host_paths["config_dir"]) / "notes"

    def max_file_bytes_provider() -> int:
        return _max_file_mb(ctx) * MB

    notes = NotesStore(root, max_file_bytes_provider=max_file_bytes_provider)
    router = build_router(notes, max_file_bytes_getter=max_file_bytes_provider)
    ctx.register_router(router, prefix="/api/notes")
    ctx.log("info", f"笔记数据目录：{root}")
    return None


__all__ = ["register"]
