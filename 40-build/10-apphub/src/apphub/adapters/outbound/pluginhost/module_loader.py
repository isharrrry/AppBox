"""隔离模块加载器：按 pluginId 记账 `sys.modules`，支持 reload / 切版本清缓存。

要点（§4.9）：
- 包名强制以「规范化插件 id（去横线）」开头，防不同插件都叫 `py` 串包；
- 加载期临时把 `<pkg>/py` 插入 `sys.path` 后立即撤回；
- 加载期禁写 `__pycache__`；
- 按 pluginId 记账本次加载产生的全部模块名；`unload(pluginId)` 精确清理；
- 同名顶层包已被其他 active/loading 插件占用报 `6030`（同一插件 reload 不算冲突）。
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import logging
import sys
import threading
from pathlib import Path
from types import ModuleType

from apphub.application.shared.errors import CODE_PLUGIN_ACTIVATE, CODE_PLUGIN_CONFLICT, AppError

logger = logging.getLogger("apphub.pluginhost.loader")


class _NoPycacheLoader(importlib.abc.SourceLoader):
    """源码加载器：不写 `.pyc`（`data/plugins` 运行期只读）。"""

    def __init__(self, fullname: str, path: str) -> None:
        self._fullname = fullname
        self._path = path

    def get_filename(self, fullname: str) -> str:
        return self._path

    def get_data(self, path: str) -> bytes:
        with open(path, "rb") as handle:
            return handle.read()

    def set_data(self, path, data, *, _mode=0o666) -> None:  # 忽略 .pyc 写入
        return None


class _NoPycacheFinder(importlib.abc.MetaPathFinder):
    """只在指定顶层包下接管查找，用不写 `.pyc` 的加载器。"""

    def __init__(self, prefix: str, search_paths: list[str]) -> None:
        self.prefix = prefix
        self.search_paths = search_paths

    def find_spec(self, fullname, path=None, target=None):
        if fullname != self.prefix and not fullname.startswith(self.prefix + "."):
            return None
        search = list(path) if path else list(self.search_paths)
        last = fullname.split(".")[-1]
        for base in search:
            base_path = Path(base)
            candidate_dir = base_path / last
            init_file = candidate_dir / "__init__.py"
            if init_file.is_file():
                loader = _NoPycacheLoader(fullname, str(init_file))
                return importlib.util.spec_from_file_location(
                    fullname,
                    str(init_file),
                    loader=loader,
                    submodule_search_locations=[str(candidate_dir)],
                )
            module_file = base_path / f"{last}.py"
            if module_file.is_file():
                loader = _NoPycacheLoader(fullname, str(module_file))
                return importlib.util.spec_from_file_location(fullname, str(module_file), loader=loader)
        return None


def normalized_top_package(plugin_id: str) -> str:
    cleaned = str(plugin_id).replace("-", "_")
    # 官方插件 id 自带 `apphub-` 前缀（如 apphub-events），其顶层包按契约 §7 叫
    # apphub_events_lib；若再拼一次 apphub_ 会得到 apphub_apphub_events 导致校验必失败。
    if cleaned.startswith("apphub_"):
        cleaned = cleaned[len("apphub_") :]
    return "apphub_" + cleaned


class ModuleLoader:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._loaded: dict[str, set[str]] = {}
        self._top_packages: dict[str, str] = {}  # plugin_id -> top_package
        self._top_owners: dict[str, str] = {}  # top_package -> plugin_id

    @property
    def loaded_module_names(self) -> dict[str, set[str]]:
        with self._lock:
            return {key: set(value) for key, value in self._loaded.items()}

    def top_package_of(self, plugin_id: str) -> str:
        with self._lock:
            return self._top_packages.get(plugin_id, "")

    def owner_of_top_package(self, top_package: str) -> str:
        with self._lock:
            return self._top_owners.get(top_package, "")

    def is_loaded(self, plugin_id: str) -> bool:
        with self._lock:
            return bool(self._loaded.get(plugin_id))

    def _entry_parts(self, package_dir: Path, python_entry: str) -> tuple[str, Path, str]:
        rel = python_entry.replace("\\", "/")
        if not rel.startswith("py/") or not rel.endswith(".py"):
            raise AppError(CODE_PLUGIN_ACTIVATE, f"插件 Python 入口必须在 py/ 下：{python_entry}")
        parts = rel.split("/")
        if len(parts) < 3:
            raise AppError(CODE_PLUGIN_ACTIVATE, f"插件 Python 入口层级不足（需 py/<pkg>/plugin.py）：{python_entry}")
        top_package = parts[1]
        entry_path = (Path(package_dir) / rel).resolve()
        py_root = (Path(package_dir) / "py").resolve()
        try:
            entry_path.relative_to(py_root)
        except ValueError as exc:
            raise AppError(CODE_PLUGIN_ACTIVATE, f"插件 Python 入口越界：{python_entry}") from exc
        if not entry_path.is_file():
            raise AppError(CODE_PLUGIN_ACTIVATE, f"插件 Python 入口文件不存在：{python_entry}")
        return top_package, py_root, rel

    def load(self, plugin_id: str, package_dir: Path, python_entry: str) -> ModuleType:
        """加载并返回 `plugin.py` 模块；失败抛 `AppError(6032)`。"""
        package_dir = Path(package_dir)
        top_package, py_root, rel = self._entry_parts(package_dir, python_entry)
        expected_prefix = normalized_top_package(plugin_id)
        if not top_package.startswith(expected_prefix):
            raise AppError(
                CODE_PLUGIN_CONFLICT,
                f"插件 Python 顶层包名 {top_package} 必须以 {expected_prefix} 开头（防跨插件串包）",
                field="entries.python",
            )
        module_name = ".".join(rel[len("py/") : -len(".py")].split("/"))
        with self._lock:
            owner = self._top_owners.get(top_package)
            if owner is not None and owner != plugin_id:
                raise AppError(
                    CODE_PLUGIN_CONFLICT,
                    f"Python 顶层包 {top_package} 已被插件 {owner} 占用",
                    field="entries.python",
                )
            self._unload_locked(plugin_id)
            self._top_packages[plugin_id] = top_package
            self._top_owners[top_package] = plugin_id
            before = set(sys.modules)

        finder = _NoPycacheFinder(top_package, [str(py_root)])
        previous_dont_write = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        sys.meta_path.insert(0, finder)
        sys.path.insert(0, str(py_root))
        try:
            importlib.invalidate_caches()
            module = importlib.import_module(module_name)
        except AppError:
            # 插件在 import 阶段主动抛业务 AppError 时同样要清掉半加载的模块与包名占用，
            # 否则同名顶层包会一直挂在 _top_owners 上导致后续合法插件/重试报 6030。
            self._cleanup_failed(plugin_id, top_package)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("加载插件 %s 的 Python 入口失败", plugin_id, exc_info=True)
            self._cleanup_failed(plugin_id, top_package)
            raise AppError(CODE_PLUGIN_ACTIVATE, f"插件入口 import 失败：{exc}", field="entries.python") from exc
        finally:
            sys.dont_write_bytecode = previous_dont_write
            try:
                sys.meta_path.remove(finder)
            except ValueError:
                pass
            try:
                if str(py_root) in sys.path:
                    sys.path.remove(str(py_root))
            except ValueError:
                pass
            importlib.invalidate_caches()

        after = set(sys.modules)
        tracked = {
            name for name in after if name == top_package or name.startswith(top_package + ".")
        }
        tracked.update(
            name for name in (after - before) if name == top_package or name.startswith(top_package + ".")
        )
        with self._lock:
            self._loaded[plugin_id] = tracked
        return module

    def _cleanup_failed(self, plugin_id: str, top_package: str) -> None:
        with self._lock:
            for name in list(sys.modules):
                if name == top_package or name.startswith(top_package + "."):
                    sys.modules.pop(name, None)
            self._loaded.pop(plugin_id, None)
            if self._top_packages.get(plugin_id) == top_package:
                self._top_packages.pop(plugin_id, None)
            if self._top_owners.get(top_package) == plugin_id:
                self._top_owners.pop(top_package, None)

    def _unload_locked(self, plugin_id: str) -> None:
        names = self._loaded.pop(plugin_id, set())
        top = self._top_packages.pop(plugin_id, "")
        if top:
            if self._top_owners.get(top) == plugin_id:
                self._top_owners.pop(top, None)
            for name in list(sys.modules):
                if name == top or name.startswith(top + "."):
                    names.add(name)
        for name in names:
            sys.modules.pop(name, None)

    def unload(self, plugin_id: str) -> None:
        with self._lock:
            self._unload_locked(plugin_id)
            importlib.invalidate_caches()

    def unload_all(self) -> None:
        with self._lock:
            for plugin_id in list(self._loaded) + list(self._top_packages):
                self._unload_locked(plugin_id)


__all__ = ["ModuleLoader", "normalized_top_package"]
