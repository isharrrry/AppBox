"""入站 HTTP 路由（APIRouter，相对路径）：4 个官方槽前缀共 40 条。"""

from .apps_routes import build_apps_router
from .publishing_routes import build_publishing_router
from .repositories_routes import build_repositories_router
from .transfers_routes import build_transfers_router

__all__ = [
    "build_apps_router",
    "build_repositories_router",
    "build_transfers_router",
    "build_publishing_router",
]
