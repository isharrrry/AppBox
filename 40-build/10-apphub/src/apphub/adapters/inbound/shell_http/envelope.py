"""统一响应信封的壳层再导出。

壳普通路由、槽位分发器与插件 HTTP 适配器共用 `application.shared.envelope`
这一唯一构造函数，确保响应永远是 `{code, message, data, trace_id}` 四字段，
不在各模块里手拼半截 dict。
"""

from apphub.application.shared.envelope import CODE_OK, envelope

__all__ = ["CODE_OK", "envelope"]
