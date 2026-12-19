"""统一响应信封：唯一构造函数。

壳普通路由、槽位分发器与插件 HTTP 适配器都从这里取 `envelope()`，
避免出现「半截 dict」（缺 trace_id / data 字段）的响应。
"""

import uuid

CODE_OK = 0


def envelope(code: int = CODE_OK, message: str = "ok", data=None, trace_id: str = "") -> dict:
    return {
        "code": code,
        "message": message,
        "data": data,
        "trace_id": trace_id or uuid.uuid4().hex[:12],
    }


__all__ = ["CODE_OK", "envelope"]
