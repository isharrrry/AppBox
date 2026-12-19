"""Task 7.4：替换能力实证——EventLogProvider 主用替换 + 路由 replaces/override + 卸载清理。

用临时第三方 fixture 插件证明宿主接缝成立，不污染生产默认包。
"""

from __future__ import annotations

import json
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

from apphub.adapters.outbound.pluginhost.module_loader import normalized_top_package
from apphub.adapters.outbound.pluginhost.package_installer import package_digest
from apphub.host.plugin_runtime import PluginRuntime

REPO_ROOT = Path(__file__).resolve().parents[4]
EVENTS_PLUGIN_SRC = REPO_ROOT / "plugins" / "apphub-events"


# ------------------------------------------------------------------ 构造器


_LIVE_RUNTIMES: list[PluginRuntime] = []


@pytest.fixture(autouse=True)
def _shutdown_runtimes():
    """每个用例结束后关闭 runtime，避免其它用例残留同名顶层包模块缓存。"""
    _LIVE_RUNTIMES.clear()
    yield
    while _LIVE_RUNTIMES:
        runtime = _LIVE_RUNTIMES.pop()
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            pass


def make_runtime(tmp_path: Path, *, state_plugins: dict | None = None, preferred: dict | None = None, overrides: dict | None = None):
    config_dir = tmp_path / "config"
    data_root = tmp_path / "data"
    plugins_dir = data_root / "plugins"
    packages_dir = tmp_path / "packages"
    for directory in (config_dir, data_root, plugins_dir, packages_dir):
        directory.mkdir(parents=True, exist_ok=True)
    if state_plugins is not None:
        payload = {
            "profile": "",
            "plugins": state_plugins,
            "preferred_providers": dict(preferred or {}),
            "route_overrides": dict(overrides or {}),
        }
        (data_root / "plugins-state.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    host_paths = {
        "config_dir": str(config_dir),
        "data_root": str(data_root),
        "repo_root": str(tmp_path),
        "plugins_dir": str(plugins_dir),
    }
    runtime = PluginRuntime(
        host_paths=host_paths,
        profile="bare",
        packages_dir=packages_dir,
        seed_packages=False,
    )
    _LIVE_RUNTIMES.append(runtime)
    return runtime, plugins_dir, data_root


def write_plugin_dir(
    plugins_dir: Path,
    plugin_id: str,
    *,
    version: str = "1.0.0",
    activation: str = "startup",
    contributes: dict | None = None,
    register_code: str | None = None,
    python: bool = True,
) -> Path:
    pkg = plugins_dir / f"{plugin_id}@{version}"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "web").mkdir(exist_ok=True)
    (pkg / "web" / "index.mjs").write_text("export default {}\n", encoding="utf-8")
    entries = {"web": "web/index.mjs"}
    if python:
        top = normalized_top_package(plugin_id)
        py_pkg = pkg / "py" / top
        py_pkg.mkdir(parents=True, exist_ok=True)
        (py_pkg / "__init__.py").write_text("", encoding="utf-8")
        (py_pkg / "plugin.py").write_text(
            register_code or "def register(ctx):\n    return None\n", encoding="utf-8"
        )
        entries["python"] = f"py/{top}/plugin.py"
    manifest = {
        "schema": 1,
        "id": plugin_id,
        "name": f"接缝测试 {plugin_id}",
        "version": version,
        "apiVersion": "1",
        "activation": activation,
        "entries": entries,
        "permissions": [],
        "contributes": dict(contributes or {}),
    }
    (pkg / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return pkg


def state_entry_for(pkg_dir: Path, *, enabled: bool = True, origin: str = "seed") -> dict:
    return {
        "enabled": bool(enabled),
        "consent_digest": package_digest(pkg_dir),
        "pinned": False,
        "origin": origin,
        "install_refs": [],
    }


def install_official_events(plugins_dir: Path) -> Path:
    dest = plugins_dir / "apphub-events@1.0.0"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        EVENTS_PLUGIN_SRC,
        dest,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "web-src", "web-tests"),
    )
    return dest


# ------------------------------------------------------------------ ① EventLogProvider 替换

EVENT_BACKEND_CODE = textwrap.dedent(
    """
    class _MemoryProvider:
        def __init__(self):
            self.events = []

        def ingest(self, event):
            self.events.append(dict(event))

        def query(self, *, service_id="", source="", kind="", level="", q="", limit=80):
            items = list(self.events)
            if kind:
                items = [item for item in items if item.get("kind") == kind]
            return items[-int(limit or 80):]

        def clear(self):
            count = len(self.events)
            self.events.clear()
            return count

    def register(ctx):
        ctx.register_service("apphub.event-log", _MemoryProvider())
        return None
    """
)


def test_event_log_provider_replacement_and_restore(tmp_path):
    events_pkg = REPO_ROOT / "plugins" / "apphub-events"
    # 先创建空目录，等插件目录写好后再计算摘要写状态
    runtime_holder: dict = {}
    config_dir = tmp_path / "config"
    data_root = tmp_path / "data"
    plugins_dir = data_root / "plugins"
    packages_dir = tmp_path / "packages"
    for directory in (config_dir, data_root, plugins_dir, packages_dir):
        directory.mkdir(parents=True, exist_ok=True)
    official_dir = install_official_events(plugins_dir)
    custom_dir = write_plugin_dir(
        plugins_dir,
        "test-event-backend",
        contributes={},
        register_code=EVENT_BACKEND_CODE,
    )
    state = {
        "profile": "",
        "plugins": {
            "apphub-events": state_entry_for(official_dir, origin="seed"),
            "test-event-backend": state_entry_for(custom_dir, origin="manual"),
        },
        "preferred_providers": {},
        "route_overrides": {},
    }
    (data_root / "plugins-state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    host_paths = {
        "config_dir": str(config_dir),
        "data_root": str(data_root),
        "repo_root": str(tmp_path),
        "plugins_dir": str(plugins_dir),
    }
    runtime = PluginRuntime(
        host_paths=host_paths, profile="bare", packages_dir=packages_dir, seed_packages=False
    )
    runtime_holder["rt"] = runtime
    runtime.start()
    assert runtime.plugin_state("apphub-events") == "active"
    assert runtime.plugin_state("test-event-backend") == "active"

    # 默认按 priority：官方 10 > 第三方 0
    default_entry = runtime.services.resolve("apphub.event-log")
    assert default_entry is not None and default_entry.owner == "apphub-events"
    official_provider = default_entry.obj

    # 设主用 -> 新事件只进 custom，官方 provider 不再收到
    runtime.set_preferred_providers({"apphub.event-log": "test-event-backend"})
    chosen = runtime.services.resolve("apphub.event-log")
    assert chosen is not None and chosen.owner == "test-event-backend"
    custom_provider = chosen.obj
    runtime.event_bus.publish(kind="seam.test", text="进入自定义事件后端", source="test")
    # 切换主用本身会广播一条 provider.changed，同样只进当前生效的 custom
    assert any(item.get("kind") == "provider.changed" for item in custom_provider.query(limit=50))
    assert [item["text"] for item in custom_provider.query(kind="seam.test", limit=50)] == [
        "进入自定义事件后端"
    ]
    assert official_provider.query(limit=50) == [], "未选中的官方 provider 不得再收到新事件"
    # 壳门面同款取法：services.get 返回的也是 custom 数据
    assert "seam.test" in [
        item.get("kind") for item in runtime.services.get("apphub.event-log").query(limit=50)
    ]

    # 取消主用 -> 恢复按 priority 选官方；新事件只进官方
    runtime.set_preferred_providers({})
    restored = runtime.services.resolve("apphub.event-log")
    assert restored is not None and restored.owner == "apphub-events"
    runtime.event_bus.publish(kind="seam.restore", text="恢复官方事件后端", source="test")
    assert [item["text"] for item in official_provider.query(kind="seam.restore", limit=50)] == [
        "恢复官方事件后端"
    ]
    assert all(item.get("kind") != "seam.restore" for item in custom_provider.query(limit=50))
    assert any(item.get("kind") == "seam.test" for item in custom_provider.query(limit=50))
    runtime.shutdown()


# ------------------------------------------------------------------ ② 路由 replaces / override


def test_route_replaces_and_override_toggle(tmp_path):
    _, plugins_dir, _ = make_runtime(tmp_path)
    official_dir = install_official_events(plugins_dir)
    conflict_dir = write_plugin_dir(
        plugins_dir,
        "test-events-conflict",
        python=False,
        contributes={
            "routes": [
                {
                    "path": "/events",
                    "title": "冲突事件",
                    "mode": "component",
                    "componentExport": "default",
                }
            ]
        },
    )
    replacer_dir = write_plugin_dir(
        plugins_dir,
        "test-event-replacer",
        python=False,
        contributes={
            "routes": [
                {
                    "path": "/events-alt",
                    "title": "替换事件",
                    "mode": "component",
                    "componentExport": "default",
                    "replaces": "/events",
                }
            ]
        },
    )
    state_plugins = {
        "apphub-events": state_entry_for(official_dir, origin="seed"),
        "test-events-conflict": state_entry_for(conflict_dir, origin="manual"),
        "test-event-replacer": state_entry_for(replacer_dir, origin="manual"),
    }
    runtime, _plugins_dir, _data = make_runtime(tmp_path, state_plugins=state_plugins)
    runtime.start()

    def route_of(payload: dict, plugin_id: str) -> dict:
        plugin = next(item for item in payload["plugins"] if item["id"] == plugin_id)
        return plugin["contributes"]["routes"][0]

    # 默认无 override：官方 /events 先到先得；replaces 的 mountPath 也是 /events，但未胜出
    payload = runtime.list_plugins_payload()
    assert route_of(payload, "apphub-events")["effective"] is True
    assert route_of(payload, "test-events-conflict")["effective"] is False
    replacement = route_of(payload, "test-event-replacer")
    assert replacement["mountPath"] == "/events"
    assert replacement["effective"] is False

    # 设主用：替换插件生效，官方 /events 让位，普通冲突插件仍不生效
    runtime.set_route_overrides({"/events": "test-event-replacer"})
    payload2 = runtime.list_plugins_payload()
    official_route = route_of(payload2, "apphub-events")
    assert official_route["effective"] is False
    assert route_of(payload2, "test-events-conflict")["effective"] is False
    replacement2 = route_of(payload2, "test-event-replacer")
    assert replacement2["effective"] is True
    assert replacement2["mountPath"] == "/events"
    assert payload2["route_overrides"] == {"/events": "test-event-replacer"}

    # 取消 override：恢复官方默认
    runtime.set_route_overrides({})
    payload3 = runtime.list_plugins_payload()
    assert route_of(payload3, "apphub-events")["effective"] is True
    assert route_of(payload3, "test-event-replacer")["effective"] is False
    runtime.shutdown()


# ------------------------------------------------------------------ ③ 卸载无残留

CLEANUP_PLUGIN_CODE = textwrap.dedent(
    """
    from pathlib import Path
    from fastapi import APIRouter

    def register(ctx):
        router = APIRouter()
        router.add_api_route("/ping", lambda: {"ok": True}, methods=["GET"])
        ctx.register_router(router, prefix=f"/api/ext/{ctx.plugin_id}")
        ctx.register_capability(
            {"object": "seam", "action": "ping", "title": "ping", "description": "ping", "dangerous": False},
            lambda args: "pong",
        )
        ctx.register_service("test.seam.service", {"value": 1})

        out = Path(ctx.host_paths["data_root"]) / "seam-cleanup.txt"

        def on_event(event):
            with out.open("a", encoding="utf-8") as fh:
                fh.write("event:" + str(event.get("kind")) + "\\n")

        ctx.subscribe_events(on_event)

        def phase():
            with out.open("a", encoding="utf-8") as fh:
                fh.write("phase\\n")

        def disposed():
            with out.open("a", encoding="utf-8") as fh:
                fh.write("disposed\\n")

        ctx.on_phase("reconcile", phase)
        ctx.on_dispose(disposed)
        return None
    """
)


def test_uninstall_leaves_no_ghost_registrations_or_modules(tmp_path):
    _, plugins_dir, _ = make_runtime(tmp_path)
    pkg = write_plugin_dir(
        plugins_dir,
        "test-seam-cleanup",
        contributes={},
        register_code=CLEANUP_PLUGIN_CODE,
    )
    state_plugins = {"test-seam-cleanup": state_entry_for(pkg, origin="manual")}
    runtime, _plugins_dir, data_root = make_runtime(tmp_path, state_plugins=state_plugins)
    runtime.start()
    runtime.run_startup_phases()
    pid = "test-seam-cleanup"
    assert runtime.plugin_state(pid) == "active"
    assert runtime.routes.owner_of(f"/api/ext/{pid}") == pid
    assert runtime.capabilities.get(f"apphub:{pid}:seam.ping") is not None
    assert runtime.services.owners_of("test.seam.service") == [pid]
    assert any(cb.owner == pid for cb in runtime.registry.phase_callbacks("reconcile"))
    # 订阅生效：发事件会写入文件
    runtime.event_bus.publish(kind="before.uninstall", text="x", source="test")
    cleanup_file = data_root / "seam-cleanup.txt"
    assert cleanup_file.read_text(encoding="utf-8").count("event:before.uninstall") == 1

    top = normalized_top_package(pid)
    assert any(name == top or name.startswith(top + ".") for name in sys.modules)

    result = runtime.uninstall(pid, purge_data=False)
    assert result["uninstalled"] is True
    # 路由 / 能力 / 服务 / 阶段回调 / 订阅 / 模块缓存全部清理
    assert runtime.routes.owner_of(f"/api/ext/{pid}") == ""
    assert runtime.capabilities.list_entries(owner=pid) == []
    assert runtime.services.owners_of("test.seam.service") == []
    assert not any(cb.owner == pid for cb in runtime.registry.phase_callbacks("reconcile"))
    assert not any(name == top or name.startswith(top + ".") for name in sys.modules)
    # on_dispose 已执行
    assert "disposed" in cleanup_file.read_text(encoding="utf-8")
    # 卸载后再发事件，已清理的订阅不得再被调用
    before_count = cleanup_file.read_text(encoding="utf-8").count("event:before.uninstall")
    runtime.event_bus.publish(kind="after.uninstall", text="y", source="test")
    text_after = cleanup_file.read_text(encoding="utf-8")
    assert "event:after.uninstall" not in text_after
    assert text_after.count("event:before.uninstall") == before_count
    runtime.shutdown()
