"""应用和仓库插件入口（`apphub-apps`）。

职责（计划 §6.1 / Task 6.2 / Task 6.3）：
- 自持 `data/apphub.sqlite3`（12 表），激活时建表、dispose 时关闭连接；
- 绑定 4 个官方槽前缀共 41 条路由：`/api/apps`(16)、`/api/repositories`(11)、
  `/api/transfers`(7)、`/api/publishing`(7)；
- 注册 `apphub.service-overlay-source`（供 `apphub-services` 合并托管服务）；
- 消费 `apphub.service-control`（可缺：缺失时部署写操作回 6025，预览/静态合并仍可用）；
- 注册附录 B 的 19 个能力 + `repo.unlocked`（导航 `visibleWhen` 求值）；
- `reconcile` 阶段恢复未完成卸载；`daemon` 阶段启动传输调度与资源服务；
- dispose 逆序停传输 → 停资源服务 → 关 SQLite（幂等）。
"""

from __future__ import annotations

import logging
from pathlib import Path

from apphub.plugin_sdk import (
    CODE_PLUGIN_NOT_ENABLED,
    SERVICE_PLUGIN_PACKAGES,
    SERVICE_SERVICE_CONTROL,
    SERVICE_SERVICE_OVERLAY_SOURCE,
    AppError,
)

from .apps.usecase import AppService
from .capabilities import build_capabilities
from .deployments.usecase import DeploymentService
from .dingtalk import DingTalkService
from .http import (
    build_apps_router,
    build_publishing_router,
    build_repositories_router,
    build_transfers_router,
)
from .outbound.app_paths import AppPaths
from .outbound.credentials import Credentials
from .outbound.sqlite_catalog.store import SqliteStore
from .publishing.usecase import PublishingService
from .repositories.usecase import RepositoryService
from .service_overlay import ServiceOverlaySource
from .transfers.usecase import TransferService

PLUGIN_ID = "apphub-apps"

logger = logging.getLogger("apphub.plugin.apphub-apps")


class _DynamicPluginBridge:
    """`apphub.plugin-packages` 的动态代理（每次调用取当前壳内核注册的实现）。

    壳内核启动即注册该服务；在测试夹具里若没有壳（纯插件单测）则各方法返回
    `None`/空结果，静默跳过，不影响应用主流程。
    """

    def __init__(self, ctx) -> None:
        self._ctx = ctx

    def _bridge(self):
        return self._ctx.get_service(SERVICE_PLUGIN_PACKAGES)

    def inspect_install(self, install_row: dict) -> dict:
        bridge = self._bridge()
        if bridge is None:
            return {"plugins": [], "source": "none"}
        return bridge.inspect_install(install_row)

    def deploy_from_install(self, install_row: dict, options: dict | None = None):
        bridge = self._bridge()
        if bridge is None:
            return None
        return bridge.deploy_from_install(install_row, options)

    def on_version_activated(self, app_id: str, install_id: str):
        bridge = self._bridge()
        if bridge is None:
            return None
        return bridge.on_version_activated(app_id, install_id)

    def on_install_uninstalled(self, app_id: str, install_id: str):
        bridge = self._bridge()
        if bridge is None:
            return None
        return bridge.on_install_uninstalled(app_id, install_id)

    def result_for_install(self, install_id: str):
        bridge = self._bridge()
        if bridge is None:
            return None
        fn = getattr(bridge, "result_for_install", None)
        return fn(install_id) if callable(fn) else None

    def retry_deploy(self, install_id: str):
        bridge = self._bridge()
        if bridge is None:
            return None
        fn = getattr(bridge, "retry_deploy", None)
        return fn(install_id) if callable(fn) else None


class _DynamicServiceControl:
    """`apphub.service-control` 的动态代理（支持服务插件热插拔 / 重启）。

    每次调用都重新 `ctx.get_service` 取当前生效实现；服务插件未启用时统一抛
    `AppError(6025, ...)`，让上层返回明确提示而不是静默失败。
    """

    def __init__(self, ctx) -> None:
        self._ctx = ctx

    def _provider(self):
        provider = self._ctx.get_service(SERVICE_SERVICE_CONTROL)
        if provider is None:
            raise AppError(
                CODE_PLUGIN_NOT_ENABLED,
                "服务插件未启用：无法停用/重载托管服务，请先启用「服务和进程」插件",
            )
        return provider

    def stop(self, service_id: str) -> dict:
        return self._provider().stop(service_id)

    def is_running(self, service_id: str) -> bool:
        return bool(self._provider().is_running(service_id))

    def reload_from_overlay(self) -> dict:
        return self._provider().reload_from_overlay()

    def current_specs(self):
        """可选方法：服务插件提供 `current_specs()` 时透传，否则抛 AttributeError
        让 `DeploymentService._current_specs` 退回旧逻辑（可为空）。"""
        provider = self._provider()
        fn = getattr(provider, "current_specs", None)
        if not callable(fn):
            raise AttributeError("service-control 未提供 current_specs")
        return fn()


def _platform_hooks(ctx) -> tuple[object | None, object | None]:
    """从 `ctx.platform` 取壳注入的只读图片/图标能力；缺省返回 (None, None)。"""
    platform = getattr(ctx, "platform", None)
    if platform is None:
        return None, None
    return (
        getattr(platform, "image_file_bytes", None),
        getattr(platform, "icon_for_cmd", None),
    )


def register(ctx):
    """插件激活入口：装配用例、路由、服务端口、能力与阶段回调。"""
    host_paths = ctx.host_paths
    data_root = Path(host_paths["data_root"])
    config_dir = Path(host_paths["config_dir"])

    app_paths = AppPaths(data_root)
    app_paths.ensure()
    # 自持数据库：12 表归本插件，壳与其它插件不直连（§4.9）。
    sqlite = SqliteStore(data_root / "apphub.sqlite3")
    credentials = Credentials(config_dir / "credentials.json")

    plugin_bridge = _DynamicPluginBridge(ctx)
    # 壳部署桥需要按 install_id 查安装记录来切版本/重试；把本插件自己的 installs 表查询注入。
    package_bridge = ctx.get_service(SERVICE_PLUGIN_PACKAGES)
    if hasattr(package_bridge, "set_install_lookup"):
        # SQL 只出现在本插件的存储层（deployments/storage.py）；业务入口不直写 12 表 SQL。
        from .deployments.storage import DeploymentStore

        install_store = DeploymentStore(sqlite)
        package_bridge.set_install_lookup(
            lambda install_id: install_store.find_install(str(install_id))
        )

    apps_service = AppService(sqlite, app_paths, plugin_bridge=plugin_bridge)
    dingtalk_service = DingTalkService(data_root)
    repository_service = RepositoryService(
        sqlite, credentials, app_paths, dingtalk=dingtalk_service
    )
    transfer_service = TransferService(
        sqlite, app_paths, apps_service, repository_service, plugin_bridge=plugin_bridge
    )
    publishing_service = PublishingService(
        sqlite, app_paths, credentials, dingtalk=dingtalk_service
    )
    deployment_service = DeploymentService(
        sqlite,
        app_paths,
        service_control=_DynamicServiceControl(ctx),
        install_lookup=None,
        config_provider=None,
        plugin_bridge=plugin_bridge,
    )

    # ---------------------------------------------------------- HTTP：4 个官方槽前缀 41 条
    image_file_bytes, icon_for_cmd = _platform_hooks(ctx)
    ctx.register_router(
        build_apps_router(
            apps_service,
            app_paths,
            deployment_service,
            image_file_bytes=image_file_bytes,
            icon_for_cmd=icon_for_cmd,
            plugin_deploy_getter=plugin_bridge.result_for_install,
        ),
        prefix="/api/apps",
    )
    ctx.register_router(
        build_repositories_router(repository_service), prefix="/api/repositories"
    )
    ctx.register_router(
        build_transfers_router(transfer_service), prefix="/api/transfers"
    )
    ctx.register_router(
        build_publishing_router(publishing_service), prefix="/api/publishing"
    )

    # ---------------------------------------------------------- 覆盖层端口
    ctx.register_service(
        SERVICE_SERVICE_OVERLAY_SOURCE,
        ServiceOverlaySource(deployment_service, sqlite),
    )

    # ---------------------------------------------------------- 能力：19 + repo.unlocked
    for definition, handler in build_capabilities(
        apps=apps_service,
        repositories=repository_service,
        transfers=transfer_service,
        deployments=deployment_service,
        publishing=publishing_service,
        plugin_bridge=plugin_bridge,
    ):
        ctx.register_capability(definition, handler)

    # ---------------------------------------------------------- 阶段回调
    def _reconcile() -> None:
        """reconcile：续跑上次中断的卸载操作（早于 services 看门狗 daemon）。"""
        try:
            results = deployment_service.recover_operations()
        except Exception:  # noqa: BLE001 - 恢复失败不能拦住控制台启动
            logger.warning("未完成卸载操作恢复失败（不影响启动）", exc_info=True)
            ctx.log("warning", "未完成卸载操作恢复失败（不影响启动）")
            return
        if results:
            ctx.log("info", f"应用和仓库插件恢复了 {len(results)} 条未完成的卸载操作")

    def _daemon() -> None:
        """daemon：启动传输调度与资源服务（端口冲突只告警，不拦控制台）。"""
        try:
            transfer_service.start()
        except Exception:  # noqa: BLE001
            logger.warning("传输服务启动失败（不影响控制台）", exc_info=True)
            ctx.log("warning", "传输服务启动失败（不影响控制台）")
        try:
            publishing_service.start()
        except Exception as exc:  # noqa: BLE001 - 资源服务端口冲突不能拦住控制台
            logger.warning("资源服务启动失败（不影响控制台）：%s", exc)
            ctx.log("warning", f"资源服务启动失败（不影响控制台）：{exc}")

    ctx.on_phase("reconcile", _reconcile)
    ctx.on_phase("daemon", _daemon)
    ctx.log("info", "应用和仓库插件已激活")

    # ---------------------------------------------------------- 释放（幂等）
    disposed = {"value": False}

    def dispose() -> None:
        if disposed["value"]:
            return
        disposed["value"] = True
        try:
            transfer_service.stop()
        except Exception:  # noqa: BLE001
            logger.warning("传输服务关闭失败", exc_info=True)
        try:
            publishing_service.stop()
        except Exception:  # noqa: BLE001
            logger.warning("资源服务关闭失败", exc_info=True)
        try:
            dingtalk_service.dispose()
        except Exception:  # noqa: BLE001
            logger.warning("钉钉授权会话关闭失败", exc_info=True)
        try:
            sqlite.close()
        except Exception:  # noqa: BLE001
            logger.warning("本地目录库关闭失败", exc_info=True)

    return dispose


__all__ = ["PLUGIN_ID", "register"]
