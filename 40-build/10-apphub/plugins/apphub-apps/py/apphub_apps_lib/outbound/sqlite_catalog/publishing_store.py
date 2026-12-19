"""发布模块存储适配器入口（实现位于 `application/publishing/storage.py`）。

保留该模块路径与类名，供组合根/测试按出站适配器方式引用；实现只调用
`SqliteStore` 的查询/事务接口，不直接依赖 sqlite3，因此也满足依赖方向门禁。
"""

from __future__ import annotations

from apphub_apps_lib.publishing.storage import PublishingStore

__all__ = ["PublishingStore"]
