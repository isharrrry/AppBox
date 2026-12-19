"""依赖方向门禁（计划 §4.1 四条 AST 检查）。

1. application 不依赖技术/入站（adapters / host / fastapi / sqlite3 / starlette）；
2. inbound 不直接依赖 outbound 实现；
3. 插件源码只允许 import `apphub.plugin_sdk` / `apphub.application.shared`（及自身包），
   禁止跨插件 import 与 import 任何壳/业务域实现；
4. 壳文件禁止 import 六个业务域、业务适配器与插件实现包，且禁止跨域 SQL 表字面量。
"""

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]  # src/apphub
APP_ROOT = SRC.parents[1]  # 40-build/10-apphub（src 的上一级，不是 src 本身）
PLUGINS_DIR = APP_ROOT / "plugins"

# 插件源码唯一允许 import 的宿主前缀
PLUGIN_ALLOWED_IMPORT_PREFIXES = ("apphub.plugin_sdk", "apphub.application.shared")
PLUGIN_FORBIDDEN_BUSINESS = (
    "apphub.adapters",
    "apphub.host",
    "apphub.application.pluginhost",
)
_PLUGIN_IMPL_TOP_RE = re.compile(r"^apphub_[a-z0-9_]+_lib($|\.)")

SHELL_PROTECTED_DIRS = (
    SRC / "application" / "pluginhost",
    SRC / "application" / "shared",
    SRC / "plugin_sdk",
    SRC / "adapters" / "inbound" / "shell_http",
    SRC / "adapters" / "inbound" / "pluginhost",
    SRC / "adapters" / "inbound" / "mcp",
    SRC / "adapters" / "outbound" / "pluginhost",
    SRC.parent / "deployhub",  # 旧入口兼容 shim：同样不得反向依赖业务域
)
SHELL_PROTECTED_FILES = (
    SRC / "__init__.py",
    SRC / "__main__.py",
    SRC / "cli.py",
    SRC / "adapters" / "__init__.py",
    SRC / "adapters" / "inbound" / "__init__.py",
    SRC / "adapters" / "outbound" / "__init__.py",
    SRC / "application" / "__init__.py",
    SRC / "host" / "__init__.py",
    SRC / "host" / "app_factory.py",
    SRC / "host" / "plugin_runtime.py",
    SRC / "host" / "plugin_seed.py",
    SRC / "host" / "plugin_recovery.py",
    SRC / "host" / "shell_app.py",
    SRC / "host" / "plugin_packages.py",
    SRC / "host" / "console_facade.py",
    SRC / "host" / "platform_facade.py",
    SRC / "host" / "settings.py",
    SRC / "host" / "main.py",
    SRC / "host" / "desktop.py",
    SRC / "host" / "migrate.py",
    SRC / "env_compat.py",
    SRC / "yaml_compat.py",
    SRC / "adapters" / "outbound" / "console_settings.py",
    SRC / "adapters" / "outbound" / "credentials.py",
    SRC / "adapters" / "outbound" / "exe_icon.py",
    SRC / "adapters" / "outbound" / "file_picker.py",
)
SHELL_FORBIDDEN_PREFIXES = (
    "apphub.application.services",
    "apphub.application.supervisor",
    "apphub.application.notes",
    "apphub.application.telemetry",
    "apphub.application.apps",
    "apphub.application.repositories",
    "apphub.application.transfers",
    "apphub.application.publishing",
    "apphub.application.deployments",
    "apphub.adapters.outbound.process",
    "apphub.adapters.outbound.platform",
    "apphub.adapters.outbound.port_labels",
    "apphub.adapters.outbound.process_labels",
    "apphub.adapters.outbound.memory_store",
    "apphub.adapters.outbound.telemetry",
    "apphub.adapters.outbound.sqlite_catalog",
    "apphub.adapters.outbound.app_paths",
    "apphub.adapters.outbound.bundle_io",
    "apphub.adapters.outbound.package_io",
    "apphub.adapters.outbound.repository_client",
    "apphub.adapters.inbound.console_http",
    "apphub.adapters.inbound.repository_http",
    "apphub.adapters.inbound.scheduler",
)
_BUSINESS_TABLES = (
    "apps",
    "installs",
    "active_installs",
    "sources",
    "source_catalog",
    "source_meta",
    "transfers",
    "published",
    "shares",
    "resource_server_settings",
    "bindings",
    "operations",
)
_SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+(?:" + "|".join(_BUSINESS_TABLES) + r")\b",
    re.IGNORECASE,
)


def _imports(path: Path) -> list[str]:
    """提取非 TYPE_CHECKING 分支的绝对 import 模块名。"""
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    found: list[str] = []

    def visit(node, *, in_type_checking: bool) -> None:
        if isinstance(node, ast.If):
            test = node.test
            is_tc = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
                isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            )
            for child in node.body:
                visit(child, in_type_checking=in_type_checking or is_tc)
            for child in node.orelse:
                visit(child, in_type_checking=in_type_checking)
            return
        if isinstance(node, ast.Import):
            if not in_type_checking:
                found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # level>0 是包内相对导入，天然属于本插件/本包
            if not in_type_checking and node.level == 0 and node.module:
                found.append(node.module)
        for child in ast.iter_child_nodes(node):
            visit(child, in_type_checking=in_type_checking)

    visit(tree, in_type_checking=False)
    return found


def _python_files(base: Path):
    for path in base.rglob("*.py"):
        if "tests" in path.parts or path.name.startswith("test_") or path.name == "conftest.py":
            continue
        if "__pycache__" in path.parts:
            continue
        yield path


def _matches(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


def test_application_does_not_import_adapters_host_or_fastapi():
    forbidden = ("apphub.adapters", "apphub.host", "fastapi", "sqlite3", "starlette")
    bad = []
    for path in _python_files(SRC / "application"):
        for name in _imports(path):
            if any(name == f or name.startswith(f + ".") for f in forbidden):
                bad.append(f"{path.relative_to(SRC)} -> {name}")
    assert bad == [], "application 层出现了越界依赖：\n" + "\n".join(bad)


def test_inbound_does_not_import_outbound():
    bad = []
    for path in _python_files(SRC / "adapters" / "inbound"):
        for name in _imports(path):
            if name == "apphub.adapters.outbound" or name.startswith("apphub.adapters.outbound."):
                bad.append(f"{path.relative_to(SRC)} -> {name}")
    assert bad == [], "入站适配器直接依赖了出站实现：\n" + "\n".join(bad)


def _plugin_violations(plugins_dir: Path) -> list[str]:
    """扫描插件源码的越界 import；独立成函数便于用假插件目录验证门禁本身有效。"""
    bad: list[str] = []
    for plugin_dir in sorted(p for p in plugins_dir.iterdir() if p.is_dir()):
        py_root = plugin_dir / "py"
        if not py_root.is_dir():
            continue
        # 插件包命名：apphub-apps → apphub_apps_lib；fixture-demo 等非 apphub- 前缀按其自身名字。
        short = plugin_dir.name.removeprefix("apphub-")
        own_prefix = "apphub_" + short.replace("-", "_")
        for path in _python_files(py_root):
            rel = path.relative_to(plugins_dir)
            for name in _imports(path):
                if name.startswith("apphub."):
                    if _matches(name, PLUGIN_FORBIDDEN_BUSINESS) or not _matches(
                        name, PLUGIN_ALLOWED_IMPORT_PREFIXES
                    ):
                        bad.append(f"{rel} -> {name}（不在插件白名单）")
                elif _PLUGIN_IMPL_TOP_RE.match(name):
                    top = name.split(".")[0]
                    if not top.startswith(own_prefix):
                        bad.append(f"{rel} -> {name}（禁止跨插件 import）")
    return bad


def test_plugins_only_import_whitelisted_host_modules_and_no_cross_plugin_imports():
    assert PLUGINS_DIR.is_dir(), f"插件目录不存在，架构门禁不能静默跳过：{PLUGINS_DIR}"
    bad = _plugin_violations(PLUGINS_DIR)
    assert bad == [], "插件源码出现越界依赖：\n" + "\n".join(bad)


def test_plugin_architecture_gate_detects_cross_plugin_and_host_imports(tmp_path: Path):
    """反向自检：故意写一个越界插件，门禁必须能报出来（防止路径写错再次静默失效）。"""
    demo = tmp_path / "apphub-demo" / "py" / "apphub_demo_lib"
    other = tmp_path / "apphub-other" / "py" / "apphub_other_lib"
    demo.mkdir(parents=True)
    other.mkdir(parents=True)
    (other / "__init__.py").write_text("", encoding="utf-8")
    (demo / "__init__.py").write_text(
        "import apphub_other_lib\nimport apphub.host.settings\nfrom apphub_demo_lib import helper\n",
        encoding="utf-8",
    )
    bad = _plugin_violations(tmp_path)
    assert any("禁止跨插件 import" in item for item in bad), bad
    assert any("不在插件白名单" in item for item in bad), bad
    assert not any("-> apphub_demo_lib" in item for item in bad), bad


def test_shell_has_no_business_domain_imports_or_cross_domain_sql():
    bad: list[str] = []
    files: list[Path] = []
    for directory in SHELL_PROTECTED_DIRS:
        if directory.is_dir():
            files.extend(_python_files(directory))
    for file_path in SHELL_PROTECTED_FILES:
        if file_path.is_file():
            files.append(file_path)
    for path in files:
        rel = path.relative_to(SRC) if SRC in path.parents else path.relative_to(SRC.parent)
        for name in _imports(path):
            if _matches(name, SHELL_FORBIDDEN_PREFIXES) or _PLUGIN_IMPL_TOP_RE.match(name):
                bad.append(f"{rel} -> {name}")
        text = path.read_text(encoding="utf-8-sig")
        for match in _SQL_TABLE_RE.finditer(text):
            bad.append(f"{rel} 含跨域 SQL 字面量：{match.group(0)}")
    assert bad == [], "壳出现业务域依赖或跨域 SQL：\n" + "\n".join(bad)


def test_legacy_business_directories_are_gone():
    """终态：旧单体业务域目录已全部迁入 plugins/，壳里不应残留。"""
    legacy = [
        SRC / "application" / name
        for name in (
            "apps",
            "deployments",
            "notes",
            "publishing",
            "repositories",
            "services",
            "supervisor",
            "telemetry",
            "transfers",
        )
    ] + [
        SRC / "adapters" / "inbound" / "console_http",
        SRC / "adapters" / "outbound" / "sqlite_catalog",
    ]
    remaining = [str(path.relative_to(SRC)) for path in legacy if path.exists()]
    assert remaining == [], f"壳内仍残留旧业务目录：{remaining}"


def test_shell_protected_manifest_covers_every_non_test_source_file():
    """防止未来新增壳文件忘了登记到门禁清单（未列入即失败）。"""
    src_root = SRC.parent  # src/
    protected_files = {path.resolve() for path in SHELL_PROTECTED_FILES if path.is_file()}
    protected_dirs = [path.resolve() for path in SHELL_PROTECTED_DIRS if path.is_dir()]
    uncovered: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        if "tests" in path.parts or "testing" in path.parts:
            continue
        resolved = path.resolve()
        if resolved in protected_files:
            continue
        if any(resolved == base or base in resolved.parents for base in protected_dirs):
            continue
        uncovered.append(str(path.relative_to(src_root)))
    assert uncovered == [], "以下壳源文件未纳入架构门禁清单（请加入 SHELL_PROTECTED_*）：\n" + "\n".join(uncovered)
