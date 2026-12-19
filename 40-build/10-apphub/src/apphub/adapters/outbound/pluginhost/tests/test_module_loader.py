"""ModuleLoader：包隔离、同名顶层包冲突 6030、包名前缀约束、不写 __pycache__、
同插件 reload 清缓存与失败清理（计划 §4.9 / Task 1.3）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from apphub.adapters.outbound.pluginhost.module_loader import (
    ModuleLoader,
    normalized_top_package,
)
from apphub.application.shared.errors import (
    CODE_PLUGIN_ACTIVATE,
    CODE_PLUGIN_CONFLICT,
    AppError,
)


def make_package(
    base: Path,
    dir_name: str,
    pkg: str,
    plugin_py: str,
    *,
    helper_py: str | None = None,
    init_py: str = "",
) -> Path:
    root = base / dir_name
    pkg_dir = root / "py" / pkg
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(init_py, encoding="utf-8")
    (pkg_dir / "plugin.py").write_text(plugin_py, encoding="utf-8")
    if helper_py is not None:
        (pkg_dir / "helper.py").write_text(helper_py, encoding="utf-8")
    return root


def entry_for(pkg: str) -> str:
    return f"py/{pkg}/plugin.py"


@pytest.fixture()
def loader():
    instance = ModuleLoader()
    yield instance
    instance.unload_all()


def test_normalized_top_package():
    assert normalized_top_package("demo-app") == "apphub_demo_app"
    assert normalized_top_package("a-b-c") == "apphub_a_b_c"
    assert normalized_top_package("demo") == "apphub_demo"
    # 官方 id 自带 apphub- 前缀，规范化为 apphub_<name>，与 §7 的 apphub_events_lib 等一致
    assert normalized_top_package("apphub-events") == "apphub_events"
    assert normalized_top_package("apphub-services") == "apphub_services"


def test_official_plugin_id_loads_contract_top_package(tmp_path, loader):
    pkg = "apphub_events_lib"
    root = make_package(tmp_path, "apphub-events@1.0.0", pkg, "VERSION = 'official'\n")
    module = loader.load("apphub-events", root, entry_for(pkg))
    assert module.VERSION == "official"
    assert loader.top_package_of("apphub-events") == pkg
    assert loader.owner_of_top_package(pkg) == "apphub-events"


def test_two_plugins_do_not_cross_contaminate_packages(tmp_path, loader):
    pkg_a, pkg_b = "apphub_demo_a_lib", "apphub_demo_b_lib"
    root_a = make_package(
        tmp_path / "a",
        "demo-a@1.0.0",
        pkg_a,
        "from .helper import VALUE\nVERSION = 'A'\nTAG = VALUE\n",
        helper_py="VALUE = 'from-a'\n",
    )
    root_b = make_package(
        tmp_path / "b",
        "demo-b@1.0.0",
        pkg_b,
        "from .helper import VALUE\nVERSION = 'B'\nTAG = VALUE\n",
        helper_py="VALUE = 'from-b'\n",
    )

    module_a = loader.load("demo-a", root_a, entry_for(pkg_a))
    module_b = loader.load("demo-b", root_b, entry_for(pkg_b))

    assert module_a is not module_b
    assert (module_a.VERSION, module_a.TAG) == ("A", "from-a")
    assert (module_b.VERSION, module_b.TAG) == ("B", "from-b")
    assert loader.top_package_of("demo-a") == pkg_a
    assert loader.top_package_of("demo-b") == pkg_b
    assert loader.owner_of_top_package(pkg_a) == "demo-a"
    assert loader.owner_of_top_package(pkg_b) == "demo-b"
    assert loader.is_loaded("demo-a") and loader.is_loaded("demo-b")

    loaded_a = loader.loaded_module_names["demo-a"]
    loaded_b = loader.loaded_module_names["demo-b"]
    assert f"{pkg_a}.plugin" in loaded_a and f"{pkg_a}.helper" in loaded_a
    assert f"{pkg_b}.plugin" in loaded_b and f"{pkg_b}.helper" in loaded_b
    assert not (loaded_a & loaded_b)
    assert sys.modules[pkg_a].__name__ == pkg_a
    assert sys.modules[pkg_b].__name__ == pkg_b

    # 卸载其中一个不影响另一个
    loader.unload("demo-a")
    assert loader.is_loaded("demo-a") is False
    assert loader.is_loaded("demo-b") is True
    assert pkg_a not in sys.modules
    assert pkg_b in sys.modules


def test_same_top_package_conflict_with_6030(tmp_path, loader):
    # 顶层包 apphub_demo_x_lib 同时满足 "demo"→apphub_demo 与 "demo-x"→apphub_demo_x 的前缀约束，
    # 用来专门验证「他插件已占用同名顶层包」分支。
    shared_pkg = "apphub_demo_x_lib"
    root_first = make_package(
        tmp_path / "first",
        "demo@1.0.0",
        shared_pkg,
        "VERSION = 'first'\n",
    )
    root_second = make_package(
        tmp_path / "second",
        "demo-x@1.0.0",
        shared_pkg,
        "VERSION = 'second'\n",
    )

    first = loader.load("demo", root_first, entry_for(shared_pkg))
    assert first.VERSION == "first"

    with pytest.raises(AppError) as excinfo:
        loader.load("demo-x", root_second, entry_for(shared_pkg))
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT
    assert "已被插件 demo 占用" in excinfo.value.message

    # 冲突失败不能破坏原插件的登记与已加载模块
    assert loader.top_package_of("demo") == shared_pkg
    assert loader.owner_of_top_package(shared_pkg) == "demo"
    assert loader.top_package_of("demo-x") == ""
    assert sys.modules[f"{shared_pkg}.plugin"].VERSION == "first"


def test_top_package_must_start_with_normalized_plugin_id(tmp_path, loader):
    root = make_package(
        tmp_path,
        "alpha@1.0.0",
        "rogue_lib",
        "VERSION = 'rogue'\n",
    )
    with pytest.raises(AppError) as excinfo:
        loader.load("alpha", root, entry_for("rogue_lib"))
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT
    assert "apphub_alpha" in excinfo.value.message
    assert "rogue_lib" not in sys.modules
    assert loader.top_package_of("alpha") == ""
    assert loader.owner_of_top_package("rogue_lib") == ""


def test_loading_does_not_create_pycache_and_restores_bytecode_flag(tmp_path, loader):
    pkg = "apphub_nocache_lib"
    root = make_package(
        tmp_path,
        "nocache@1.0.0",
        pkg,
        "from .helper import VALUE\nVALUE_AT_IMPORT = VALUE\n",
        helper_py="VALUE = 42\n",
    )
    before_flag = sys.dont_write_bytecode
    try:
        module = loader.load("nocache", root, entry_for(pkg))
    finally:
        after_flag = sys.dont_write_bytecode

    assert module.VALUE_AT_IMPORT == 42
    assert after_flag == before_flag
    assert list(root.rglob("__pycache__")) == []
    assert list(root.rglob("*.pyc")) == []
    assert list(root.rglob("*.pyo")) == []


def test_same_plugin_reload_clears_cache_and_returns_new_version(tmp_path, loader):
    pkg = "apphub_reload_lib"
    v1 = make_package(
        tmp_path / "v1",
        "reload@1.0.0",
        pkg,
        "from .helper import VALUE\nVERSION = '1.0.0'\ndef marker():\n    return VALUE\n",
        helper_py="VALUE = 'v1'\n",
    )
    v2 = make_package(
        tmp_path / "v2",
        "reload@1.1.0",
        pkg,
        "from .helper import VALUE\nVERSION = '1.1.0'\ndef marker():\n    return VALUE\n",
        helper_py="VALUE = 'v2'\n",
    )

    module_v1 = loader.load("reload", v1, entry_for(pkg))
    assert module_v1.VERSION == "1.0.0"
    assert module_v1.marker() == "v1"
    assert Path(module_v1.__file__).as_posix().endswith("reload@1.0.0/py/apphub_reload_lib/plugin.py")

    module_v2 = loader.load("reload", v2, entry_for(pkg))
    assert module_v2 is not module_v1
    assert module_v2.VERSION == "1.1.0"
    assert module_v2.marker() == "v2"
    assert Path(module_v2.__file__).as_posix().endswith("reload@1.1.0/py/apphub_reload_lib/plugin.py")
    assert sys.modules[f"{pkg}.helper"].VALUE == "v2"
    assert sys.modules[f"{pkg}.helper"].__file__.replace("\\", "/").endswith(
        "reload@1.1.0/py/apphub_reload_lib/helper.py"
    )
    assert f"{pkg}.plugin" in loader.loaded_module_names["reload"]
    assert loader.top_package_of("reload") == pkg
    assert list(v2.rglob("__pycache__")) == []

    # 再切回旧版本也不应命中旧缓存
    module_back = loader.load("reload", v1, entry_for(pkg))
    assert module_back.VERSION == "1.0.0"
    assert module_back.marker() == "v1"


def test_failed_import_cleans_modules_and_mappings(tmp_path, loader):
    pkg = "apphub_fail_lib"
    bad_root = make_package(
        tmp_path / "bad",
        "fail@1.0.0",
        pkg,
        "raise RuntimeError('import 炸了')\n",
    )

    with pytest.raises(AppError) as excinfo:
        loader.load("fail", bad_root, entry_for(pkg))
    assert excinfo.value.code == CODE_PLUGIN_ACTIVATE
    assert "import 失败" in excinfo.value.message

    assert loader.top_package_of("fail") == ""
    assert loader.owner_of_top_package(pkg) == ""
    assert loader.is_loaded("fail") is False
    assert pkg not in sys.modules
    assert f"{pkg}.plugin" not in sys.modules
    assert loader.loaded_module_names.get("fail") is None
    assert not any(getattr(finder, "prefix", None) == pkg for finder in sys.meta_path)
    assert str((bad_root / "py").resolve()) not in sys.path

    # 失败后同名顶层包可被同插件重新加载（无残留占用）
    good_root = make_package(
        tmp_path / "good",
        "fail@1.0.1",
        pkg,
        "VERSION = 'recovered'\n",
    )
    module = loader.load("fail", good_root, entry_for(pkg))
    assert module.VERSION == "recovered"


def test_app_error_during_import_also_cleans_up(tmp_path, loader):
    pkg = "apphub_apperr_lib"
    bad_root = make_package(
        tmp_path / "bad",
        "apperr@1.0.0",
        pkg,
        "from apphub.application.shared.errors import AppError\n"
        "raise AppError(6030, '导入期冲突')\n",
    )

    with pytest.raises(AppError) as excinfo:
        loader.load("apperr", bad_root, entry_for(pkg))
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT
    assert excinfo.value.message == "导入期冲突"

    # 同样是失败路径，不能把半加载的顶层包留在 sys.modules / _top_owners
    assert loader.top_package_of("apperr") == ""
    assert loader.owner_of_top_package(pkg) == ""
    assert pkg not in sys.modules

    good_root = make_package(
        tmp_path / "good",
        "apperr@1.0.1",
        pkg,
        "VERSION = 'ok-after-app-error'\n",
    )
    assert loader.load("apperr", good_root, entry_for(pkg)).VERSION == "ok-after-app-error"


def test_entry_path_validation_errors(tmp_path, loader):
    pkg = "apphub_paths_lib"
    root = make_package(tmp_path, "paths@1.0.0", pkg, "VERSION = 'x'\n")
    # 同时在 py 外放一个真实文件，确认越界是路径校验拦截而不是「文件不存在」碰巧报错
    outside = root / "evil" / "plugin.py"
    outside.parent.mkdir(parents=True)
    outside.write_text("VERSION='evil'\n", encoding="utf-8")

    cases = [
        "plugin.py",  # 不在 py/ 下
        "py/plugin.py",  # 层级不足（需 py/<pkg>/plugin.py）
        f"py/{pkg}/missing.py",  # 文件不存在
        f"py/{pkg}/../../evil/plugin.py",  # 越出 py/ 根
    ]
    for entry in cases:
        with pytest.raises(AppError) as excinfo:
            loader.load("paths", root, entry)
        assert excinfo.value.code == CODE_PLUGIN_ACTIVATE, entry
        assert loader.top_package_of("paths") == ""
        assert pkg not in sys.modules


def test_unload_all_clears_all_plugins(tmp_path, loader):
    pkg_a, pkg_b = "apphub_multi_a_lib", "apphub_multi_b_lib"
    root_a = make_package(tmp_path / "a", "multi-a@1.0.0", pkg_a, "VALUE = 1\n")
    root_b = make_package(tmp_path / "b", "multi-b@1.0.0", pkg_b, "VALUE = 2\n")
    loader.load("multi-a", root_a, entry_for(pkg_a))
    loader.load("multi-b", root_b, entry_for(pkg_b))

    loader.unload_all()
    assert loader.loaded_module_names == {}
    assert loader.top_package_of("multi-a") == ""
    assert loader.top_package_of("multi-b") == ""
    assert pkg_a not in sys.modules and pkg_b not in sys.modules
    assert loader.is_loaded("multi-a") is False
