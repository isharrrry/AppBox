"""插件化壳的唯一组合根（P2+）：只装内核与壳路由，不 import 六个业务域。

装配顺序（与计划 §4.3「启动与关闭顺序」一致）：
1. 壳配置（token/bind_host/bind_port）、CORS、envelope/异常 handler；
2. 静态挂载所有官方槽位前缀 + `/api/ext` 的 SlotPrefixRoute；
3. profile 幂等 seed → 恢复未完成操作 → 扫描/校验/拓扑 → 激活 startup 插件；
4. FastAPI lifespan startup 执行 `run_startup_phases()`（recover → reconcile → daemon）；
5. shutdown 逆序 dispose 全部 active 插件，再关闭 MCP 监听；
6. 前端产物兜底 StaticFiles 必须最后挂载。
"""

from __future__ import annotations

import logging
import mimetypes
import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI

from apphub.adapters.inbound.mcp.runtime import maybe_start_shell_mcp
from apphub.adapters.inbound.pluginhost.route_slots import (
    OFFICIAL_SLOT_PREFIXES,
    RouteSlotRegistry,
    mount_slot_routes,
)
from apphub.adapters.inbound.shell_http import create_shell_app
from apphub.adapters.outbound.console_settings import ConsoleSettingsStore
from apphub.adapters.outbound.credentials import Credentials
from apphub.adapters.outbound.exe_icon import icon_for_cmd, image_file_bytes
from apphub.adapters.outbound.pluginhost.module_loader import ModuleLoader
from apphub.adapters.outbound.pluginhost.package_installer import PackageInstaller
from apphub.adapters.outbound.pluginhost.state_store import PluginsStateStore
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.event_bus import EventBus
from apphub.application.pluginhost.registry import OwnerRegistry, ServiceRegistry
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.pluginhost.slots import SlotRegistry
from apphub.env_compat import get_env
from apphub.host.console_facade import ConsoleFacade
from apphub.host.platform_facade import PlatformFacade
from apphub.host.plugin_runtime import OFFICIAL_PREFIXES, PluginRuntime, build_host_paths
from apphub.host.settings import Settings, resolve_home

logger = logging.getLogger("apphub.host")

# Windows 注册表常把 .mjs 映射成 text/plain；浏览器会拒绝以非 JS MIME 加载 ES 模块
# （表现为「Failed to fetch dynamically imported module」）。在挂载静态产物前显式纠正。
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")

ENV_WEB_DIST = "APPHUB_WEB_DIST"
# 前端产物随 Python 包分发：源码树是 <app-root>/src/apphub/web/dist，
# wheel 安装后同样位于 site-packages/apphub/web/dist。
DEFAULT_WEB_DIST = Path(__file__).resolve().parents[1] / "web" / "dist"


@dataclass
class ShellRuntime:
    """壳装配结果：只有壳对象与插件运行时，不再持有任何业务域字段。"""

    app: FastAPI
    plugin_runtime: PluginRuntime
    console_settings: ConsoleSettingsStore
    console_facade: ConsoleFacade
    settings_hub: SettingsHub
    event_bus: EventBus
    host_paths: dict
    platform_facade: PlatformFacade
    mcp_listener: object | None = None
    started_at: float = 0.0

    # 调试/测试便捷访问（不改变“壳不持有业务对象”的口径）
    @property
    def services(self):
        return self.plugin_runtime.services

    @property
    def capabilities(self):
        return self.plugin_runtime.capabilities

    @property
    def state_store(self):
        return self.plugin_runtime.state_store

    def shutdown(self) -> None:
        listener = self.mcp_listener
        if listener is not None:
            try:
                listener.stop()
            except Exception:  # noqa: BLE001
                logger.warning("MCP 监听关闭失败", exc_info=True)
            self.mcp_listener = None
        self.plugin_runtime.shutdown()


def _derive_repo_root(settings: Settings) -> Path:
    if settings.repo_root is not None:
        return Path(settings.repo_root).resolve()
    config_path = settings.config_path.resolve()
    # <home>/config/services.yaml → <home>；不再假设仓库层级里固定有 4 层。
    if config_path.parent.name == "config":
        return config_path.parent.parent
    return resolve_home()


def _register_legacy_console_sections(
    facade: ConsoleFacade, runtime: PluginRuntime, settings_hub: SettingsHub
) -> None:
    """把 `/api/console/settings` 的旧品牌/服务键折到对应插件设置（§4.7 第 5 条）。

    插件未启用时 getter 返回空字典：兼容门面里就不出现这些键（而不是给出过期快照）。
    """

    def _usable(pid: str) -> bool:
        try:
            return runtime.plugin_state(pid) in ("active", "inactive")
        except Exception:  # noqa: BLE001
            return False

    def theme_get() -> dict:
        if not _usable("apphub-theme"):
            return {}
        values = settings_hub.get_values("apphub-theme")
        return {
            "app_title": values.get("app_title") or "部署中枢",
            "app_subtitle": values.get("app_subtitle") or "apphub · 部署与运行保障",
            "logo": values.get("logo") or "",
        }

    def theme_set(patch: dict) -> dict:
        allowed = {k: v for k, v in patch.items() if k in ("app_title", "app_subtitle", "logo")}
        return settings_hub.save("apphub-theme", allowed)["values"]

    def services_get() -> dict:
        if not _usable("apphub-services"):
            return {}
        values = settings_hub.get_values("apphub-services")
        schema = settings_hub.schema_for("apphub-services")
        default_ports = (schema.get("port_labels") or {}).get("default") or []
        default_procs = (schema.get("process_labels") or {}).get("default") or []
        present_ports = values.get("port_labels")
        present_procs = values.get("process_labels")
        return {
            "tick_interval_s": values.get("tick_interval_s"),
            "log_keep_days": int(values.get("log_keep_days") or 0),
            "port_labels": present_ports if present_ports is not None else default_ports,
            "process_labels": present_procs if present_procs is not None else default_procs,
            "port_labels_default": not present_ports or present_ports == default_ports,
            "process_labels_default": not present_procs or present_procs == default_procs,
        }

    def services_set(patch: dict) -> dict:
        allowed = {
            k: v
            for k, v in patch.items()
            if k in ("tick_interval_s", "log_keep_days", "port_labels", "process_labels")
        }
        return settings_hub.save("apphub-services", allowed)["values"]

    facade.register_section("apphub-theme", theme_get, theme_set)
    facade.register_section("apphub-services", services_get, services_set)


def build_shell_runtime(
    *,
    settings: Settings | None = None,
    host_paths: dict | None = None,
    config_dir: Path | str | None = None,
    data_root: Path | str | None = None,
    repo_root: Path | str | None = None,
    profile: str | None = None,
    safe_mode: bool | None = None,
    console_settings_path: Path | str | None = None,
    packages_dir: Path | None = None,
    web_dist: Path | str | None = None,
    platform_facade: PlatformFacade | None = None,
    start_plugins: bool = True,
    start_mcp: bool = True,
    mount_web: bool = True,
) -> ShellRuntime:
    """构建插件化壳运行时（同步完成扫描/seed/激活 startup 插件）。"""
    actual = settings or Settings.from_env()
    cfg_dir = Path(config_dir) if config_dir is not None else actual.config_path.parent
    data_dir = Path(data_root) if data_root is not None else cfg_dir.parent / "data"
    repo_dir = Path(repo_root) if repo_root is not None else _derive_repo_root(actual)
    resolved_paths = build_host_paths(
        host_paths,
        config_dir=str(cfg_dir),
        data_root=str(data_dir),
        repo_root=str(repo_dir),
    )
    resolved_paths["plugins_dir"] = str(Path(resolved_paths["data_root"]) / "plugins")

    actual_platform = platform_facade or PlatformFacade()
    console_settings = ConsoleSettingsStore(
        Path(console_settings_path) if console_settings_path else cfg_dir / "console-settings.json"
    )
    credentials = Credentials(cfg_dir / "credentials.json")

    # 路由表用入站层的 RouteSlotRegistry（同时实现内核 RouteRegistry 接口），
    # 插件通过 ctx.register_router 绑定的前缀与槽位分发器读的是同一份表。
    routes = RouteSlotRegistry()
    services = ServiceRegistry()
    capabilities = CapabilityRegistry()
    slots = SlotRegistry()
    event_bus = EventBus()
    registry = OwnerRegistry(
        routes=routes,
        services=services,
        capabilities=capabilities,
        slots=slots,
        event_bus=event_bus,
        owner_priorities={pid: 10 for pid in OFFICIAL_PREFIXES},
    )
    settings_hub = SettingsHub(Path(resolved_paths["data_root"]) / "plugin-data", credentials)

    packages = (
        Path(packages_dir)
        if packages_dir is not None
        else (Path(resolved_paths["config_dir"]).parent / "packages")
    )
    state_store = PluginsStateStore(Path(resolved_paths["data_root"]) / "plugins-state.json")
    installer = PackageInstaller(
        Path(resolved_paths["plugins_dir"]),
        trash_dir=Path(resolved_paths["data_root"]) / ".trash",
    )
    runtime = PluginRuntime(
        host_paths=resolved_paths,
        profile=profile if profile is not None else (actual.profile or None),
        safe_mode=bool(actual.safe_mode if safe_mode is None else safe_mode),
        packages_dir=packages,
        plugin_data_root=Path(resolved_paths["data_root"]) / "plugin-data",
        credentials=credentials,
        platform_facade=actual_platform,
        state_store=state_store,
        settings_hub=settings_hub,
        installer=installer,
        registry=registry,
        event_bus=event_bus,
        loader=ModuleLoader(),
        seed_packages=None,
    )
    event_bus.set_provider_resolver(lambda: services.get("apphub.event-log"))

    console_facade = ConsoleFacade(console_settings)
    _register_legacy_console_sections(console_facade, runtime, settings_hub)

    container: dict = {"runtime": runtime, "mcp_listener": None}
    started_at = time.time()

    def on_startup() -> None:
        # 阶段回调在所有插件 register 完成后按 recover→reconcile→daemon 统一调度
        runtime.run_startup_phases()
        if start_mcp and container.get("mcp_listener") is None:
            container["mcp_listener"] = maybe_start_shell_mcp(runtime)

    def on_shutdown() -> None:
        listener = container.get("mcp_listener")
        if listener is not None:
            try:
                listener.stop()
            except Exception:  # noqa: BLE001
                logger.warning("MCP 监听关闭失败", exc_info=True)
            container["mcp_listener"] = None
        runtime.shutdown()

    dist_dir = Path(web_dist) if web_dist is not None else Path(
        get_env("WEB_DIST", "") or DEFAULT_WEB_DIST
    )
    app = create_shell_app(
        console_settings=console_settings,
        runtime=runtime,
        console_facade=console_facade,
        platform_facade=actual_platform,
        icon_for_cmd=icon_for_cmd,
        image_file_bytes=image_file_bytes,
        on_startup=on_startup,
        on_shutdown=on_shutdown,
        web_dist=dist_dir if mount_web else None,
        mount_static=False,
    )
    # 槽位路由必须在根 StaticFiles 之前挂载；mount_slot_routes 会自动插到静态挂载前
    mount_slot_routes(app, registry=routes, runtime=runtime, official_prefixes=OFFICIAL_SLOT_PREFIXES)
    if mount_web:
        from fastapi.staticfiles import StaticFiles

        if (dist_dir / "index.html").is_file():
            app.mount("/", StaticFiles(directory=str(dist_dir), html=True), name="web")
        else:
            logger.info("未挂载前端产物：%s 下没有 index.html（只提供 API）", dist_dir)

    if start_plugins:
        summary = runtime.start()
        logger.info(
            "插件启动完成：profile=%s safe_mode=%s activated=%s",
            summary.get("profile"),
            summary.get("safe_mode"),
            summary.get("activated"),
        )

    return ShellRuntime(
        app=app,
        plugin_runtime=runtime,
        console_settings=console_settings,
        console_facade=console_facade,
        settings_hub=settings_hub,
        event_bus=event_bus,
        host_paths=resolved_paths,
        platform_facade=actual_platform,
        mcp_listener=container.get("mcp_listener"),
        started_at=started_at,
    )


def build_shell_app(**kwargs) -> FastAPI:
    return build_shell_runtime(**kwargs).app


__all__ = ["ShellRuntime", "build_shell_runtime", "build_shell_app"]
