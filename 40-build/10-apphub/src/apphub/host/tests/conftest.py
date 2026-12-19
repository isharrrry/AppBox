"""宿主测试的进程级隔离：每个用例结束后恢复 `sys.modules` 快照。

宿主集成测试会通过 `ModuleLoader` 加载/卸载插件实现包（`apphub_*_lib`）。pytest 收集阶段
已经把各插件的测试模块与源码模块导入 `sys.modules`；若某个用例卸载了这些模块，后面用例
再导入会拿到“新模块对象”，而收集期用旧模块定义的类/夹具仍指向旧全局（monkeypatch 失效）。
这里在每条用例后还原快照，保证插件测试与宿主集成测试互不污染。
"""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _restore_sys_modules():
    before = dict(sys.modules)
    yield
    for name in list(sys.modules):
        if name not in before:
            sys.modules.pop(name, None)
    for name, module in before.items():
        if sys.modules.get(name) is not module:
            sys.modules[name] = module
