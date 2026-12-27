"""钉盘空间与知识库空间的类型归一化。

``dws wiki space list --type`` 同时覆盖两类空间：

- 钉盘空间：``mySpace``（我的文件）、``orgSpace``（企业空间）；
- 知识库空间：``myWikiSpace``（我的文档）、``orgWikiSpace``（组织知识库）。

历史数据可能没有 ``space_type``（空串）。空串一律按钉盘 ``drive`` 处理，
保证旧仓库源继续可用；其余位置只认这四个枚举，避免把请求类型误当服务端类型。
"""

from __future__ import annotations

from typing import Any

DRIVE_SPACE_TYPES = ("mySpace", "orgSpace")
WIKI_SPACE_TYPES = ("myWikiSpace", "orgWikiSpace")
ALL_SPACE_TYPES = (*DRIVE_SPACE_TYPES, *WIKI_SPACE_TYPES)

_SPACE_TYPE_BY_LOWER = {item.lower(): item for item in ALL_SPACE_TYPES}


def normalize_space_type(value: Any) -> str:
    """把空间类型归一成 dws 标准写法；空值保持空串（旧数据=钉盘）。"""

    text = str(value or "").strip()
    if not text:
        return ""
    return _SPACE_TYPE_BY_LOWER.get(text.lower(), text)


def is_wiki_space_type(value: Any) -> bool:
    """是否为知识库空间；空串/drive 类型返回 False。"""

    return normalize_space_type(value) in WIKI_SPACE_TYPES


def is_known_space_type(value: Any) -> bool:
    """是否属于已知空间类型；空串合法（旧数据按钉盘处理）。"""

    text = str(value or "").strip()
    return not text or text.lower() in _SPACE_TYPE_BY_LOWER


__all__ = [
    "ALL_SPACE_TYPES",
    "DRIVE_SPACE_TYPES",
    "WIKI_SPACE_TYPES",
    "is_known_space_type",
    "is_wiki_space_type",
    "normalize_space_type",
]
