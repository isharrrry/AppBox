"""入站 HTTP 层：插件路由槽分发（计划 §4.6）。

这里只依赖插件宿主内核与共享 envelope，不 import 出站实现或组合根。
"""

from apphub.adapters.inbound.pluginhost.route_slots import (
    ALL_OFFICIAL_PREFIXES,
    OFFICIAL_SLOT_PREFIXES,
    RouteSlotRegistry,
    SlotPrefixRoute,
    mount_slot_routes,
)

__all__ = [
    "ALL_OFFICIAL_PREFIXES",
    "OFFICIAL_SLOT_PREFIXES",
    "RouteSlotRegistry",
    "SlotPrefixRoute",
    "mount_slot_routes",
]
