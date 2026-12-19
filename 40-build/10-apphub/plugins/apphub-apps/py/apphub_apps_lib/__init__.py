"""应用和仓库插件顶层包（`apphub-apps`）。

五个业务域（apps / repositories / transfers / publishing / deployments）与
SQLite 12 表适配器整体迁入本包；对外只暴露 `plugin.register(ctx)`。
"""

PLUGIN_ID = "apphub-apps"

__all__ = ["PLUGIN_ID"]
