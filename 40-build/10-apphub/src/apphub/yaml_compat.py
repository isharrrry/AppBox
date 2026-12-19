"""YAML 安全读写：优先走 libyaml 的 C 加速器，缺扩展时回退纯 Python。

两套实现只保证「安全加载（不构造任意对象）+ 保序导出」这一共同子集；
输出是否带中文、键序是否保留由参数固定，避免不同机器写出不同形状。
"""

from __future__ import annotations

import yaml

try:  # libyaml 扩展：本机 1,000 条约快一个数量级；没有也能跑
    from yaml import CSafeDumper as _SafeDumper
    from yaml import CSafeLoader as _SafeLoader
except ImportError:  # pragma: no cover - 取决于解释器是否带 libyaml
    from yaml import SafeDumper as _SafeDumper
    from yaml import SafeLoader as _SafeLoader


def load_yaml(text: str):
    """安全解析一份 YAML 文本（不执行 `!!python/...` 之类标签）。"""
    return yaml.load(text, Loader=_SafeLoader)


def dump_yaml(data, *, indent: int = 2) -> str:
    """保序导出 UTF-8 文本。"""
    return yaml.dump(
        data,
        Dumper=_SafeDumper,
        allow_unicode=True,
        sort_keys=False,
        indent=indent,
    )
